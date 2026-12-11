import json
import logging
import os
import pickle
import threading
import time
from unittest.mock import MagicMock, patch

from jsonschema import validate
import yaml

from rosdistro import CacheConfig, DistributionCache
from rosdistro.distribution_cache_generator import generate_distribution_caches
from rosdistro.manifest_provider import PermanentManifestError
from rosdistro.manifest_provider.cache import CachedManifestProvider
from rosdistro.manifest_provider.github import github_manifest_provider
from rosdistro.repository_specification import RepositorySpecification


SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'src', 'rosdistro', 'rosdistro_cache_3.schema.json',
)


def _load_schema():
    with open(SCHEMA_PATH, 'r') as f:
        return json.load(f)


def _pkg_xml(name, version='1.0.0'):
    return (
        '<?xml version="1.0"?>'
        '<package format="2">'
        '<name>%s</name><version>%s</version>'
        '<description>%s package</description>'
        '<maintainer email="dev@example.com">Dev</maintainer>'
        '<license>BSD</license>'
        '</package>'
    ) % (name, version, name)


def _write_index_and_distros(tmp_path, distros_dict):
    index_data = {'type': 'index', 'version': 4, 'distributions': {}}
    for dist_name, repos in distros_dict.items():
        dist_dir = tmp_path / dist_name
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
            'type': 'distribution', 'version': 2, 'repositories': repos,
        }))
        index_data['distributions'][dist_name] = {
            'distribution': ['%s/distribution.yaml' % dist_name],
            'distribution_status': 'active',
            'distribution_type': 'ros2',
            'python_version': 3,
        }
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump(index_data))
    return str(index_path)


def _mock_http_response(body):
    resp = MagicMock()
    resp.read.return_value = body.encode('utf-8') if isinstance(body, str) else body
    resp.headers = {}
    resp.getheader.side_effect = lambda name, default=None: default
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def test_parallel_release_fetch_concurrency_speedup_and_deterministic_errors(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    schema = _load_schema()

    repos = {}
    for i in range(8):
        pkg = 'pkg_%02d' % i
        repos[pkg] = {
            'release': {
                'packages': [pkg],
                'tags': {'release': 'release/rolling/{package}/{version}'},
                'url': 'https://github.com/org/%s-release.git' % pkg,
                'version': '1.0.0-1',
            }
        }
    for bad in ('broken_b', 'broken_a'):
        repos[bad] = {
            'release': {
                'packages': [bad],
                'tags': {'release': 'release/rolling/{package}/{version}'},
                'url': 'https://github.com/org/%s-release.git' % bad,
                'version': '1.0.0-1',
            }
        }
    index_path = _write_index_and_distros(tmp_path, {'rolling': repos})

    state = {'cur': 0, 'peak': 0}
    lock = threading.Lock()

    def slow_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            with lock:
                state['cur'] += 1
                state['peak'] = max(state['peak'], state['cur'])
            # Make broken_a slower than broken_b so completion order differs from sorted order.
            if pkg_name == 'broken_a':
                time.sleep(0.10)
            else:
                time.sleep(0.06)
            with lock:
                state['cur'] -= 1
        if pkg_name.startswith('broken_'):
            raise PermanentManifestError('missing tag for %s' % pkg_name)
        if filepath == 'package.xml':
            return _pkg_xml(pkg_name, '1.0.0')
        return '# %s' % pkg_name

    slow_release_mp.__name__ = 'github_manifest_provider'

    t0 = time.monotonic()
    with caplog.at_level(logging.ERROR, logger='rosdistro'), \
            patch('rosdistro.Distribution.default_manifest_providers', [slow_release_mp]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config='extended',
            include_source=False, max_workers=4,
        )
    elapsed_parallel = time.monotonic() - t0
    out = capsys.readouterr().out

    assert ', 4 workers:' in out
    assert state['peak'] >= 3

    # Summary errors must appear in deterministic sorted package order (broken_a before broken_b).
    error_msgs = [r.getMessage() for r in caplog.records if 'missing package.xml file for package' in r.getMessage()]
    assert error_msgs == [
        'rolling: missing package.xml file for package "broken_a"',
        'rolling: missing package.xml file for package "broken_b"',
    ]

    cache = caches['rolling']
    for i in range(8):
        pkg = 'pkg_%02d' % i
        assert pkg in cache.release_resources
        assert cache.release_resources[pkg]['package.xml']
    assert 'broken_a' not in cache.release_resources
    assert 'broken_b' not in cache.release_resources
    validate(instance=cache.get_data(version=3), schema=schema)

    # Sequential execution stays at peak concurrency 1 and is materially slower than parallel.
    state['cur'] = state['peak'] = 0
    t1 = time.monotonic()
    with patch('rosdistro.Distribution.default_manifest_providers', [slow_release_mp]):
        generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config='extended',
            include_source=False, max_workers=1,
        )
    elapsed_sequential = time.monotonic() - t1
    assert state['peak'] == 1
    assert elapsed_parallel < elapsed_sequential * 0.70


def test_parallel_release_fetch_same_repo_remote_refs_thread_safe(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)

    pkg_names = ['multi_pkg_%02d' % i for i in range(6)]
    repos = {
        'multi_repo': {
            'release': {
                'packages': pkg_names,
                'tags': {'release': 'release/rolling/{package}/{version}'},
                'url': 'https://github.com/org/multi-release.git',
                'version': '2.3.4-1',
            }
        }
    }
    index_path = _write_index_and_distros(tmp_path, {'rolling': repos})

    ls_remote_calls = {'n': 0}
    ls_lock = threading.Lock()
    ls_output = '\n'.join(
        '%040x\trefs/tags/release/rolling/%s/2.3.4-1' % (i + 1, pkg)
        for i, pkg in enumerate(pkg_names)
    ) + '\n'

    def fake_git_cmd(self, *args):
        if args and args[0] == 'ls-remote':
            with ls_lock:
                ls_remote_calls['n'] += 1
            time.sleep(0.05)
            return {'returncode': 0, 'output': ls_output}
        raise AssertionError('Unexpected git command: %r' % (args,))

    def fake_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        time.sleep(0.02)
        for pkg in pkg_names:
            if '/%s/2.3.4-1/package.xml' % pkg in url:
                return _mock_http_response(_pkg_xml(pkg, '2.3.4'))
            if '/%s/2.3.4-1/README.md' % pkg in url:
                return _mock_http_response('# README for %s' % pkg)
            if '/%s/2.3.4-1/CHANGELOG.rst' % pkg in url:
                return _mock_http_response('2.3.4\n-----\n')
        raise AssertionError('Unexpected URL: %s' % url)

    cfg = CacheConfig({
        'release_package_resources': {
            'package.xml': True,
            'README.md': True,
            'CHANGELOG.rst': True,
        },
        'source_package_resources': {},
        'source_repo_metadata': {},
    })

    with patch('rosdistro.repository_specification.Git.command', fake_git_cmd), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
            patch('rosdistro.Distribution.default_manifest_providers', [github_manifest_provider]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config=cfg,
            include_source=False, max_workers=4,
        )

    # All 6 concurrent packages in the same repo must share a single ls-remote call.
    assert ls_remote_calls['n'] == 1
    cache = caches['rolling']
    for pkg in pkg_names:
        assert cache.release_resources[pkg]['version'] == '2.3.4-1'
        assert '<name>%s</name>' % pkg in cache.release_resources[pkg]['package.xml']
        assert cache.release_resources[pkg]['README.md'] == '# README for %s' % pkg
        assert cache.release_resources[pkg]['CHANGELOG.rst'] == '2.3.4\n-----'


def test_cached_manifest_provider_singleflight_thread_safety_and_pickle():
    dist_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'r1': {
                'release': {
                    'packages': ['pkg_a'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://github.com/org/r1-release.git',
                    'version': '1.0.0-1',
                }
            }
        }
    }
    cache = DistributionCache('rolling', distribution_file_data=dist_data)
    repo = cache.distribution_file.repositories['r1'].release_repository

    calls = {'n': 0}
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def fake_mp(dist_name, repo_arg, pkg_name, filepath='package.xml'):
        with lock:
            calls['n'] += 1
        time.sleep(0.05)
        return _pkg_xml(pkg_name, '1.0.0')

    fake_mp.__name__ = 'github_manifest_provider'
    provider = CachedManifestProvider(cache, [fake_mp])

    results = []
    fetch_types = []
    errors = []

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

    assert not errors
    assert len(results) == 4
    assert all('<name>pkg_a</name>' in r for r in results)
    # Singleflight lock ensures provider is called once; the other 3 threads hit cache.
    assert calls['n'] == 1
    assert fetch_types.count('github') == 1
    assert fetch_types.count('cache') == 3

    # Verify pickle round-trip restores locks cleanly for both classes.
    spec = RepositorySpecification('r1', {'url': 'https://github.com/org/r1-release.git'})
    spec.record_verified_remote_tag('v1.0.0')
    spec._prefetched_tag_files = {('v1.0.0', 'package.xml'): '<package/>'}
    spec_copy = pickle.loads(pickle.dumps(spec))
    assert spec_copy.has_remote_tag('v1.0.0') is True
    assert not hasattr(spec_copy, '_prefetched_tag_files')

    prov_copy = pickle.loads(pickle.dumps(CachedManifestProvider(cache, [])))
    assert prov_copy('rolling', repo, 'pkg_a', 'package.xml') == results[0]
