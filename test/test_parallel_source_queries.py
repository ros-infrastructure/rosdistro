import datetime
import json
import logging
import os
import threading
import time
from unittest.mock import patch

import pytest

from rosdistro import CacheConfig, CacheProfiler, DistributionCache
import rosdistro.cache_profiler as cache_profiler_mod
from rosdistro.cli.rosdistro_build_cache import main as build_cache_main
from rosdistro.cli.rosdistro_build_cache import parse_args as build_cache_parse_args
from rosdistro.distribution_cache_generator import (
    DEFAULT_SOURCE_WORKERS,
    generate_distribution_caches,
    get_default_source_workers,
)
from rosdistro.manifest_provider import SkipManifestProvider

from .helpers import (
    capture_logs,
    make_source_repo_cache,
    pkg_xml,
    validate_cache_data,
    write_index_and_distros,
)

requires_otel = pytest.mark.skipif(
    not (cache_profiler_mod.HAS_OTEL_API and cache_profiler_mod.HAS_OTEL_SDK),
    reason='opentelemetry-api / opentelemetry-sdk not installed',
)


def _make_source_cache(pkg_name, sha='a' * 40, last_update_time=None):
    return make_source_repo_cache(
        ref=sha,
        packages={
            pkg_name: {
                'package.xml': pkg_xml(pkg_name),
                'README.md': '# %s' % pkg_name,
                'CHANGELOG.rst': '1.0.0',
                'launch_files': [],
                'msg_files': [],
                'srv_files': [],
                'action_files': [],
                'msg_definitions': {},
                'srv_definitions': {},
                'action_definitions': {},
                'plugin_definitions': {},
                'launch_summaries': {},
            },
        },
        metadata={
            'stars': 10,
            'description': '%s repo' % pkg_name,
            'tags': ['ros2'],
            'last_commit_time': '2026-04-01T12:00:00Z',
            'contributing': '# Contributing',
            'readme': '# Root README',
        },
        last_update_time=last_update_time,
    )


def _source_repos(count, host='https://github.com/org', prefix='repo'):
    return {
        '%s_%02d' % (prefix, i): {
            'source': {'type': 'git', 'url': '%s/%s_%02d.git' % (host, prefix, i), 'version': 'main'}
        }
        for i in range(count)
    }


def test_parallel_source_fetch_concurrency_speedup_and_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    index_path = write_index_and_distros(tmp_path, {'rolling': _source_repos(8)})
    state, lock = {'cur': 0, 'peak': 0}, threading.Lock()

    def slow_source_mp(repo, filepaths=None, metadata=None):
        with lock:
            state['cur'] += 1
            state['peak'] = max(state['peak'], state['cur'])
        time.sleep(0.08)
        with lock:
            state['cur'] -= 1
        return _make_source_cache(repo.name)

    slow_source_mp.__name__ = 'git_source_manifest_provider'

    t0 = time.monotonic()
    with patch('rosdistro.Distribution.default_source_manifest_providers', [slow_source_mp]):
        caches = generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', max_workers=4)
    assert len(caches['rolling'].source_repo_resources) == 8 and state['peak'] >= 3
    assert time.monotonic() - t0 < 0.50

    state['cur'] = state['peak'] = 0
    with patch('rosdistro.Distribution.default_source_manifest_providers', [slow_source_mp]):
        generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', max_workers=1)
    assert state['peak'] == 1

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop('ROSDISTRO_SOURCE_WORKERS', None)
        assert get_default_source_workers() == DEFAULT_SOURCE_WORKERS
    with patch.dict(os.environ, {'ROSDISTRO_SOURCE_WORKERS': '6'}, clear=False):
        assert get_default_source_workers() == 6
    with patch.dict(os.environ, {'ROSDISTRO_SOURCE_WORKERS': '0'}, clear=False):
        with pytest.raises(ValueError):
            get_default_source_workers()

    assert build_cache_parse_args(['index.yaml', 'rolling', '-j', '6']).jobs == 6
    with pytest.raises(SystemExit):
        build_cache_parse_args(['index.yaml', 'rolling', '--jobs', '0'])
    with patch('rosdistro.cli.rosdistro_build_cache.generate_distribution_caches') as mock_gen:
        assert not build_cache_main([index_path, 'rolling', '--extended', '--jobs', '3'])
    assert mock_gen.call_args.kwargs['max_workers'] == 3


def test_parallel_source_fetch_thread_safe_last_fetch_info_and_console(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    repos = {
        **_source_repos(4, 'https://github.com/org', 'gh'),
        **_source_repos(4, 'https://gitlab.com/org', 'gl'),
        **_source_repos(4, 'https://codeberg.org/org', 'git'),
        'broken_repo': {'source': {'type': 'git', 'url': 'https://github.com/org/broken.git', 'version': 'main'}},
        'release_only': {},
    }
    index_path = write_index_and_distros(tmp_path, {'rolling': repos})

    def fake_gh(repo, filepaths=None, metadata=None):
        if 'github.com' not in repo.url:
            raise SkipManifestProvider('not github')
        if 'broken' in repo.url:
            raise RuntimeError('boom')
        time.sleep(0.02)
        return _make_source_cache(repo.name, sha='1' * 40)

    def fake_gl(repo, filepaths=None, metadata=None):
        if 'gitlab.com' not in repo.url:
            raise SkipManifestProvider('not gitlab')
        time.sleep(0.03)
        return _make_source_cache(repo.name, sha='2' * 40)

    def fake_git(repo, filepaths=None, metadata=None):
        if 'broken' in repo.url:
            raise RuntimeError('git clone failed')
        time.sleep(0.01)
        return _make_source_cache(repo.name, sha='3' * 40)

    fake_gh.__name__ = 'github_source_manifest_provider'
    fake_gl.__name__ = 'gitlab_source_manifest_provider'
    fake_git.__name__ = 'git_source_manifest_provider'

    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_gh, fake_gl, fake_git]), \
         capture_logs(level=logging.ERROR):
        caches = generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', max_workers=4)

    out = capsys.readouterr().out
    assert ', 4 workers)' in out
    for i in range(4):
        assert '[rolling] [source:repo] gh_%02d via=github (ok,' % i in out
        assert '[rolling] [source:repo] gl_%02d via=gitlab (ok,' % i in out
        assert '[rolling] [source:repo] git_%02d via=git (ok,' % i in out
    assert '[rolling] [source:repo] broken_repo via=failed (failed,' in out
    cache = caches['rolling']
    assert len(cache.source_repo_resources) == 12 and 'broken_repo' in cache.failed_source_repos
    validate_cache_data(cache.get_data(version=3))


def test_parallel_neighbor_pool_loads_once_and_deduplicates_failures(tmp_path, monkeypatch):
    from rosdistro import distribution_cache_generator as dcg

    monkeypatch.chdir(tmp_path)
    repos = {
        **_source_repos(6, prefix='shared'),
        'dup_broken_a': {'source': {'type': 'git', 'url': 'https://github.com/org/same_broken.git', 'version': 'main'}},
        'dup_broken_b': {'source': {'type': 'git', 'url': 'https://github.com/org/same_broken.git', 'version': 'main'}},
    }
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos, 'distro_b': repos})

    neighbor = DistributionCache('distro_a', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos}, config=CacheConfig.extended())
    now = datetime.datetime.now()
    for i in range(6):
        neighbor.source_repo_resources['shared_%02d' % i] = _make_source_cache('shared_%02d' % i, last_update_time=now)
    (tmp_path / 'distro_a-extended-cache.json').write_text(json.dumps(neighbor.get_data(version=3)))

    real_load = dcg._load_local_cache_file
    counts, lock = {'load': 0, 'broken': 0}, threading.Lock()

    def tracking_load(dist_name, path=None):
        with lock:
            counts['load'] += 1
        time.sleep(0.03)
        return real_load(dist_name, path=path)

    def failing_source(repo, filepaths=None, metadata=None):
        with lock:
            counts['broken'] += 1
        time.sleep(0.05)
        raise RuntimeError('404 Not Found')

    failing_source.__name__ = 'github_source_manifest_provider'

    with patch('rosdistro.distribution_cache_generator._load_local_cache_file', side_effect=tracking_load), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [failing_source]), \
         capture_logs(level=logging.ERROR):
        caches = generate_distribution_caches(index_path, dist_names=['distro_b'], preclean=False, config='extended', max_workers=4)

    assert counts['load'] == 1 and counts['broken'] == 1
    assert all('shared_%02d' % i in caches['distro_b'].source_repo_resources for i in range(6))


def test_parallel_update_distribution_validates_source_refs_concurrently_and_deduplicates():
    repos = {
        **_source_repos(6, host='https://example.com'),
        'repo_00_alias': {'source': {'type': 'git', 'url': 'https://example.com/repo_00.git', 'version': 'main'}},
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.extended())
    old_ts = datetime.datetime.now() - datetime.timedelta(hours=3)
    for name in repos:
        cache.source_repo_resources[name] = _make_source_cache(name, sha='a' * 40, last_update_time=old_ts)

    state, lock = {'cur': 0, 'peak': 0, 'urls': []}, threading.Lock()

    def fake_git_cmd(*args, **kwargs):
        url = args[1]
        with lock:
            state['cur'] += 1
            state['peak'] = max(state['peak'], state['cur'])
            state['urls'].append(url)
        time.sleep(0.06)
        with lock:
            state['cur'] -= 1
        return {'returncode': 0, 'output': '%s\trefs/heads/main' % ('f' * 40 if 'repo_05' in url else 'a' * 40)}

    with patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git_cmd
        cache.update_distribution([dist_data], max_workers=4)

    assert state['peak'] >= 3 and len(state['urls']) == 6
    assert 'repo_05' not in cache.source_repo_resources
    assert 'repo_00' in cache.source_repo_resources and 'repo_00_alias' in cache.source_repo_resources


@requires_otel
def test_parallel_source_fetch_otel_tracing_and_profiling(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    index_path = write_index_and_distros(tmp_path, {'rolling': _source_repos(6)})

    def slow_source(repo, filepaths=None, metadata=None):
        with cache_profiler_mod.trace_operation('fake:io', fetch_type='git', target=repo.name):
            time.sleep(0.06)
        return _make_source_cache(repo.name)

    slow_source.__name__ = 'git_source_manifest_provider'
    profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True)
    with patch('rosdistro.Distribution.default_source_manifest_providers', [slow_source]):
        generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', max_workers=4, profiler=profiler)

    report = profiler.to_dict(include_trace_events=True)
    profile = report['rosdistroProfile']
    assert any(
        s.startswith('build_cache;distro:rolling;phase:source_fetch;source:repo [via=git];provider:git [ok];fake:io')
        for s in profile['folded_stacks']
    )
    source_tids = {ev['tid'] for ev in report['traceEvents'] if ev.get('args', {}).get('resource_type') == 'source:repo'}
    assert len(source_tids) >= 2
    assert profile['wall_duration_s'] > 0 and profile['total_duration_s'] > profile['wall_duration_s'] * 1.3
    assert profile['by_distro']['rolling']['pct_of_total'] > 90.0
    assert profile['by_phase']['phase:source_fetch']['pct_of_total'] > 80.0
    assert '(wall:' in profiler.format_summary()
    profiler.shutdown()


def test_parallel_source_fetch_works_without_opentelemetry(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cache_profiler_mod, 'HAS_OTEL_API', False)
    monkeypatch.setattr(cache_profiler_mod, 'HAS_OTEL_SDK', False)
    index_path = write_index_and_distros(tmp_path, {'rolling': _source_repos(4)})

    def fake_src(repo, filepaths=None, metadata=None):
        time.sleep(0.02)
        return _make_source_cache(repo.name)

    fake_src.__name__ = 'git_source_manifest_provider'
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        caches = generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', max_workers=4)

    assert len(caches['rolling'].source_repo_resources) == 4
    out = capsys.readouterr().out
    assert all('[rolling] [source:repo] repo_%02d via=git (ok,' % i in out for i in range(4))
