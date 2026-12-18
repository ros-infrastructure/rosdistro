import logging
import pickle
import threading
import time
from unittest.mock import patch

from rosdistro import CacheConfig, DistributionCache
from rosdistro.distribution_cache_generator import generate_distribution_caches
from rosdistro.manifest_provider import PermanentManifestError
from rosdistro.manifest_provider.cache import CachedManifestProvider
from rosdistro.manifest_provider.github import github_manifest_provider
from rosdistro.repository_specification import RepositorySpecification

from .helpers import (
    mock_http_response,
    pkg_xml,
    validate_cache_data,
    write_index_and_distros,
)


def _rel_repo_stanza(pkgs, slug, version='1.0.0-1'):
    return {
        'release': {
            'packages': pkgs,
            'tags': {'release': 'release/rolling/{package}/{version}'},
            'url': 'https://github.com/org/%s-release.git' % slug,
            'version': version,
        }
    }


def test_parallel_release_fetch_concurrency_speedup_and_deterministic_errors(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)

    repos = {'pkg_%02d' % i: _rel_repo_stanza(['pkg_%02d' % i], 'pkg_%02d' % i) for i in range(8)}
    for bad in ('broken_b', 'broken_a'):
        repos[bad] = _rel_repo_stanza([bad], bad)
    index_path = write_index_and_distros(tmp_path, {'rolling': repos})

    state, lock = {'cur': 0, 'peak': 0}, threading.Lock()

    def slow_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            with lock:
                state['cur'] += 1
                state['peak'] = max(state['peak'], state['cur'])
            time.sleep(0.10 if pkg_name == 'broken_a' else 0.06)
            with lock:
                state['cur'] -= 1
        if pkg_name.startswith('broken_'):
            raise PermanentManifestError('missing tag for %s' % pkg_name)
        return pkg_xml(pkg_name, '1.0.0') if filepath == 'package.xml' else '# %s' % pkg_name

    slow_release_mp.__name__ = 'github_manifest_provider'

    t0 = time.monotonic()
    with caplog.at_level(logging.ERROR, logger='rosdistro'), \
         patch('rosdistro.Distribution.default_manifest_providers', [slow_release_mp]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config='extended', include_source=False, max_workers=4, strict=False,
        )
    elapsed_parallel = time.monotonic() - t0
    assert ', 4 workers:' in capsys.readouterr().out and state['peak'] >= 3

    error_msgs = [r.getMessage() for r in caplog.records if 'missing package.xml file for package' in r.getMessage()]
    assert error_msgs == [
        'rolling: missing package.xml file for package "broken_a"',
        'rolling: missing package.xml file for package "broken_b"',
    ]
    cache = caches['rolling']
    assert all(cache.release_resources['pkg_%02d' % i]['package.xml'] for i in range(8))
    assert 'broken_a' not in cache.release_resources and 'broken_b' not in cache.release_resources
    validate_cache_data(cache.get_data(version=3))

    state['cur'] = state['peak'] = 0
    t1 = time.monotonic()
    with patch('rosdistro.Distribution.default_manifest_providers', [slow_release_mp]):
        generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config='extended', include_source=False, max_workers=1, strict=False,
        )
    assert state['peak'] == 1 and elapsed_parallel < (time.monotonic() - t1) * 0.70


def test_parallel_release_fetch_same_repo_remote_refs_thread_safe(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)

    pkg_names = ['multi_pkg_%02d' % i for i in range(6)]
    index_path = write_index_and_distros(tmp_path, {'rolling': {'multi_repo': _rel_repo_stanza(pkg_names, 'multi', '2.3.4-1')}})

    ls_calls, ls_lock = {'n': 0}, threading.Lock()
    ls_output = '\n'.join('%040x\trefs/tags/release/rolling/%s/2.3.4-1' % (i + 1, p) for i, p in enumerate(pkg_names)) + '\n'

    def fake_git(self, *args):
        if args and args[0] == 'ls-remote':
            with ls_lock:
                ls_calls['n'] += 1
            time.sleep(0.05)
            return {'returncode': 0, 'output': ls_output}
        raise AssertionError('Unexpected git command: %r' % (args,))

    def fake_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        time.sleep(0.02)
        for pkg in pkg_names:
            if '/%s/2.3.4-1/package.xml' % pkg in url:
                return mock_http_response(pkg_xml(pkg, '2.3.4'))
            if '/%s/2.3.4-1/README.md' % pkg in url:
                return mock_http_response('# README for %s' % pkg)
            if '/%s/2.3.4-1/CHANGELOG.rst' % pkg in url:
                return mock_http_response('2.3.4\n-----\n')
        raise AssertionError('Unexpected URL: %s' % url)

    cfg = CacheConfig({
        'release_package_resources': {'package.xml': True, 'README.md': True, 'CHANGELOG.rst': True},
        'source_package_resources': {}, 'source_repo_metadata': {},
    })
    with patch('rosdistro.repository_specification.Git.command', fake_git), \
         patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
         patch('rosdistro.Distribution.default_manifest_providers', [github_manifest_provider]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config=cfg, include_source=False, max_workers=4,
        )

    assert ls_calls['n'] == 1
    cache = caches['rolling']
    for pkg in pkg_names:
        assert cache.release_resources[pkg]['version'] == '2.3.4-1'
        assert '<name>%s</name>' % pkg in cache.release_resources[pkg]['package.xml']
        assert cache.release_resources[pkg]['README.md'] == '# README for %s' % pkg
        assert cache.release_resources[pkg]['CHANGELOG.rst'] == '2.3.4\n-----'


def test_cached_manifest_provider_singleflight_thread_safety_and_pickle():
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': {'r1': _rel_repo_stanza(['pkg_a'], 'r1')}}
    cache = DistributionCache('rolling', distribution_file_data=dist_data)
    repo = cache.distribution_file.repositories['r1'].release_repository

    calls, lock, barrier = {'n': 0}, threading.Lock(), threading.Barrier(4)

    def fake_mp(dist_name, repo_arg, pkg_name, filepath='package.xml'):
        with lock:
            calls['n'] += 1
        time.sleep(0.05)
        return pkg_xml(pkg_name, '1.0.0')

    fake_mp.__name__ = 'github_manifest_provider'
    provider = CachedManifestProvider(cache, [fake_mp])
    results, fetch_types, errors = [], [], []

    def worker():
        try:
            barrier.wait(timeout=5.0)
            content = provider('rolling', repo, 'pkg_a', 'package.xml')
            info = provider.last_fetch_info
            with lock:
                results.append(content)
                fetch_types.append(info['fetch_type'] if info else None)
        except Exception as e:
            with lock:
                errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors and len(results) == 4 and all('<name>pkg_a</name>' in r for r in results)
    assert calls['n'] == 1 and fetch_types.count('github') == 1 and fetch_types.count('cache') == 3

    spec = RepositorySpecification('r1', {'url': 'https://github.com/org/r1-release.git'})
    spec.record_verified_remote_tag('v1.0.0')
    spec._prefetched_tag_files = {('v1.0.0', 'package.xml'): '<package/>'}
    spec_copy = pickle.loads(pickle.dumps(spec))
    assert spec_copy.has_remote_tag('v1.0.0') is True and not hasattr(spec_copy, '_prefetched_tag_files')

    prov_copy = pickle.loads(pickle.dumps(CachedManifestProvider(cache, [])))
    assert prov_copy('rolling', repo, 'pkg_a', 'package.xml') == results[0]
