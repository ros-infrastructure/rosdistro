import json
import socket
import threading
import time
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from rosdistro.manifest_provider import gitlab as gitlab_mp
from rosdistro.rate_limiter import (
    HostRateLimitError,
    RateLimiter,
    extract_host,
    is_git_rate_limit_error,
    open_url_with_backoff,
    parse_rate_limit_reset,
    parse_retry_after,
    run_git_with_backoff,
    use_rate_limiter,
)

from .helpers import mock_http_response as _mock_http_response


def test_rate_limiter_url_and_header_helpers():
    assert extract_host('https://API.GitHub.com/repos/ros/genmsg') == 'api.github.com'
    assert extract_host(Request('https://gitlab.com/api/v4/projects')) == 'gitlab.com'
    assert extract_host('git@github.com:ros/genmsg.git') == 'github.com'
    assert extract_host('ssh://git@gitlab.com/org/repo.git') == 'gitlab.com'
    assert extract_host('/tmp/local/repo') is None
    assert extract_host('./relative/repo') is None
    assert extract_host('file:///tmp/repo') is None
    assert extract_host('http://127.0.0.1:8080/repo') is None
    assert extract_host('http://localhost/repo') is None
    assert extract_host(r'C:\repos\pkg') is None

    assert parse_retry_after('12') == 12.0
    assert parse_retry_after('-5') == 0.0
    assert parse_retry_after('Wed, 21 Oct 2015 07:28:10 GMT', now_wall=1445412480.0) == 10.0
    assert parse_retry_after('not-a-date') is None
    assert parse_retry_after(MagicMock()) is None

    assert parse_rate_limit_reset('1700000100', now_wall=1700000040.0) == 60.0
    assert parse_rate_limit_reset('45') == 45.0
    assert parse_rate_limit_reset('bad') is None

    assert is_git_rate_limit_error('fatal: unable to access: The requested URL returned error: 429')
    assert is_git_rate_limit_error('remote: You have exceeded a secondary rate limit')
    assert is_git_rate_limit_error('HTTP 429 Too Many Requests')
    assert not is_git_rate_limit_error('fatal: repository not found (404)')
    assert not is_git_rate_limit_error('')


def test_rate_limiter_pacing_isolation_and_concurrency_cap():
    now = [100.0]
    sleeps = []

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt

    limiter = RateLimiter(
        http_host_intervals={'api.github.com': 0.5, 'gitlab.com': 0.2},
        http_host_concurrency={'api.github.com': 2, 'gitlab.com': 2},
        monotonic_fn=lambda: now[0],
        wall_time_fn=lambda: 1700000000.0,
    )

    # First slot on each host is immediate; second slot on same host is paced
    with limiter.request_slot('http', 'api.github.com', sleep_fn=fake_sleep):
        pass
    with limiter.request_slot('http', 'gitlab.com', sleep_fn=fake_sleep):
        pass
    assert sleeps == []

    with limiter.request_slot('http', 'api.github.com', sleep_fn=fake_sleep):
        pass
    assert sleeps == [0.5]

    # Local/empty host is never paced
    with limiter.request_slot('http', None, sleep_fn=fake_sleep):
        pass
    assert sleeps == [0.5]

    # Concurrency cap restricts active in-flight slots per host and traces contended waits
    from rosdistro import cache_profiler as cache_profiler_mod

    cap_limiter = RateLimiter(
        http_host_intervals={'api.github.com': 0.0},
        http_host_concurrency={'api.github.com': 2},
    )
    active = [0]
    peak = [0]
    lock = threading.Lock()
    errors = []
    has_otel = cache_profiler_mod.HAS_OTEL_API and cache_profiler_mod.HAS_OTEL_SDK
    profiler = (
        cache_profiler_mod.CacheProfiler(enabled=True, record_spans=True)
        if has_otel else None
    )

    if profiler is not None:
        with cache_profiler_mod.use_profiler(profiler):
            # Uncontended acquire must not emit a wait span
            with cap_limiter.request_slot('http', 'api.github.com', fetch_type='github', target='fast'):
                pass
        assert 'http:rate_limit_wait' not in profiler.to_dict(include_trace_events=False)['rosdistroProfile']['by_operation']

    def worker(captured_ctx=None):
        try:
            if profiler is not None and captured_ctx is not None:
                with profiler.attach_thread_context(captured_ctx):
                    with cap_limiter.request_slot('http', 'api.github.com', fetch_type='github', target='cap'):
                        with lock:
                            active[0] += 1
                            peak[0] = max(peak[0], active[0])
                        time.sleep(0.05)
                        with lock:
                            active[0] -= 1
            else:
                with cap_limiter.request_slot('http', 'api.github.com', fetch_type='github', target='cap'):
                    with lock:
                        active[0] += 1
                        peak[0] = max(peak[0], active[0])
                    time.sleep(0.05)
                    with lock:
                        active[0] -= 1
        except Exception as e:
            errors.append(e)

    if profiler is not None:
        with cache_profiler_mod.use_profiler(profiler):
            with profiler.span('cap_test', kind='root'):
                captured = profiler.capture_thread_context()
                threads = [threading.Thread(target=worker, args=(captured,)) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
        ops = profiler.to_dict(include_trace_events=False)['rosdistroProfile']['by_operation']
        assert 'http:rate_limit_wait' in ops
        assert ops['http:rate_limit_wait']['count'] >= 4
        assert ops['http:rate_limit_wait']['total_s'] > 0.05
        profiler.shutdown()
    else:
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert errors == []
    assert peak[0] == 2


def test_rate_limiter_coordinated_backoff_aimd_and_proactive_headers():
    now = [1000.0]
    wall = [1700000000.0]
    limiter = RateLimiter(
        http_host_intervals={'api.github.com': 0.25},
        monotonic_fn=lambda: now[0],
        wall_time_fn=lambda: wall[0],
        jitter_fn=lambda d: d,
    )

    # Recording a rate limit increases current_interval and blocks host
    delay, should_warn, _ = limiter.record_rate_limit(
        'http', 'api.github.com', retry_after=2.0, remaining_budget=10.0,
    )
    assert delay == 2.0
    assert not should_warn
    bucket = limiter._get_bucket('http', 'api.github.com')
    assert bucket.current_interval >= 0.5

    # Another thread with budget=1.0 fails fast with HostRateLimitError
    with pytest.raises(HostRateLimitError) as exc_info:
        with limiter.request_slot('http', 'api.github.com', remaining_budget=1.0):
            pass
    assert exc_info.value.host == 'api.github.com'
    assert exc_info.value.retry_after >= 1.9

    # Advancing clock and recording successes decays current_interval back toward base
    now[0] += 5.0
    for _ in range(10):
        limiter.record_success('http', 'api.github.com')
    assert bucket.current_interval == 0.25

    # Proactive block when 200 OK reports X-RateLimit-Remaining: 0
    limiter.record_response_headers(
        'http', 'api.github.com',
        {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(int(wall[0]) + 600)},
    )
    with pytest.raises(HostRateLimitError) as exc_info2:
        with limiter.request_slot('http', 'api.github.com', remaining_budget=30.0):
            pass
    assert exc_info2.value.status_code == 403
    assert exc_info2.value.retry_after >= 599.0




def test_http_timeout_brief_retry_and_host_circuit_breaker():
    url = 'https://gitlab.com/api/v4/projects/org%2Frepo/repository/tree'
    sleeps = []

    def _call(fn, target=url, retry_max=30.0, **kwargs):
        resp, slot_cm = open_url_with_backoff(
            Request(target), urlopen_fn=fn, fetch_type='gitlab', timeout=30.0,
            retry_max=retry_max, is_retryable_fn=lambda _e, _ra: False,
            sleep_fn=sleeps.append, **kwargs,
        )
        if slot_cm is not None:
            slot_cm.__exit__(None, None, None)
        return resp

    # 1. Transient TimeoutError and URLError(TimeoutError) each retry once after a brief delay and recover
    for err in (TimeoutError('The read operation timed out'), URLError(TimeoutError('connect timed out'))):
        attempts = [0]
        sleeps.clear()

        def flaky(req, timeout=None, _err=err, _a=attempts):
            _a[0] += 1
            if _a[0] == 1:
                raise _err
            return _mock_http_response('[{"path": "pkg/package.xml"}]')

        with patch.object(gitlab_mp, 'ROSDISTRO_RETRY_MAX', 30), \
                patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=flaky), \
                patch('rosdistro.manifest_provider.gitlab.time.sleep', side_effect=sleeps.append):
            with gitlab_mp._gitlab_urlopen(url) as res:
                assert json.loads(res.read().decode('utf-8')) == [{'path': 'pkg/package.xml'}]
        assert attempts[0] == 2 and sleeps == [1.0]

    # 2. Persistent TimeoutError retries at most once (2 attempts total), and retry_max=0 disables retry
    for retry_max, expected_calls, expected_sleeps in ((30, 2, [1.0]), (0, 1, [])):
        calls = [0]
        sleeps.clear()

        def always_timeout(req, timeout=None, _c=calls):
            _c[0] += 1
            raise TimeoutError('The read operation timed out')

        with pytest.raises(TimeoutError):
            _call(always_timeout, retry_max=retry_max)
        assert calls[0] == expected_calls and sleeps == expected_sleeps

    # 3. Tight deadline prevents sleeping past deadline and caps retry socket timeout
    seen_timeouts = []
    sleeps.clear()

    def timeout_once_deadline(req, timeout=None):
        seen_timeouts.append(timeout)
        if len(seen_timeouts) == 1:
            raise TimeoutError('read timed out')
        return _mock_http_response('ok')

    assert _call(timeout_once_deadline, deadline=time.monotonic() + 5.0).read() == b'ok'
    assert sleeps == [1.0] and seen_timeouts[0] == 30.0 and 0 < seen_timeouts[1] <= 5.0

    sleeps.clear()
    with pytest.raises(TimeoutError):
        _call(
            lambda req, timeout=None: (_ for _ in ()).throw(TimeoutError('late')),
            deadline=time.monotonic() + 0.2,
        )
    assert sleeps == []

    # 4. Host-level circuit breaker stops retrying once consecutive timeouts exceed limit,
    # without affecting other hosts, and resets automatically on a successful response.
    limiter = RateLimiter(http_host_intervals={'gitlab.com': 0.0, 'api.github.com': 0.0})
    sleeps.clear()
    with use_rate_limiter(limiter):
        per_req_calls = []
        for _ in range(4):
            calls = [0]

            def dead_host(req, timeout=None, _c=calls):
                _c[0] += 1
                raise TimeoutError('host down')

            with pytest.raises(TimeoutError):
                _call(dead_host)
            per_req_calls.append(calls[0])
        assert per_req_calls == [2, 2, 1, 1]

        # Another host is unaffected and still gets its brief retry
        gh_calls = [0]

        def flaky_once(req, timeout=None, _c=gh_calls):
            _c[0] += 1
            if _c[0] == 1:
                raise TimeoutError('brief blip')
            return _mock_http_response('{}')

        _call(flaky_once, target='https://api.github.com/repos/ros/genmsg')
        assert gh_calls[0] == 2

        # A successful response on gitlab.com resets consecutive_timeouts and re-enables brief retry
        _call(lambda req, timeout=None: _mock_http_response('[]'))
        rec_calls = [0]
        _call(lambda req, timeout=None: flaky_once(req, timeout, _c=rec_calls))
        assert rec_calls[0] == 2


@pytest.mark.parametrize('budget', [30.0, None])
def test_request_slot_waking_from_semaphore_respects_active_backoff(budget):
    now = [100.0]
    w2_sleeps = []
    w2_entered = threading.Event()
    w1_in_slot = threading.Event()
    w1_release = threading.Event()
    errors = []

    limiter = RateLimiter(
        http_host_intervals={'api.github.com': 0.0},
        http_host_concurrency={'api.github.com': 1},
        monotonic_fn=lambda: now[0],
        jitter_fn=lambda d: d,
    )

    def w1():
        with limiter.request_slot('http', 'api.github.com', remaining_budget=30.0):
            w1_in_slot.set()
            w1_release.wait(timeout=5.0)
            limiter.record_rate_limit('http', 'api.github.com', retry_after=5.0, remaining_budget=30.0)

    def w2():
        try:
            w1_in_slot.wait(timeout=5.0)
            def fake_sleep(dt):
                w2_sleeps.append(dt)
                now[0] += dt
            with limiter.request_slot('http', 'api.github.com', remaining_budget=budget, sleep_fn=fake_sleep) as waited:
                w2_entered.set()
                assert waited >= 5.0
                assert now[0] >= 105.0
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=w1)
    t2 = threading.Thread(target=w2)
    t1.start()
    t2.start()
    time.sleep(0.05)
    w1_release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []
    assert w2_entered.is_set()
    assert w2_sleeps == [5.0]


def test_single_exponential_backoff_and_no_block_reason_clobber():
    now = [1000.0]
    limiter = RateLimiter(
        http_host_intervals={'api.github.com': 0.0},
        default_git_interval=0.0,
        monotonic_fn=lambda: now[0],
        jitter_fn=lambda d: d,
    )

    # 1. HTTP headerless 429 retries use single exponential backoff: [1.0, 1.5, 2.25, 3.375]
    http_sleeps = []
    http_attempts = [0]

    def fail_4_times(req, timeout=None):
        http_attempts[0] += 1
        if http_attempts[0] <= 4:
            raise HTTPError(req.get_full_url(), 429, 'Too Many Requests', {}, None)
        return _mock_http_response('ok')

    def advance_sleep(sleeps):
        def _sleep(dt):
            sleeps.append(dt)
            now[0] += dt
        return _sleep

    with use_rate_limiter(limiter):
        resp, slot_cm = open_url_with_backoff(
            Request('https://api.github.com/repos/ros/genmsg'),
            urlopen_fn=fail_4_times, fetch_type='github', timeout=10.0,
            retry_max=30.0, is_retryable_fn=lambda e, _ra: e.code == 429,
            sleep_fn=advance_sleep(http_sleeps),
        )
        if slot_cm is not None:
            slot_cm.__exit__(None, None, None)
        assert resp.read() == b'ok'
    assert http_sleeps == pytest.approx([1.0, 1.5, 2.25, 3.375])

    # 2. Git headerless 429 retries use single exponential backoff: [1.0, 2.0, 4.0, 8.0]
    git_sleeps = []
    git_attempts = [0]

    def git_fail_4():
        git_attempts[0] += 1
        if git_attempts[0] <= 4:
            return {'returncode': 128, 'output': '', 'error': 'The requested URL returned error: 429'}
        return {'returncode': 0, 'output': 'ok', 'error': ''}

    with use_rate_limiter(limiter):
        res = run_git_with_backoff(
            git_fail_4, 'https://github.com/ros/genmsg.git',
            retry_max=30.0, sleep_fn=advance_sleep(git_sleeps),
        )
    assert res['returncode'] == 0
    assert git_sleeps == pytest.approx([1.0, 2.0, 4.0, 8.0])

    # 3. Shorter retry does not clobber longer active block's reason/status_code
    limiter.record_rate_limit(
        'http', 'api.github.com', retry_after=600.0, remaining_budget=30.0,
        status_code=403, reason='Set GITHUB_TOKEN to raise rate limit',
    )
    limiter.record_rate_limit(
        'http', 'api.github.com', retry_after=5.0, remaining_budget=30.0,
        status_code=429, reason=None,
    )
    limiter.record_rate_limit(
        'http', 'api.github.com', remaining_budget=30.0,
        status_code=429, reason=None,
    )
    bucket = limiter._get_bucket('http', 'api.github.com')
    assert bucket.block_status_code == 403
    assert bucket.block_reason == 'Set GITHUB_TOKEN to raise rate limit'
