from contextlib import contextmanager
import datetime
import io
import json
import os
import re
import subprocess
import time
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
import yaml

from rosdistro import (
    CacheConfig,
    CacheProfiler,
    DistributionCache,
    FetchReporter,
    RosdistroSpanProcessor,
    format_fetch_event,
    get_provider_name,
    use_profiler,
    use_reporter,
)
import rosdistro.cache_profiler as cache_profiler_mod
from rosdistro.cache_profiler import (
    FetchStats,
    format_duration,
    sanitize_url_for_trace,
    trace_operation,
)
from rosdistro.cli.rosdistro_build_cache import main as build_cache_main
from rosdistro.distribution_cache_generator import generate_distribution_caches
from rosdistro.manifest_provider import SkipManifestProvider
from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
from rosdistro.manifest_provider.cache import CachedSourceManifestProvider
from rosdistro.manifest_provider.git import git_manifest_provider, git_source_manifest_provider
from rosdistro.manifest_provider.github import github_manifest_provider, github_source_manifest_provider
from rosdistro.manifest_provider.gitlab import gitlab_manifest_provider, gitlab_source_manifest_provider
from rosdistro.manifest_provider.tar import tar_manifest_provider, tar_source_manifest_provider
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url
from .helpers import (
    build_tar_bytes,
    init_git_repo,
    make_source_repo_cache,
    mock_http_response,
    pkg_xml,
    sample_dist_file_data,
    src_repo,
    write_index_and_distros,
)

requires_otel = pytest.mark.skipif(
    not (cache_profiler_mod.HAS_OTEL_API and cache_profiler_mod.HAS_OTEL_SDK),
    reason='opentelemetry-api / opentelemetry-sdk not installed',
)


def _make_full_source_cache(sha, pkg_name='shared_pkg', stars=42, desc='Shared repo'):
    rc = make_source_repo_cache(
        ref=sha,
        stars=stars,
        description=desc,
        tags=['ros2'],
        last_commit_time='2026-04-01T12:00:00Z',
        contributing='# Contributing',
        readme='# Root README',
    )
    for res_name, val in (
        ('package.xml', pkg_xml(pkg_name, '1.0.0')),
        ('README.md', '# Shared README'),
        ('CHANGELOG.rst', '1.0.0'),
        ('launch_files', ['launch/run.launch.py']),
        ('msg_files', ['msg/A.msg']),
        ('srv_files', []),
        ('action_files', []),
        ('msg_definitions', {'msg/A.msg': 'int32 a'}),
        ('srv_definitions', {}),
        ('action_definitions', {}),
        ('plugin_definitions', {}),
        ('launch_summaries', {}),
    ):
        rc.add(pkg_name, pkg_name, val, res_name)
    return rc


def test_helper_functions_and_stats():
    for fn, expected in (
        (github_manifest_provider, 'github'),
        (github_source_manifest_provider, 'github'),
        (gitlab_manifest_provider, 'gitlab'),
        (gitlab_source_manifest_provider, 'gitlab'),
        (bitbucket_manifest_provider, 'bitbucket'),
        (git_manifest_provider, 'git'),
        (git_source_manifest_provider, 'git'),
        (tar_manifest_provider, 'tar'),
        (tar_source_manifest_provider, 'tar'),
        ('custom', 'custom'),
        (None, 'unknown'),
    ):
        assert get_provider_name(fn) == expected

    def my_custom_manifest_provider():
        pass

    assert get_provider_name(my_custom_manifest_provider) == 'my_custom'

    assert sanitize_url_for_trace('https://user:secret@github.com/org/repo.git') == 'https://github.com/org/repo.git'
    assert sanitize_url_for_trace('https://token@gitlab.com:8443/org/repo.git?a=1') == 'https://gitlab.com:8443/org/repo.git?a=1'
    assert sanitize_url_for_trace('https://github.com/org/repo.git') == 'https://github.com/org/repo.git'
    for raw_url, expected_url in (
        ('https://user:s3cr3t@example.com:99999/repo.git', 'https://example.com:99999/repo.git'),
        ('https://user:pass@github.com:badport/org/repo.git', 'https://github.com:badport/org/repo.git'),
        ('https://user:p[ass@example.com/repo.git', 'https://example.com/repo.git'),
        ('https://user:s3cr3t@[::1]:8443/repo.git', 'https://[::1]:8443/repo.git'),
        ('https://gitlab.example.com/org/repo.git?private_token=glpat-SECRET&ref=main',
         'https://gitlab.example.com/org/repo.git?private_token=REDACTED&ref=main'),
        ('https://example.com/r.git?a=1&X-Amz-Signature=deadbeef&access_token=tok',
         'https://example.com/r.git?a=1&X-Amz-Signature=REDACTED&access_token=REDACTED'),
        ('user:s3cr3t@github.com:org/repo.git', 'github.com:org/repo.git'),
        ('0123456789abcdef0123456789abcdef01234567@github.com:org/repo.git', 'github.com:org/repo.git'),
        ('git@github.com:org/repo.git', 'git@github.com:org/repo.git'),
        (None, ''),
    ):
        sanitized = sanitize_url_for_trace(raw_url)
        assert sanitized == expected_url
        for secret in ('s3cr3t', 'glpat-SECRET', 'p[ass', 'deadbeef', '0123456789abcdef0123456789abcdef01234567'):
            assert secret not in sanitized
    assert sanitize_url_for_trace('https://user:p\n[ass@example.com/repo.git') == '<redacted-url>'

    assert format_duration(0.1234) == '0.123s'
    assert format_duration(75.5) == '1m 15.50s'
    assert format_duration(3725.2) == '1h 02m 05.2s'

    msg = format_fetch_event(
        'release:package.xml', 'my_pkg', 'github',
        status='ok', duration_s=0.125, dist_name='rolling', detail='version=1.0.0-1',
    )
    assert msg == '  [rolling] [release:package.xml] my_pkg via=github (ok, 0.125s, version=1.0.0-1)'

    stats = FetchStats()
    for val in (0.1, 0.2, 0.3, 0.4, 1.0):
        stats.add(val, self_s=val / 2.0, status='ok')
    d = stats.to_dict(total_run_s=4.0)
    assert d['count'] == 5
    assert d['total_s'] == pytest.approx(2.0)
    assert d['self_s'] == pytest.approx(1.0)
    assert d['pct_of_total'] == pytest.approx(50.0)
    assert d['min_s'] == pytest.approx(0.1)
    assert d['max_s'] == pytest.approx(1.0)
    assert d['p50_s'] == pytest.approx(0.3)
    assert d['statuses'] == {'ok': 5}


@requires_otel
def test_profiler_deferred_labels_self_time_invariant_and_otel_export():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode

    exporter = InMemorySpanExporter()
    external_provider = TracerProvider(shutdown_on_exit=False)
    external_provider.add_span_processor(SimpleSpanProcessor(exporter))

    profiler = CacheProfiler(
        enabled=True, record_spans=True, record_trace_events=True,
        console_stream=io.StringIO(), tracer_provider=external_provider,
    )
    assert isinstance(profiler.span_processor, RosdistroSpanProcessor)

    with use_profiler(profiler):
        with profiler.span('build_cache', kind='root'):
            with profiler.span('distro:rolling', kind='distro', dist_name='rolling'):
                with profiler.span('phase:release_fetch', kind='phase', dist_name='rolling'):
                    with profiler.span(
                        'release:package.xml', kind='fetch', resource_type='release:package.xml',
                        target='pkg_<special>&"1"', dist_name='rolling', deferred_label=True,
                    ) as fspan:
                        with profiler.span('provider:github', kind='provider', fetch_type='github'):
                            with profiler.span('http:get', kind='operation', fetch_type='github'):
                                time.sleep(0.01)
                        fspan.fetch_type = 'github'
                        fspan.status = 'ok'
                    with profiler.span(
                        'release:README.md', kind='fetch', resource_type='release:README.md',
                        target='broken_pkg', dist_name='rolling',
                    ) as fail_span:
                        fail_span.fetch_type = 'failed'
                        fail_span.status = 'failed'

    profiler.shutdown()
    assert not profiler.has_active_span()

    folded = profiler.get_folded_stacks()
    child_stack = (
        'build_cache;distro:rolling;phase:release_fetch;'
        'release:package.xml [via=github];provider:github [ok];http:get [via=github]'
    )
    assert child_stack in folded and folded[child_stack] >= 5000

    total_folded_s = sum(folded.values()) / 1_000_000.0
    assert total_folded_s == pytest.approx(profiler.total_duration_s(), rel=0.05, abs=0.002)

    by_name = {s.name: s for s in exporter.get_finished_spans()}
    assert 'build_cache' in by_name
    assert by_name['release:package.xml'].attributes['rosdistro.fetch_type'] == 'github'
    assert by_name['release:package.xml'].attributes['rosdistro.distro'] == 'rolling'
    assert by_name['http:get'].parent.span_id == by_name['provider:github'].context.span_id
    assert by_name['release:README.md'].status.status_code == StatusCode.ERROR
    external_provider.shutdown()


def test_missing_opentelemetry_graceful_fallback_and_clear_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cache_profiler_mod, 'HAS_OTEL_API', False)
    monkeypatch.setattr(cache_profiler_mod, 'HAS_OTEL_SDK', False)

    reporter_only = CacheProfiler(enabled=True, record_spans=False)
    with use_profiler(reporter_only):
        with reporter_only.span('build_cache', kind='root') as sp:
            with trace_operation('http:get', fetch_type='github', target='https://example.com'):
                deadline = time.perf_counter() + 0.002
                while time.perf_counter() < deadline:
                    time.sleep(0.001)
            assert sp.duration_s == 0.0
        assert sp.duration_s >= 0.001

    with pytest.raises(RuntimeError, match=r'rosdistro\[profile\]'):
        CacheProfiler(enabled=True, record_spans=True)

    index_path = write_index_and_distros(tmp_path, {'rolling': {}})
    assert build_cache_main([index_path, 'rolling', '--profile']) == 1
    assert 'rosdistro[profile]' in capsys.readouterr().err


@pytest.mark.parametrize('with_otel', [False, pytest.param(True, marks=requires_otel)])
def test_homogenized_console_output_and_profiling_across_fetch_types(tmp_path, monkeypatch, capsys, with_otel):
    monkeypatch.chdir(tmp_path)
    sha = 'a' * 40
    repos_a = {
        'shared_repo': {
            'release': {
                'packages': ['shared_pkg'],
                'tags': {'release': 'release/shared/{package}/{version}'},
                'url': 'https://github.com/org/shared-release.git',
                'version': '1.0.0-1',
            },
            'source': {'type': 'git', 'url': 'https://github.com/org/shared.git', 'version': 'main'},
        },
        'release_only_repo': {
            'release': {
                'packages': ['rel_only_pkg'],
                'tags': {'release': 'release/rel_only/{package}/{version}'},
                'url': 'https://gitlab.com/org/rel-only-release.git',
                'version': '2.0.0-1',
            },
        },
        'failing_source_repo': {
            'source': {'type': 'git', 'url': 'https://github.com/org/broken.git', 'version': 'main'},
        },
    }
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos_a, 'distro_b': {'shared_repo': repos_a['shared_repo']}})

    def gh_rel(_dist_name, repo, pkg_name, filepath='package.xml'):
        if 'github.com' not in repo.url:
            raise SkipManifestProvider('not github')
        if filepath == 'package.xml':
            return pkg_xml(pkg_name, '1.0.0')
        return '# Shared README\n' if filepath == 'README.md' else None

    gh_rel.__name__ = 'github_manifest_provider'

    def gl_rel(_dist_name, repo, pkg_name, filepath='package.xml'):
        if 'gitlab.com' not in repo.url:
            raise SkipManifestProvider('not gitlab')
        return pkg_xml(pkg_name, '2.0.0') if filepath == 'package.xml' else '# GitLab doc\n'

    gl_rel.__name__ = 'gitlab_manifest_provider'

    def gh_src(repo, filepaths=None, metadata=None):
        if 'broken' in repo.url:
            raise RuntimeError('404 Not Found')
        return _make_full_source_cache(sha)

    gh_src.__name__ = 'github_source_manifest_provider'

    profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True, debug=False) if with_otel else None
    with patch('rosdistro.Distribution.default_manifest_providers', [gh_rel, gl_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [gh_src]):
        caches = generate_distribution_caches(
            index_path, dist_names=['distro_a', 'distro_b'],
            preclean=False, config='extended', debug=False, profiler=profiler,
        )

    out = capsys.readouterr().out
    for expected in (
        '[distro_a] [release:package.xml] shared_pkg via=github (ok,',
        '[distro_a] [release:README.md] shared_pkg via=github (ok,',
        '[distro_a] [release:CHANGELOG.rst] shared_pkg via=github (not_found,',
        '[distro_a] [release:package.xml] rel_only_pkg via=gitlab (ok,',
        '[distro_a] [source:repo] shared_repo via=github (ok,',
        '[distro_a] [source:repo] failing_source_repo via=failed (failed,',
        '[distro_b] [release:package.xml] shared_pkg via=local_neighbor (ok,',
        'neighbor=distro_a',
        '[distro_b] [release:README.md] shared_pkg via=local_neighbor (ok,',
        '[distro_b] [release:CHANGELOG.rst] shared_pkg via=local_neighbor (not_found,',
        '[distro_b] [source:repo] shared_repo via=local_neighbor (ok,',
        'release fetch summary [distro_a]',
        'source fetch summary [distro_b]',
    ):
        assert expected in out
    for forbidden in ('via=skipped', 'updated manifest of package', 'dist cache fetch', 'dist cache source fetch'):
        assert forbidden not in out

    if with_otel:
        profile = profiler.to_dict()['rosdistroProfile']
        assert {'release:package.xml', 'release:README.md', 'release:CHANGELOG.rst', 'source:repo', 'cache:load'} <= set(profile['by_resource_type'])
        assert {'github', 'gitlab', 'local_neighbor', 'failed', 'skipped'} <= set(profile['by_fetch_type'])

    # Persist distro_a cache and rebuild with debug=True
    (tmp_path / 'distro_a-extended-cache.json').write_text(json.dumps(caches['distro_a'].get_data(version=3)))
    warm_profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True, debug=True) if with_otel else None
    with patch('rosdistro.Distribution.default_manifest_providers', [gh_rel, gl_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [gh_src]):
        generate_distribution_caches(
            index_path, dist_names=['distro_a'],
            preclean=False, config='extended', debug=True, profiler=warm_profiler,
        )

    warm_out = capsys.readouterr().out
    for expected in (
        '[distro_a] [cache:load] distro_a via=local_file (ok,',
        '[distro_a] [cache:validate_source_ref] shared_repo via=ttl_skip (kept,',
        '[distro_a] [release:package.xml] shared_pkg via=cache (ok,',
        '[distro_a] [release:README.md] shared_pkg via=cache (ok,',
        '[distro_a] [release:CHANGELOG.rst] shared_pkg via=cache (not_found,',
        '[distro_a] [source:repo] shared_repo via=cache (ok,',
        '[distro_a] [source:repo] failing_source_repo via=cached_failure (skipped,',
        '[distro_a] [source:repo] release_only_repo via=skipped (skipped,',
    ):
        assert expected in warm_out

    if with_otel:
        warm_profile = warm_profiler.to_dict()['rosdistroProfile']
        assert {'cache', 'ttl_skip', 'cached_failure', 'local_file'} <= set(warm_profile['by_fetch_type'])
        assert {'sanitize:xml', 'json:load'} <= set(warm_profile['by_operation'])


@requires_otel
def test_real_providers_sub_resource_and_operation_tracing(tmp_path):
    """Verify github, gitlab, bitbucket, git, and tar providers record sub-resources and operations."""
    profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True)
    gh_src_repo = src_repo('https://github.com/org/gh_repo.git', name='gh_repo')
    gh_rel_repo = ReleaseRepositorySpecification('gh_repo', {
        'url': 'https://github.com/org/gh_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })
    gh_tree = {
        'sha': 'b' * 40, 'truncated': False,
        'tree': [
            {'path': p, 'type': 'blob'} for p in (
                'README.md', 'CONTRIBUTING.md', 'pkg_gh/package.xml', 'pkg_gh/README.md',
                'pkg_gh/launch/a.launch.py', 'pkg_gh/msg/Foo.msg', 'pkg_gh/srv/Bar.srv', 'pkg_gh/action/Baz.action',
            )
        ],
    }
    rate_limit_calls = {'n': 0}

    def fake_gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if 'raw.githubusercontent.com/org/gh_repo-release' in url and rate_limit_calls['n'] == 0:
            rate_limit_calls['n'] += 1
            raise HTTPError(url, 429, 'Too Many Requests', {'Retry-After': '0.01'}, io.BytesIO(b'rate limit'))
        if '/commits/' in url:
            return mock_http_response('a' * 40)
        if '/git/trees/' in url:
            return mock_http_response(gh_tree)
        if url.endswith('/repos/org/gh_repo'):
            return mock_http_response({'stargazers_count': 7, 'description': 'desc', 'topics': ['ros2'], 'pushed_at': '2026-01-01T00:00:00Z'})
        if url.endswith('package.xml'):
            return mock_http_response(pkg_xml('pkg_gh', '1.0.0'))
        if url.endswith('README.md'):
            return mock_http_response('# README')
        if url.endswith('CONTRIBUTING.md'):
            return mock_http_response('# Contrib')
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    gl_src_repo = src_repo('https://gitlab.com/org/gl_repo.git', name='gl_repo')
    gl_rel_repo = ReleaseRepositorySpecification('gl_repo', {
        'url': 'https://gitlab.com/org/gl_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })

    def fake_gl_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/repository/commits?' in url:
            return mock_http_response([{'id': 'c' * 40, 'committed_date': '2026-01-01T00:00:00Z'}])
        if '/repository/tree?' in url:
            return mock_http_response([{'path': 'pkg_gl/package.xml', 'type': 'blob'}])
        if url.endswith('/projects/org%2Fgl_repo/'):
            return mock_http_response({'star_count': 3, 'description': 'gl', 'tag_list': []})
        if 'package.xml/raw' in url or 'pkg_gl%2Fpackage.xml/raw' in url:
            return mock_http_response(pkg_xml('pkg_gl', '1.0.0'))
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    bb_rel_repo = ReleaseRepositorySpecification('bb_repo', {
        'url': 'https://bitbucket.org/org/bb_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })
    tar_bytes = build_tar_bytes({
        'tar_pkg-1.0/package.xml': pkg_xml('tar_pkg', '1.0.0'),
        'tar_pkg-1.0/README.md': '# Tar README',
    })
    tar_src_repo = src_repo('https://example.com/tar_pkg.tar.gz', repo_type='tar', version=None, name='tar_repo')
    tar_rel_repo = ReleaseRepositorySpecification('tar_repo', {
        'type': 'tar', 'url': 'https://example.com/tar_pkg.tar.gz',
        'version': '1.0.0-1', 'tags': {'release': 'tar_pkg-1.0'},
    })

    git_dir = tmp_path / 'cloned_git_repo'
    (git_dir / 'pkg_git').mkdir(parents=True)
    (git_dir / 'README.md').write_text('# Git Root')
    (git_dir / 'pkg_git' / 'package.xml').write_text(pkg_xml('pkg_git', '1.0.0'))
    git_src_repo = src_repo('https://example.com/git_repo.git', name='git_repo')

    @contextmanager
    def fake_clone(_url, _ref):
        yield str(git_dir)

    class FakeGit:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def command(self, *args):
            if args[0] == 'rev-parse':
                return {'returncode': 0, 'output': 'd' * 40}
            if args[0] == 'log':
                return {'returncode': 0, 'output': '2026-02-01T00:00:00Z'}
            return {'returncode': 0, 'output': ''}

    with use_profiler(profiler), \
            profiler.span('build_cache', kind='root'), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_gh_urlopen), \
            patch('rosdistro.manifest_provider.github.time.sleep', return_value=None), \
            patch.object(gh_rel_repo, 'has_remote_tag', return_value=True), \
            patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=fake_gl_urlopen), \
            patch('rosdistro.manifest_provider.bitbucket.urlopen', return_value=mock_http_response(pkg_xml('pkg_bb', '1.0.0'))), \
            patch.object(bb_rel_repo, 'has_remote_tag', return_value=True), \
            patch('rosdistro.manifest_provider.tar.urlopen', side_effect=lambda *a, **kw: mock_http_response(tar_bytes)), \
            patch('rosdistro.manifest_provider.git._temp_git_clone', fake_clone), \
            patch('rosdistro.manifest_provider.git.Git', FakeGit):
        assert '<name>pkg_gh</name>' in github_manifest_provider('rolling', gh_rel_repo, 'pkg_gh')
        assert github_source_manifest_provider(gh_src_repo) is not None
        assert '<name>pkg_gl</name>' in gitlab_manifest_provider('rolling', gl_rel_repo, 'pkg_gl')
        assert gitlab_source_manifest_provider(gl_src_repo) is not None
        assert '<name>pkg_bb</name>' in bitbucket_manifest_provider('rolling', bb_rel_repo, 'pkg_bb')
        assert '<name>tar_pkg</name>' in tar_manifest_provider('rolling', tar_rel_repo, 'tar_pkg')
        assert tar_source_manifest_provider(tar_src_repo) is not None
        assert git_source_manifest_provider(git_src_repo) is not None

    profile = profiler.to_dict()['rosdistroProfile']
    sub_pairs = {(row['resource_type'], row['fetch_type']) for row in profile['by_sub_resource_and_fetch_type']}
    for provider in ('github', 'gitlab', 'git', 'tar'):
        for res in (
            'source:repo_tree', 'source:partition_tree', 'source:package.xml',
            'source:launch_files', 'source:msg_files', 'source:srv_files', 'source:action_files',
        ):
            assert (res, provider) in sub_pairs
    assert {
        ('source:metadata:repo_info', 'github'),
        ('source:metadata:contributing', 'github'),
        ('source:metadata:readme', 'github'),
        ('source:metadata:repo_info', 'gitlab'),
        ('source:metadata:last_commit_time', 'git'),
    } <= sub_pairs
    assert {'http:get', 'http:rate_limit_sleep', 'tar:extract', 'fs:list_repo_files'} <= set(profile['by_operation'])


@requires_otel
def test_provider_fallback_traced_in_flamegraph():
    cache = DistributionCache('rolling', distribution_file_data=sample_dist_file_data(), config=CacheConfig.extended())
    repo = cache.distribution_file.repositories['my_repo'].source_repository

    def gh_fail(_repo, filepaths=None, metadata=None):
        time.sleep(0.005)
        raise RuntimeError('transient timeout')

    gh_fail.__name__ = 'github_source_manifest_provider'

    def git_ok(_repo, filepaths=None, metadata=None):
        time.sleep(0.005)
        rc = SourceRepositoryCache.from_ref('e' * 40)
        rc.add('my_pkg', '', pkg_xml('my_pkg', '1.0.0'), 'package.xml')
        return rc

    git_ok.__name__ = 'git_source_manifest_provider'

    provider = CachedSourceManifestProvider(cache, [gh_fail, git_ok])
    profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True)
    with use_profiler(profiler), profiler.span('build_cache', kind='root'):
        with profiler.span(
            'source:repo', kind='fetch', resource_type='source:repo',
            target='my_repo', dist_name='rolling', deferred_label=True,
        ) as sp:
            assert provider(repo) is not None
            sp.fetch_type = provider.last_fetch_info['fetch_type']
            sp.status = provider.last_fetch_info['status']

    assert provider.last_fetch_info['fetch_type'] == 'git'
    folded = profiler.get_folded_stacks()
    assert any('source:repo [via=git];provider:github [failed]' in s for s in folded)
    assert any('source:repo [via=git];provider:git [ok]' in s for s in folded)


@requires_otel
def test_on_disk_neighbor_load_and_ls_remote_validation_traced(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sha = 'f' * 40
    repos = {
        'shared_repo': {
            'release': {
                'packages': ['shared_pkg'],
                'tags': {'release': 'release/shared/{package}/{version}'},
                'url': 'https://github.com/org/shared-release.git',
                'version': '1.0.0-1',
            },
            'source': {'type': 'git', 'url': 'https://github.com/org/shared.git', 'version': 'main'},
        },
    }
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos, 'distro_b': repos})

    neighbor = DistributionCache(
        'distro_a',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=CacheConfig.extended(),
    )
    neighbor.release_resources['shared_pkg'] = {
        'version': '1.0.0-1', 'package.xml': pkg_xml('shared_pkg', '1.0.0'),
        'README.md': '# Neighbor README', 'CHANGELOG.rst': None,
    }
    rc = _make_full_source_cache(sha, stars=10, desc='d')
    rc.set_last_update_time(datetime.datetime.now() - datetime.timedelta(hours=3))
    neighbor.source_repo_resources['shared_repo'] = rc
    (tmp_path / 'distro_a-extended-cache.json').write_text(json.dumps(neighbor.get_data(version=3)))

    profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True)
    with patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main' % sha}
        generate_distribution_caches(
            index_path, dist_names=['distro_b'], preclean=False, config='extended', profiler=profiler,
        )

    profile = profiler.to_dict()['rosdistroProfile']
    assert 'cache:neighbor_load' in profile['by_resource_type']
    assert 'neighbor:lookup' in profile['by_operation']
    assert 'local_neighbor' in profile['by_fetch_type']


@requires_otel
def test_cli_profiling_flags_artifacts_and_error_reporting(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    repos = {
        'demo_repo': {
            'release': {
                'packages': ['demo_pkg'],
                'tags': {'release': 'release/demo/{package}/{version}'},
                'url': 'https://github.com/org/demo-release.git',
                'version': '1.0.0-1',
            },
            'source': {'type': 'git', 'url': 'https://github.com/org/demo.git', 'version': 'main'},
        },
    }
    index_path = write_index_and_distros(tmp_path, {'rolling': repos})

    def fake_rel(_dist_name, _repo, pkg_name, filepath='package.xml'):
        return pkg_xml(pkg_name, '1.0.0') if filepath == 'package.xml' else '# doc'

    fake_rel.__name__ = 'github_manifest_provider'

    def fake_src(_repo, filepaths=None, metadata=None):
        rc = SourceRepositoryCache.from_ref('1' * 40)
        rc.add('demo_pkg', '', pkg_xml('demo_pkg', '1.0.0'), 'package.xml')
        return rc

    fake_src.__name__ = 'github_source_manifest_provider'

    prof_dir = tmp_path / 'prof_out'
    custom_folded = tmp_path / 'custom.folded'
    custom_json = tmp_path / 'custom.json'

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        rc = build_cache_main([
            index_path, 'rolling', '--extended',
            '--profile-dir', str(prof_dir),
            '--profile-folded', str(custom_folded),
            '--profile-json', str(custom_json),
        ])

    assert not rc
    stdout = capsys.readouterr().out
    for marker in ('ROSDISTRO CACHE PROFILING SUMMARY', 'By Fetch Type', 'By Resource Type', 'By Resource Type x Fetch Type', 'speedscope.app'):
        assert marker in stdout

    for p in (prof_dir / 'profile-stacks.folded', prof_dir / 'profile-trace.json', prof_dir / 'profile-summary.txt', custom_folded, custom_json):
        assert p.exists() and p.stat().st_size > 0

    folded_text = custom_folded.read_text(encoding='utf-8')
    for phase in ('phase:write_cache', 'phase:release_fetch', 'phase:source_fetch'):
        assert phase in folded_text
    folded_lines = [line for line in folded_text.splitlines() if line]
    assert folded_lines and all(re.match(r'^.+ \d+$', line) for line in folded_lines)

    trace_payload = json.loads(custom_json.read_text(encoding='utf-8'))
    assert trace_payload['traceEvents']
    for ev in trace_payload['traceEvents']:
        assert ev['ph'] == 'X' and isinstance(ev['ts'], int) and isinstance(ev['dur'], int)
        assert {'name', 'cat', 'pid', 'tid'} <= set(ev)
    assert 'cache:write' in trace_payload['rosdistroProfile']['by_resource_type']
    assert {'yaml:dump', 'gzip:write'} <= set(trace_payload['rosdistroProfile']['by_operation'])

    # Profiling artifacts are still written when a strict build fails
    err_folded = tmp_path / 'err_stacks.folded'

    def failing_rel(*_args, **_kwargs):
        raise RuntimeError('boom')

    failing_rel.__name__ = 'github_manifest_provider'
    with patch('rosdistro.Distribution.default_manifest_providers', [failing_rel]):
        err_rc = build_cache_main([index_path, 'rolling', '--preclean', '--strict', '--profile-folded', str(err_folded)])
    assert err_rc == 1
    assert err_folded.exists() and 'phase:release_fetch' in err_folded.read_text(encoding='utf-8')
    assert 'ROSDISTRO CACHE PROFILING SUMMARY' in capsys.readouterr().out


@pytest.mark.parametrize('with_otel', [False, pytest.param(True, marks=requires_otel)])
def test_custom_resource_generic_reporting_and_env_profile_dir(tmp_path, monkeypatch, capsys, with_otel):
    monkeypatch.chdir(tmp_path)
    repos = {
        'custom_repo': {
            'release': {
                'packages': ['custom_pkg'],
                'tags': {'release': 'release/custom/{package}/{version}'},
                'url': 'https://github.com/org/custom-release.git',
                'version': '1.0.0-1',
            },
            'source': {'type': 'git', 'url': 'https://github.com/org/custom.git', 'version': 'main'},
        },
    }
    index_path = write_index_and_distros(tmp_path, {'rolling': repos})
    cfg_path = tmp_path / 'custom_cfg.yaml'
    cfg_path.write_text(yaml.safe_dump({
        'release_package_resources': {'package.xml': True, 'LICENSE': True},
        'source_package_resources': {'package.xml': True, 'LICENSE': True},
    }))

    def fake_rel(_dist_name, _repo, pkg_name, filepath='package.xml'):
        return pkg_xml(pkg_name, '1.0.0') if filepath == 'package.xml' else 'BSD-3-Clause'

    fake_rel.__name__ = 'github_manifest_provider'

    def fake_src(_repo, filepaths=None, metadata=None):
        rc = SourceRepositoryCache.from_ref('2' * 40)
        rc.add('custom_pkg', '', pkg_xml('custom_pkg', '1.0.0'), 'package.xml')
        if filepaths and 'LICENSE' in filepaths:
            rc.add('custom_pkg', '', 'BSD-3-Clause', 'LICENSE')
        return rc

    fake_src.__name__ = 'github_source_manifest_provider'

    env_prof_dir = tmp_path / 'env_prof'
    env_patch = {'ROSDISTRO_PROFILE_DIR': str(env_prof_dir)} if with_otel else {}
    with patch.dict(os.environ, env_patch, clear=False), \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        rc = build_cache_main([index_path, 'rolling', '--config', str(cfg_path)])

    assert not rc
    out = capsys.readouterr().out
    for expected in (
        '[rolling] [release:package.xml] custom_pkg via=github (ok,',
        '[rolling] [release:LICENSE] custom_pkg via=github (ok,',
        '[rolling] [source:repo] custom_repo via=github (ok,',
        '[rolling] [cache:write] rolling-cache.yaml via=legacy_yaml (ok,',
        '[rolling] [cache:write] rolling-extended-cache.json via=extended_json (ok,',
        '[rolling] [cache:write] rolling-extended-cache.json.gz via=extended_gzip (ok,',
    ):
        assert expected in out
    if with_otel:
        assert (env_prof_dir / 'profile-stacks.folded').exists()
        trace_data = json.loads((env_prof_dir / 'profile-trace.json').read_text(encoding='utf-8'))
        assert 'release:LICENSE' in trace_data['rosdistroProfile']['by_resource_type']


def test_update_distribution_validation_console_output(capsys):
    dist_data = {
        'type': 'distribution', 'version': 2,
        'repositories': {
            'ttl_repo': {'source': {'type': 'git', 'url': 'https://example.com/fresh.git', 'version': 'main'}},
            'ls_remote_repo': {'source': {'type': 'git', 'url': 'https://example.com/stale.git', 'version': 'main'}},
        },
    }
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.extended())
    now = datetime.datetime.now()
    old = now - datetime.timedelta(hours=3)
    for name, ref, ts in (('ttl_repo', 'a' * 40, now), ('ls_remote_repo', 'b' * 40, old), ('obsolete_repo', 'c' * 40, old)):
        rc = SourceRepositoryCache.from_ref(ref)
        rc.add('pkg', '', pkg_xml('pkg'), 'package.xml')
        rc.set_last_update_time(ts)
        cache.source_repo_resources[name] = rc

    with use_reporter(FetchReporter(debug=False)), patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main' % ('b' * 40)}
        cache.update_distribution([dist_data])

    out = capsys.readouterr().out
    assert '- validated 0 release package cache entries' in out
    assert '[rolling] [cache:validate_source_ref] ls_remote_repo via=git_ls_remote (kept,' in out
    assert '[rolling] [cache:validate_source_ref] obsolete_repo via=obsolete (dropped,' in out
    assert '- validated 3 source repository cache entries (kept=2, dropped=1' in out


@requires_otel
def test_real_local_git_commands_and_update_validation_traced(tmp_path, monkeypatch, capsys):
    """Exercise real local git subprocess calls (clone, rev-parse, log, ls-remote) without network."""
    monkeypatch.chdir(tmp_path)
    repo_dir = init_git_repo(tmp_path / 'local_git_repo', {
        'package.xml': pkg_xml('local_pkg', '1.0.0'),
        'README.md': '# Local Repo\n',
    })
    head_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=str(repo_dir), text=True).strip()
    repo_url = path_to_url(repo_dir)
    dist_data = {
        'type': 'distribution', 'version': 2,
        'repositories': {
            'ttl_repo': {'source': {'type': 'git', 'url': 'https://example.com/fresh.git', 'version': 'main'}},
            'pinned_repo': {'source': {'type': 'git', 'url': repo_url, 'version': head_sha}},
            'known_repo': {'source': {'type': 'git', 'url': 'https://example.com/known.git', 'version': 'main'}},
            'ls_remote_repo': {'source': {'type': 'git', 'url': repo_url, 'version': 'main'}},
        },
    }
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.extended())
    now = datetime.datetime.now()
    old = now - datetime.timedelta(hours=3)
    for name, ref, ts in (
        ('ttl_repo', head_sha, now),
        ('pinned_repo', head_sha, old),
        ('known_repo', '9' * 40, old),
        ('ls_remote_repo', head_sha, old),
        ('obsolete_repo', head_sha, old),
    ):
        rc = SourceRepositoryCache.from_ref(ref)
        rc.add('local_pkg', '', pkg_xml('local_pkg', '1.0.0'), 'package.xml')
        rc.set_last_update_time(ts)
        cache.source_repo_resources[name] = rc

    profiler = CacheProfiler(enabled=True, record_spans=True, record_trace_events=True, debug=False)
    with use_profiler(profiler), profiler.span('build_cache', kind='root'):
        with profiler.span('distro:rolling', kind='distro', dist_name='rolling'):
            cache.update_distribution(
                [dist_data],
                known_remote_refs={('https://example.com/known.git', 'main'): '9' * 40},
            )
            with profiler.span(
                'source:repo', kind='fetch', resource_type='source:repo',
                fetch_type='git', target='local_repo', dist_name='rolling',
            ):
                fetched = git_source_manifest_provider(src_repo(repo_url, name='local_repo'))
                assert fetched is not None and fetched.ref() == head_sha

    out = capsys.readouterr().out
    assert '[rolling] [cache:validate_source_ref] ls_remote_repo via=git_ls_remote (kept,' in out
    assert '[rolling] [cache:validate_source_ref] obsolete_repo via=obsolete (dropped,' in out
    assert 'via=ttl_skip' not in out

    profile = profiler.to_dict()['rosdistroProfile']
    pairs = {(r['resource_type'], r['fetch_type']) for r in profile['by_resource_and_fetch_type']}
    assert {
        ('cache:validate_source_ref', 'ttl_skip'),
        ('cache:validate_source_ref', 'pinned_hash'),
        ('cache:validate_source_ref', 'known_remote_ref'),
        ('cache:validate_source_ref', 'git_ls_remote'),
        ('cache:validate_source_ref', 'obsolete'),
    } <= pairs
    assert {'git:ls-remote', 'git:clone', 'git:rev-parse', 'git:log'} <= set(profile['by_operation'])
