import io
import time

import pytest

from rosdistro import (
    CacheProfiler,
    RosdistroSpanProcessor,
    format_fetch_event,
    get_provider_name,
    use_profiler,
)
import rosdistro.cache_profiler as cache_profiler_mod
from rosdistro.cache_profiler import (
    FetchStats,
    format_duration,
    sanitize_url_for_trace,
)
from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
from rosdistro.manifest_provider.git import git_manifest_provider, git_source_manifest_provider
from rosdistro.manifest_provider.github import github_manifest_provider, github_source_manifest_provider
from rosdistro.manifest_provider.gitlab import gitlab_manifest_provider, gitlab_source_manifest_provider
from rosdistro.manifest_provider.tar import tar_manifest_provider, tar_source_manifest_provider

requires_otel = pytest.mark.skipif(
    not (cache_profiler_mod.HAS_OTEL_API and cache_profiler_mod.HAS_OTEL_SDK),
    reason='opentelemetry-api / opentelemetry-sdk not installed',
)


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
