from contextlib import contextmanager
import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest
import yaml

from rosdistro.distribution import Distribution
from rosdistro.distribution_cache import CacheConfig, DistributionCache
from rosdistro.distribution_cache_generator import generate_distribution_caches
from rosdistro.freeze_source import _worker
from rosdistro.loader import load_url
from rosdistro.manifest_provider import (
    DEFAULT_HTTP_TIMEOUT,
    PermanentManifestError,
    get_http_timeout,
    is_unauthenticated_http_url,
)
from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
from rosdistro.manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider
from rosdistro.manifest_provider.git import git_source_manifest_provider
import rosdistro.manifest_provider.github as github_mp
import rosdistro.manifest_provider.gitlab as gitlab_mp
from rosdistro.manifest_provider.tar import tar_manifest_provider, tar_source_manifest_provider
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.repository_specification import RepositorySpecification
from rosdistro.source_repository_cache import SourceRepositoryCache
from rosdistro.source_repository_specification import SourceRepositorySpecification
from rosdistro.vcs import (
    DEFAULT_GIT_LS_REMOTE_TIMEOUT,
    DEFAULT_GIT_TIMEOUT,
    Git,
    _run_command,
    get_git_timeout,
)

from .helpers import (
    capture_logs,
    mock_http_response,
    pkg_xml,
    sample_dist_file_data,
    src_repo,
    validate_cache_data,
    write_index_and_distros,
)


@contextmanager
def _stalled_http_server(stall_event):
    """Local HTTP server that accepts connections and blocks until *stall_event* is set."""
    class _StallHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            stall_event.wait(timeout=10.0)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'ok')
            except OSError:
                pass

        def log_message(self, format, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), _StallHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch.dict(os.environ, {'no_proxy': '127.0.0.1,localhost', 'NO_PROXY': '127.0.0.1,localhost'}, clear=False):
            yield server.server_port
    finally:
        stall_event.set()
        server.shutdown()
        server.server_close()


def _req_url(req):
    return req.get_full_url() if hasattr(req, 'get_full_url') else str(req)


def _http_err(code, reason, headers=None, body=None):
    def _build(url):
        fp = io.BytesIO(body.encode('utf-8') if isinstance(body, str) else body) if body is not None else None
        return HTTPError(url, code, reason, headers or {}, fp)
    return _build


def _run_source_fallback(mp, urlopen_target, repo, responder, expect_fallback, retry_max=None):
    cache = DistributionCache('humble', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {}})
    expected = SourceRepositoryCache.from_ref('deadbeef')
    git_fallback = MagicMock(return_value=expected) if expect_fallback else MagicMock(side_effect=AssertionError('git fallback must not run'))
    provider = CachedSourceManifestProvider(cache, [mp, git_fallback])

    def fake_urlopen(req, timeout=None):
        out = responder(_req_url(req))
        if isinstance(out, Exception):
            raise out
        return out

    mod = github_mp if 'github' in urlopen_target else gitlab_mp
    patches = [patch(urlopen_target, side_effect=fake_urlopen)]
    if retry_max is not None:
        patches.append(patch.object(mod, 'ROSDISTRO_RETRY_MAX', retry_max))
    elif not expect_fallback and mod is github_mp:
        patches.append(patch('rosdistro.manifest_provider.github.time.sleep'))

    with capture_logs(level=logging.ERROR) as records:
        if len(patches) == 2:
            with patches[0], patches[1] as second:
                result = provider(repo)
                if not expect_fallback and mod is github_mp and retry_max is None:
                    second.assert_not_called()
        else:
            with patches[0]:
                result = provider(repo)

    if expect_fallback:
        assert result is expected
        assert git_fallback.call_count == 1
    else:
        assert result is None
        git_fallback.assert_not_called()
    return records


# ---------------------------------------------------------------------------
# 1. Timeout configuration, process tree kill, and stalled HTTP / Git servers
# ---------------------------------------------------------------------------

def test_timeout_env_defaults_and_overrides():
    with patch.dict(os.environ, {}, clear=False):
        for k in ('ROSDISTRO_HTTP_TIMEOUT', 'ROSDISTRO_GIT_TIMEOUT', 'ROSDISTRO_GIT_LS_REMOTE_TIMEOUT'):
            os.environ.pop(k, None)
        assert get_http_timeout() == DEFAULT_HTTP_TIMEOUT
        assert get_git_timeout('clone') == DEFAULT_GIT_TIMEOUT
        assert get_git_timeout('ls-remote') == DEFAULT_GIT_LS_REMOTE_TIMEOUT

    with patch.dict(os.environ, {'ROSDISTRO_HTTP_TIMEOUT': '12.5'}, clear=False):
        assert get_http_timeout() == 12.5
    with patch.dict(os.environ, {'ROSDISTRO_HTTP_TIMEOUT': '0'}, clear=False):
        assert get_http_timeout() is None

    with patch.dict(os.environ, {'ROSDISTRO_GIT_TIMEOUT': '45'}, clear=False):
        os.environ.pop('ROSDISTRO_GIT_LS_REMOTE_TIMEOUT', None)
        assert get_git_timeout('clone') == 45.0
        assert get_git_timeout('ls-remote') == 45.0
    with patch.dict(os.environ, {'ROSDISTRO_GIT_TIMEOUT': '45', 'ROSDISTRO_GIT_LS_REMOTE_TIMEOUT': '15'}, clear=False):
        assert get_git_timeout('clone') == 45.0
        assert get_git_timeout('ls-remote') == 15.0
    with patch.dict(os.environ, {'ROSDISTRO_GIT_TIMEOUT': '0'}, clear=False):
        os.environ.pop('ROSDISTRO_GIT_LS_REMOTE_TIMEOUT', None)
        assert get_git_timeout('clone') is None


def test_run_command_timeout_kills_process_tree():
    script = (
        'import subprocess, sys, time; '
        'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]); '
        'time.sleep(60)'
    )
    t0 = time.monotonic()
    result = _run_command((sys.executable, '-c', script), timeout=0.5)
    assert result['returncode'] == 124
    assert result.get('timed_out') is True
    assert 'timed out after 0.5 seconds' in result['error']
    assert time.monotonic() - t0 < 5.0


def test_stalled_server_timeouts_for_git_http_and_cached_provider():
    stall_event = threading.Event()
    with _stalled_http_server(stall_event) as port:
        url = 'http://127.0.0.1:%d/owner/stalled-repo.git' % port
        with patch.dict(os.environ, {
            'ROSDISTRO_GIT_TIMEOUT': '1',
            'ROSDISTRO_GIT_LS_REMOTE_TIMEOUT': '1',
            'ROSDISTRO_HTTP_TIMEOUT': '0.5',
        }, clear=False):
            # 1. Git ls-remote timeout
            t0 = time.monotonic()
            result = Git().command('ls-remote', url)
            assert result['returncode'] == 124 and result.get('timed_out') is True
            assert 'timed out' in result['error'] and time.monotonic() - t0 < 5.0

            # 2. RepositorySpecification.remote_refs surfaces timeout clearly
            with pytest.raises(RuntimeError, match='timed out'):
                _ = RepositorySpecification('stalled', {'url': url}).remote_refs

            # 3. git_source_manifest_provider times out cleanly
            repo = src_repo(url=url, name='stalled')
            t1 = time.monotonic()
            with pytest.raises(RuntimeError, match='timed out'):
                git_source_manifest_provider(repo)
            assert time.monotonic() - t1 < 5.0

            # 4. CachedSourceManifestProvider logs timeout error
            cache = DistributionCache('rolling', distribution_file_data=sample_dist_file_data('stalled', url=url))
            provider = CachedSourceManifestProvider(cache, Distribution.default_source_manifest_providers)
            with capture_logs(level=logging.ERROR) as records:
                assert provider(repo) is None
            error_msgs = [r.getMessage() for r in records if r.levelno == logging.ERROR]
            assert len(error_msgs) == 1 and 'timed out' in error_msgs[0] and 'git_source_manifest_provider()' in error_msgs[0]

            # 5. GitHub HTTP client times out on stalled server
            t2 = time.monotonic()
            with pytest.raises((URLError, TimeoutError, socket.timeout)):
                github_mp._get_url_contents('http://127.0.0.1:%d/stalled' % port)
            assert time.monotonic() - t2 < 4.0


# ---------------------------------------------------------------------------
# 2. Provider HTTP timeouts, rate limits, pagination, loader, and freeze_source
# ---------------------------------------------------------------------------

def test_github_rate_limit_and_retry_budgets():
    api_url = 'https://api.github.com/repos/ros/genmsg/git/trees/main?recursive=1'
    raw_url = 'https://raw.githubusercontent.com/ros/genmsg/master/package.xml'

    def _run_gh(side_effect, retry_max=30, url=api_url, reset_warn=False):
        sleeps = []
        with patch.object(github_mp, 'ROSDISTRO_RETRY_MAX', retry_max), \
             patch.object(github_mp, '_rate_limit_warned', False if reset_warn else github_mp._rate_limit_warned), \
             patch('rosdistro.manifest_provider.github.urlopen', side_effect=side_effect) as mock_open, \
             patch('rosdistro.manifest_provider.github.time.sleep', side_effect=sleeps.append), \
             capture_logs(level=logging.WARNING) as records:
            try:
                return github_mp._get_url_contents(url), None, mock_open.call_count, sleeps, records
            except HTTPError as exc:
                return None, exc, mock_open.call_count, sleeps, records

    # Primary rate limit exceeding budget fails fast and logs GITHUB_TOKEN warning
    err_far = _http_err(
        403, 'rate limit exceeded',
        {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(int(time.time()) + 1800)},
        '{"message": "API rate limit exceeded"}',
    )(api_url)
    _, exc, calls, sleeps, recs = _run_gh(err_far, reset_warn=True)
    assert exc.code == 403 and calls == 1 and sleeps == []
    assert any('GITHUB_TOKEN' in r.getMessage() for r in recs)

    # Primary rate limit within budget sleeps and retries
    err_near = _http_err(
        403, 'rate limit exceeded',
        {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(int(time.time()) + 3)},
        '{"message": "API rate limit exceeded"}',
    )(api_url)
    seq = [err_near, mock_http_response('{"ok": true}')]

    def _seq_open(req, timeout=None):
        assert timeout is not None and timeout > 0
        nxt = seq.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    body, exc, _, sleeps, _ = _run_gh(_seq_open)
    assert exc is None and body == '{"ok": true}' and len(sleeps) == 1 and 0 < sleeps[0] <= 30

    # Retry-After > budget fails fast; Retry-After <= budget sleeps exact seconds and recovers
    _, exc, calls, sleeps, _ = _run_gh(_http_err(429, 'Too Many Requests', {'Retry-After': '120'})(api_url))
    assert exc.code == 429 and calls == 1 and sleeps == []

    seq[:] = [_http_err(429, 'Too Many Requests', {'Retry-After': '4'})(api_url), mock_http_response('recovered')]
    body, exc, _, sleeps, _ = _run_gh(_seq_open)
    assert exc is None and body == 'recovered' and sleeps == [4.0]

    # Permanent 403 fails fast
    _, exc, calls, sleeps, _ = _run_gh(
        _http_err(403, 'Forbidden', {'X-RateLimit-Remaining': '4999'}, '{"message": "Repository access blocked"}')(api_url)
    )
    assert exc.code == 403 and calls == 1 and sleeps == []

    # Headerless 403 fails fast (C024); rate-limit-signaled 403 sleep bounded by ROSDISTRO_RETRY_MAX
    def always_403(req, timeout=None):
        raise HTTPError(raw_url, 403, 'Forbidden', {}, None)

    _, exc, calls, sleeps, _ = _run_gh(always_403, retry_max=10, url=raw_url)
    assert exc.code == 403 and calls == 1 and sleeps == []

    def always_rl_403(req, timeout=None):
        raise _http_err(403, 'Forbidden', {}, 'secondary rate limit')(raw_url)

    _, exc, _, sleeps, _ = _run_gh(always_rl_403, retry_max=10, url=raw_url)
    assert exc.code == 403 and sum(sleeps) == 10.0

    _, exc, calls, sleeps, _ = _run_gh(always_rl_403, retry_max=0, url=raw_url)
    assert exc.code == 403 and calls == 1 and sleeps == []


def test_gitlab_bitbucket_tar_loader_and_freeze_source_timeouts():
    # 1. GitLab circular Link header stops & records DEFAULT_HTTP_TIMEOUT
    seen_timeouts = []

    def circular_urlopen(req, timeout=None):
        seen_timeouts.append(timeout)
        return mock_http_response([{'path': 'pkg/package.xml'}], headers={'Link': '<%s>; rel="next"' % _req_url(req)})

    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=circular_urlopen):
        items = list(gitlab_mp._gitlab_paged_api_query('gitlab.com', 'org/repo', 'repository/tree', {}))
    assert len(items) == 1 and all(t == DEFAULT_HTTP_TIMEOUT for t in seen_timeouts)

    # GitLab pagination total deadline aborts slow multi-page fetches
    page = {'n': 0}

    def slow_paged(req, timeout=None):
        page['n'] += 1
        time.sleep(0.06)
        nxt = 'https://gitlab.com/api/v4/projects/org%2Frepo/repository/tree?page=' + str(page['n'] + 1)
        return mock_http_response([{'path': 'p%d/package.xml' % page['n']}], headers={'Link': '<%s>; rel="next"' % nxt})

    with patch.object(gitlab_mp, 'DEFAULT_GITLAB_PAGINATION_TIMEOUT', 0.1), \
         patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=slow_paged):
        with pytest.raises(RuntimeError, match='timed out'):
            list(gitlab_mp._gitlab_paged_api_query('gitlab.com', 'org/repo', 'repository/tree', {}))

    # 2. Bitbucket, tar release, and tar source pass ROSDISTRO_HTTP_TIMEOUT
    recorded = []

    def timeout_urlopen(req, timeout=None):
        recorded.append(timeout)
        raise socket.timeout('timed out')

    bb_repo = ReleaseRepositorySpecification('rospeex', {
        'packages': ['rospeex_msgs'],
        'tags': {'release': 'release/indigo/{package}/{version}'},
        'url': 'https://bitbucket.org/rospeex/rospeex-release.git',
        'version': '2.14.7-0',
    })
    with patch.object(bb_repo, 'has_remote_tag', return_value=True), \
         patch.dict(os.environ, {'ROSDISTRO_HTTP_TIMEOUT': '7'}, clear=False), \
         patch('rosdistro.manifest_provider.bitbucket.urlopen', side_effect=timeout_urlopen):
        with pytest.raises(RuntimeError, match='timed out'):
            bitbucket_manifest_provider('indigo', bb_repo, 'rospeex_msgs')
    assert recorded == [7.0]

    recorded.clear()
    tar_rel = ReleaseRepositorySpecification('genmsg', {
        'url': 'https://example.com/genmsg.tar.gz', 'tags': {'release': 'genmsg-0.5.16'},
        'version': '0.5.16-1', 'type': 'tar',
    })
    with patch.dict(os.environ, {'ROSDISTRO_HTTP_TIMEOUT': '9'}, clear=False), \
         patch('rosdistro.manifest_provider.tar.urlopen', side_effect=timeout_urlopen):
        with pytest.raises((socket.timeout, TimeoutError)):
            tar_manifest_provider('melodic', tar_rel, 'genmsg')
    assert recorded == [9.0]

    recorded.clear()
    tar_src = SourceRepositorySpecification('genmsg', {'url': 'https://example.com/genmsg.tar.gz', 'type': 'tar'})
    with patch.dict(os.environ, {'ROSDISTRO_HTTP_TIMEOUT': '11'}, clear=False), \
         patch('rosdistro.manifest_provider.tar.urlopen', side_effect=timeout_urlopen):
        with pytest.raises(RuntimeError, match='timed out'):
            tar_source_manifest_provider(tar_src)
    assert recorded == [11.0]

    # 3. load_url retries on read timeout
    attempts = {'n': 0}

    def flaky_urlopen(url, timeout=None):
        attempts['n'] += 1
        resp = mock_http_response(b'hello')
        if attempts['n'] == 1:
            resp.read.side_effect = socket.timeout('read timed out')
        return resp

    with patch('rosdistro.loader.urlopen', side_effect=flaky_urlopen), patch('rosdistro.loader.time.sleep'):
        assert load_url('https://example.com/index.yaml', retry=1, retry_period=0, timeout=5) == 'hello'
    assert attempts['n'] == 2

    # 4. freeze_source._worker handles TimeoutExpired without deadlocking queue.join()
    wq = queue.Queue()
    slow_repo = src_repo(url='https://example.com/slow.git', name='slow_repo')
    wq.put((slow_repo, 'main', False))
    with patch('rosdistro.freeze_source._get_repo_info', side_effect=subprocess.TimeoutExpired(['git', 'ls-remote'], 60)):
        _worker(wq)
    assert wq.unfinished_tasks == 0 and slow_repo.version == 'main'

    # 5. freeze_source._get_repo_info uses '--', rejects leading-dash URLs, and redacts credentials
    from rosdistro.freeze_source import _get_repo_info
    seen_cmds = []

    def fake_check_output(cmd, **kwargs):
        seen_cmds.append(cmd)
        return b'a' * 40 + b'\trefs/heads/main\n'

    with patch('rosdistro.freeze_source.subprocess.check_output', side_effect=fake_check_output):
        assert _get_repo_info('https://example.com/repo.git') == ['a' * 40 + '\trefs/heads/main']
    assert seen_cmds == [['git', 'ls-remote', '--', 'https://example.com/repo.git']]

    with pytest.raises(ValueError, match='Invalid git repository URL'):
        _get_repo_info('--upload-pack=touch /tmp/pwn')

    wq_bad = queue.Queue()
    bad_repo = src_repo(url='--upload-pack=evil', name='bad_repo')
    wq_bad.put((bad_repo, 'main', False))
    _worker(wq_bad)
    assert wq_bad.unfinished_tasks == 0

    err_buf = io.StringIO()
    secret_url = 'https://user:TOPSECRET@example.com/repo.git?private_token=glpat-HIDE'
    wq_sec = queue.Queue()
    wq_sec.put((src_repo(url=secret_url, name='sec_repo'), 'main', False))
    err_exc = subprocess.CalledProcessError(128, ['git', 'ls-remote', '--', secret_url], stderr=secret_url.encode())
    with patch('rosdistro.freeze_source.subprocess.check_output', side_effect=err_exc), \
            patch('rosdistro.freeze_source.time.sleep'), \
            patch('rosdistro.freeze_source.sys.stderr', err_buf):
        _worker(wq_sec)
    stderr_out = err_buf.getvalue()
    assert wq_sec.unfinished_tasks == 0
    assert 'TOPSECRET' not in stderr_out and 'glpat-HIDE' not in stderr_out


def test_is_unauthenticated_http_url():
    assert is_unauthenticated_http_url('https://github.com/ros/genmsg.git') is True
    assert is_unauthenticated_http_url('http://gitlab.com/org/repo.git') is True
    for url in (
        'git@github.com:org/private.git',
        'ssh://git@github.com/org/private.git',
        'https://token@github.com/org/private.git',
        'https://user:pass@github.com/org/private.git',
        'git://github.com/ros/genmsg.git',
    ):
        assert is_unauthenticated_http_url(url) is False


# ---------------------------------------------------------------------------
# 3. Permanent vs transient errors & git fallback behavior
# ---------------------------------------------------------------------------

def test_github_and_gitlab_source_permanent_vs_transient_fallback():
    gh_https = src_repo(url='https://github.com/Ekumen-OS/andino.git', version='humble', name='andino')
    gh_ssh = src_repo(url='git@github.com:org/priv.git', version='main', name='priv')
    gh_tok = src_repo(url='https://abcdef0123456789abcdef0123456789abcdef01@github.com/org/priv2.git', version='main', name='priv2')

    # GitHub permanent errors skip git fallback & log once
    for err_fn in (
        _http_err(404, 'Not Found'),
        _http_err(410, 'Gone'),
        _http_err(451, 'Unavailable For Legal Reasons'),
        _http_err(403, 'Forbidden', {'X-RateLimit-Remaining': '4999'}, '{"message": "Repository access blocked"}'),
    ):
        recs = _run_source_fallback(
            github_mp.github_source_manifest_provider, 'rosdistro.manifest_provider.github.urlopen',
            gh_https, err_fn, expect_fallback=False,
        )
        errs = [r.getMessage() for r in recs if r.levelno == logging.ERROR]
        assert len(errs) == 1 and 'github_source_manifest_provider()' in errs[0]

    # GitHub transient / rate-limit / SSH / credentialed-URL / truncated-tree errors fall back to git
    reset_ts = str(int(time.time()) + 1800)
    for repo, responder in (
        (gh_https, _http_err(403, 'rate limit exceeded', {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': reset_ts}, '{"message": "API rate limit exceeded"}')),
        (gh_https, _http_err(403, 'Forbidden', {'X-RateLimit-Remaining': '4999'}, '{"message": "You have exceeded a secondary rate limit"}')),
        (gh_https, _http_err(403, 'Forbidden')),
        (gh_https, _http_err(429, 'Too Many Requests', {'Retry-After': '120'})),
        (gh_https, _http_err(401, 'Unauthorized')),
        (gh_https, _http_err(503, 'Service Unavailable')),
        (gh_ssh, _http_err(404, 'Not Found')),
        (gh_tok, _http_err(404, 'Not Found')),
        (gh_https, lambda u: mock_http_response('a' * 40) if '/commits/' in u else mock_http_response({'sha': 'abc', 'truncated': True, 'tree': []})),
    ):
        _run_source_fallback(
            github_mp.github_source_manifest_provider, 'rosdistro.manifest_provider.github.urlopen',
            repo, responder, expect_fallback=True, retry_max=0,
        )

    # GitHub quotes special characters in version/ref URL
    special = src_repo(url='https://github.com/org/special.git', version='release/v1+beta#2', name='special')
    seen_urls = []

    def capture_404(req, timeout=None):
        u = _req_url(req)
        seen_urls.append(u)
        raise HTTPError(u, 404, 'Not Found', {}, None)

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=capture_404):
        with pytest.raises(PermanentManifestError):
            github_mp.github_source_manifest_provider(special)
    assert seen_urls == ['https://api.github.com/repos/org/special/commits/release/v1%2Bbeta%232']

    # GitLab permanent errors skip git fallback; transient/rate-limit/SSH fall back to git
    gl_https = src_repo(url='https://gitlab.com/org/gl_repo.git', version='humble', name='gl_repo')
    gl_ssh = src_repo(url='git@gitlab.com:org/gl_ssh.git', version='humble', name='gl_ssh')
    for responder in (
        _http_err(404, 'Not Found'),
        _http_err(403, 'Forbidden', {'RateLimit-Remaining': '99'}, '{"message": "403 Forbidden"}'),
        lambda u: mock_http_response('[]'),
    ):
        _run_source_fallback(
            gitlab_mp.gitlab_source_manifest_provider, 'rosdistro.manifest_provider.gitlab.urlopen',
            gl_https, responder, expect_fallback=False,
        )
    for repo, err_fn in (
        (gl_https, _http_err(429, 'Too Many Requests', {'Retry-After': '60'})),
        (gl_https, _http_err(403, 'Forbidden', {'RateLimit-Remaining': '0'}, 'rate limit')),
        (gl_https, _http_err(502, 'Bad Gateway')),
        (gl_ssh, _http_err(404, 'Not Found')),
    ):
        _run_source_fallback(
            gitlab_mp.gitlab_source_manifest_provider, 'rosdistro.manifest_provider.gitlab.urlopen',
            repo, err_fn, expect_fallback=True, retry_max=0,
        )


def test_release_manifest_providers_skip_git_fallback_on_permanent_errors():
    empty_dist = {'type': 'distribution', 'version': 2, 'repositories': {}}
    gh_repo = ReleaseRepositorySpecification('genmsg', {
        'url': 'https://github.com/ros-gbp/genmsg-release.git',
        'tags': {'release': 'release/melodic/{package}/{version}'}, 'version': '0.5.11-0',
    })
    gl_repo = ReleaseRepositorySpecification('tracetools', {
        'url': 'https://gitlab.com/ros-tracing/tracetools-release.git',
        'tags': {'release': 'release/foxy/{package}/{version}'}, 'version': '1.0.0-1',
    })
    bb_repo = ReleaseRepositorySpecification('rospeex', {
        'url': 'https://bitbucket.org/rospeex/rospeex-release.git',
        'tags': {'release': 'release/indigo/{package}/{version}'}, 'version': '2.14.7-0',
    })

    # 1. Missing remote tag on GitHub / Bitbucket skips git fallback
    for mp, repo, pkg in ((github_mp.github_manifest_provider, gh_repo, 'genmsg'), (bitbucket_manifest_provider, bb_repo, 'rospeex')):
        git_fb = MagicMock(side_effect=AssertionError('git fallback must not run'))
        prov = CachedManifestProvider(DistributionCache('melodic', distribution_file_data=empty_dist), [mp, git_fb])
        with patch.object(repo, 'has_remote_tag', return_value=False), capture_logs(level=logging.ERROR):
            assert prov('melodic', repo, pkg) is None
        git_fb.assert_not_called()

    # 2. HTTP 404 on package.xml skips git fallback across GitHub / GitLab / Bitbucket
    def err_404(req, timeout=None):
        raise HTTPError(_req_url(req), 404, 'Not Found', {}, None)

    for mp, target, repo, pkg, patch_tag in (
        (github_mp.github_manifest_provider, 'rosdistro.manifest_provider.github.urlopen', gh_repo, 'genmsg', True),
        (gitlab_mp.gitlab_manifest_provider, 'rosdistro.manifest_provider.gitlab.urlopen', gl_repo, 'tracetools', False),
        (bitbucket_manifest_provider, 'rosdistro.manifest_provider.bitbucket.urlopen', bb_repo, 'rospeex', True),
    ):
        git_fb = MagicMock(side_effect=AssertionError('git fallback must not run'))
        prov = CachedManifestProvider(DistributionCache('melodic', distribution_file_data=empty_dist), [mp, git_fb])
        with patch(target, side_effect=err_404), capture_logs(level=logging.ERROR):
            if patch_tag:
                with patch.object(repo, 'has_remote_tag', return_value=True):
                    assert prov('melodic', repo, pkg) is None
            else:
                assert prov('melodic', repo, pkg) is None
        git_fb.assert_not_called()

    # 3. Transient 500 still falls back to git
    git_fb = MagicMock(return_value='<package><name>genmsg</name></package>')
    prov = CachedManifestProvider(DistributionCache('melodic', distribution_file_data=empty_dist), [github_mp.github_manifest_provider, git_fb])
    with patch.object(gh_repo, 'has_remote_tag', return_value=True), \
         patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda r, timeout=None: (_ for _ in ()).throw(HTTPError(str(r), 500, 'Server Error', {}, None))):
        assert '<name>genmsg</name>' in prov('melodic', gh_repo, 'genmsg')
    assert git_fb.call_count == 1


def test_temp_git_clone_does_not_retry_full_clone_after_shallow_timeout():
    repo = src_repo(url='https://dead.example.invalid/org/repo.git', name='stalled_host')

    for timed_out, rc, err, expected_calls in (
        (True, 124, 'Command timed out after 120 seconds', 1),
        (False, 128, 'fatal: Remote branch deadbeef not found in upstream origin', 2),
    ):
        calls = []

        def fake_cmd(self, *args, _t=timed_out, _rc=rc, _err=err, _calls=calls):
            if args == ('--version',):
                return {'returncode': 0, 'output': 'git version 2.40.0'}
            _calls.append(args)
            return {'returncode': _rc, 'timed_out': _t, 'output': '', 'error': _err}

        with patch('rosdistro.manifest_provider.git.Git.command', fake_cmd):
            with pytest.raises(RuntimeError):
                git_source_manifest_provider(repo)
        assert len(calls) == expected_calls
        assert '--depth' in calls[0]
        if expected_calls == 2:
            assert '--depth' not in calls[1]


# ---------------------------------------------------------------------------
# 4. Within-run & cross-run negative caching, deduplication, and 0-pkg hit
# ---------------------------------------------------------------------------

def test_within_run_ls_remote_and_provider_failure_deduplication():
    dist_data = sample_dist_file_data('broken_repo', url='https://github.com/example/broken_repo.git', version='humble')

    def _stale_cache(cfg):
        c = DistributionCache('humble', distribution_file_data=dist_data, config=cfg)
        entry = SourceRepositoryCache.from_ref('deadbeef')
        entry.add('broken_pkg', '', '<package><name>broken_pkg</name></package>', 'package.xml')
        entry.set_last_update_time(datetime.datetime.now() - datetime.timedelta(hours=2))
        c.source_repo_resources['broken_repo'] = entry
        return c

    # 1. Empty ls-remote (branch removed) marks permanent failure and skips source provider even with failure_retry_delta=0
    cache = _stale_cache({'source_package_resources': {'package.xml': True}, 'failure_retry_delta': 0})
    with patch('rosdistro.distribution_cache.Git') as mock_git, capture_logs(level=logging.WARNING):
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '', 'error': ''}
        cache.update_distribution([dist_data])
    assert 'broken_repo' not in cache.source_repo_resources
    assert cache.failed_source_repos['broken_repo']['permanent'] is True
    never_mp = MagicMock(side_effect=AssertionError('Should not retry failed ls-remote repo'))
    repo = cache.distribution_file.repositories['broken_repo'].source_repository
    assert CachedSourceManifestProvider(cache, [never_mp])(repo) is None
    never_mp.assert_not_called()

    # 2. Non-timeout ls-remote auth failure on github.com WITH GITHUB_TOKEN still lets API try
    cache_tok = _stale_cache({'source_package_resources': {'package.xml': True}})
    with patch.dict(os.environ, {'GITHUB_TOKEN': 'ghp_test_token', 'ROSDISTRO_GITHUB_GRAPHQL': '0'}, clear=False), \
         patch('rosdistro.distribution_cache.Git') as mock_git, capture_logs(level=logging.WARNING):
        mock_git.return_value.command.return_value = {'returncode': 128, 'output': '', 'error': 'could not read Username'}
        cache_tok.update_distribution([dist_data])
    assert 'broken_repo' not in cache_tok.source_repo_resources and 'broken_repo' not in cache_tok.failed_source_repos
    expected = SourceRepositoryCache.from_ref('cafebabe')
    api_mp = MagicMock(return_value=expected)
    assert CachedSourceManifestProvider(cache_tok, [api_mp])(repo) is expected and api_mp.call_count == 1

    # 3. Within-run deduplication across repos sharing broken (url, version) and release tags
    shared_dist = {
        'type': 'distribution', 'version': 2,
        'repositories': {
            name: {'source': {'type': 'git', 'url': 'https://github.com/example/shared_broken.git', 'version': 'humble'}}
            for name in ('repo_a', 'repo_b')
        },
    }
    cache_dup = DistributionCache('humble', distribution_file_data=shared_dist, config={'source_package_resources': {'package.xml': True}})
    failing_src = MagicMock(side_effect=PermanentManifestError('404 Not Found'))
    dist = Distribution(cache_dup.distribution_file, source_manifest_providers=[CachedSourceManifestProvider(cache_dup, [failing_src])])
    with capture_logs(level=logging.ERROR) as records:
        assert dist.get_source_repo_resources('repo_a') is None
        assert dist.get_source_repo_resources('repo_a') is None
        assert dist.get_source_repo_resources('repo_b') is None
    assert failing_src.call_count == 1
    assert len([r for r in records if r.levelno == logging.ERROR]) == 1

    rel_repo = ReleaseRepositorySpecification('multi', {
        'packages': ['pkg_a', 'pkg_b'],
        'tags': {'release': 'release/humble/{package}/{version}'},
        'url': 'https://github.com/example/multi-release.git',
        'version': '1.0.0-1',
    })
    rel_calls = []

    def fake_rel_mp(_d, _r, pkg, filepath='package.xml'):
        rel_calls.append((pkg, filepath))
        if pkg == 'pkg_a':
            raise PermanentManifestError('tag missing')
        return '<package><name>pkg_b</name></package>'

    cached_rel = CachedManifestProvider(cache_dup, [fake_rel_mp])
    with capture_logs(level=logging.ERROR):
        assert cached_rel('humble', rel_repo, 'pkg_a', 'package.xml') is None
        assert cached_rel('humble', rel_repo, 'pkg_a', 'package.xml') is None
        assert cached_rel('humble', rel_repo, 'pkg_a', 'README.md') is None
        assert cached_rel('humble', rel_repo, 'pkg_a', 'CHANGELOG.rst') is None
        assert '<name>pkg_b</name>' in cached_rel('humble', rel_repo, 'pkg_b', 'package.xml')
    assert rel_calls == [('pkg_a', 'package.xml'), ('pkg_b', 'package.xml')]


def test_cross_run_source_negative_cache_and_zero_package_hit():
    dist_data = sample_dist_file_data('andino', url='https://github.com/Ekumen-OS/andino.git', version='humble')

    # Run 1: fails permanently -> persisted in YAML
    c1 = DistributionCache(
        'humble', distribution_file_data=dist_data,
        config={'source_package_resources': {'package.xml': True}, 'failure_retry_delta': 3600},
    )
    with capture_logs(level=logging.ERROR):
        assert CachedSourceManifestProvider(c1, [MagicMock(side_effect=PermanentManifestError('404'))])(
            c1.distribution_file.repositories['andino'].source_repository
        ) is None
    assert c1.failed_source_repos['andino']['permanent'] is True
    loaded = yaml.safe_load(yaml.safe_dump(c1.get_data(version=3)))

    # Run 2 (within TTL): skips fetch
    c2 = DistributionCache('humble', data=loaded)
    c2.update_distribution([dist_data])
    never = MagicMock(side_effect=AssertionError('Must skip within failure_retry_delta'))
    assert CachedSourceManifestProvider(c2, [never])(c2.distribution_file.repositories['andino'].source_repository) is None
    never.assert_not_called()

    # Run 3 (branch changed humble -> main): immediately invalidated & retried
    c3 = DistributionCache('humble', data=loaded)
    c3.update_distribution([sample_dist_file_data('andino', url='https://github.com/Ekumen-OS/andino.git', version='main')])
    assert 'andino' not in c3.failed_source_repos
    ok_rc = SourceRepositoryCache.from_ref('1234567890')
    ok_mp = MagicMock(return_value=ok_rc)
    assert CachedSourceManifestProvider(c3, [ok_mp])(c3.distribution_file.repositories['andino'].source_repository) is ok_rc
    assert ok_mp.call_count == 1 and 'andino' in c3.source_repo_resources and 'andino' not in c3.failed_source_repos

    # Run 4: Permanent failure (default 7-day TTL) stays cached after 2 hours,
    # expires after > 7 days; transient failure expires after failure_retry_delta (1h).
    c4 = DistributionCache('humble', data=loaded)
    c4.failed_source_repos['andino']['failed_at'] = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    ).isoformat()
    c4.update_distribution([dist_data])
    assert 'andino' in c4.failed_source_repos

    c4_expired = DistributionCache('humble', data=loaded)
    c4_expired.failed_source_repos['andino']['failed_at'] = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=8)
    ).isoformat()
    c4_expired.update_distribution([dist_data])
    assert 'andino' not in c4_expired.failed_source_repos

    # Transient failure (permanent=False) expires after failure_retry_delta (1h)
    c4_transient = DistributionCache('humble', data=loaded)
    c4_transient.failed_source_repos['andino']['permanent'] = False
    c4_transient.failed_source_repos['andino']['failed_at'] = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    ).isoformat()
    c4_transient.update_distribution([dist_data])
    assert 'andino' not in c4_transient.failed_source_repos

    # permanent_failure_retry_delta=0 forces pruning permanent failures
    c4_force = DistributionCache('humble', data=loaded)
    c4_force.apply_config({
        'source_package_resources': {'package.xml': True},
        'permanent_failure_retry_delta': 0,
    })
    c4_force.update_distribution([dist_data])
    assert 'andino' not in c4_force.failed_source_repos

    # apply_config({}) disabling source clears failed_source_repos
    c5 = DistributionCache('humble', data=loaded)
    assert 'andino' in c5.failed_source_repos
    c5.apply_config({})
    assert c5.failed_source_repos == {}

    # 0-package repo is a cache hit and preserves truncated metadata
    docs_dist = sample_dist_file_data('docs_only', url='https://github.com/example/docs_only.git', version='main')
    cache_z = DistributionCache(
        'humble', distribution_file_data=docs_dist,
        config={'source_package_resources': {'package.xml': True}, 'source_repo_metadata': {'readme': {'enabled': True, 'max_lines': 3}}},
    )
    empty_rc = SourceRepositoryCache.from_ref('abcdef1234')
    empty_rc.set_metadata('readme', 'line1\nline2\nline3\nline4\nline5')
    assert len(empty_rc) == 0
    repo_z = cache_z.distribution_file.repositories['docs_only'].source_repository

    mp1 = MagicMock(return_value=empty_rc)
    first = CachedSourceManifestProvider(cache_z, [mp1])(repo_z)
    assert first is empty_rc and mp1.call_count == 1
    assert isinstance(first.last_update_time(), datetime.datetime)
    assert first.get_metadata('readme') == 'line1\nline2\nline3'
    assert first.get_metadata_truncation('readme') == {'kept_lines': 3, 'total_lines': 5}

    mp2 = MagicMock(side_effect=AssertionError('0-package repo must be a cache hit'))
    second = CachedSourceManifestProvider(cache_z, [mp2])(repo_z)
    assert second is empty_rc and second.get_metadata_truncation('readme') == {'kept_lines': 3, 'total_lines': 5}
    mp2.assert_not_called()

    dist_z = Distribution(cache_z.distribution_file, source_manifest_providers=[])
    dist_z._source_repo_resources['docs_only'] = empty_rc
    assert dist_z.is_source_metadata_crawled('readme', repo_name='docs_only') is True


def test_cross_run_release_negative_cache_ttl_invalidation_and_rate_limit(tmp_path, monkeypatch):
    def _rel_dist(version='1.0.0-1', tag='release/humble/{package}/{version}'):
        return {
            'type': 'distribution', 'version': 2,
            'repositories': {
                'andino_rel': {
                    'release': {
                        'packages': ['andino_pkg', 'sibling_pkg'],
                        'tags': {'release': tag},
                        'url': 'https://github.com/Ekumen-OS/andino-release.git',
                        'version': version,
                    }
                }
            },
        }

    dist_data = _rel_dist()
    cfg_rel = {'release_package_resources': {'package.xml': True}, 'failure_retry_delta': 3600}

    # 1. HostRateLimitError must NOT poison failed_release_packages
    c_rl = DistributionCache('humble', distribution_file_data=dist_data, config=cfg_rel)
    with capture_logs(level=logging.ERROR):
        assert CachedManifestProvider(c_rl, [MagicMock(side_effect=HostRateLimitError('github.com', 60.0, reason='429'))])(
            'humble', c_rl.distribution_file.repositories['andino_rel'].release_repository, 'andino_pkg', 'package.xml',
        ) is None
    assert 'andino_pkg' not in c_rl.failed_release_packages

    # 2. Permanent failure recorded while sibling succeeds; schema validates & legacy omits failures
    c1 = DistributionCache('humble', distribution_file_data=dist_data, config=cfg_rel)
    rel_repo1 = c1.distribution_file.repositories['andino_rel'].release_repository

    def mixed_mp(_d, _r, pkg, filepath='package.xml'):
        if pkg == 'andino_pkg':
            raise PermanentManifestError('specified tag is not a git tag')
        return pkg_xml(pkg, '1.0.0')

    with capture_logs(level=logging.ERROR):
        p1 = CachedManifestProvider(c1, [mixed_mp])
        assert p1('humble', rel_repo1, 'andino_pkg', 'package.xml') is None
        assert p1('humble', rel_repo1, 'sibling_pkg', 'package.xml') is not None
    assert c1.failed_release_packages['andino_pkg']['permanent'] is True
    assert c1.failed_release_packages['andino_pkg']['tag'] == 'release/humble/andino_pkg/1.0.0-1'
    assert 'sibling_pkg' not in c1.failed_release_packages and 'sibling_pkg' in c1.release_resources

    v3 = c1.get_data(version=3)
    validate_cache_data(v3)
    assert 'andino_pkg' not in v3['repositories']['andino_rel']['packages']
    assert 'andino_pkg' in v3['repositories']['andino_rel']['release_failures']
    assert 'release' in v3['repositories']['andino_rel']['packages']['sibling_pkg']
    assert 'failed_release_packages' not in v3 and 'failed_release_packages' not in c1.get_legacy_data()

    # 3. Reload within TTL -> cached_failure hit without provider call
    loaded = json.loads(json.dumps(v3))
    c2 = DistributionCache('humble', data=loaded)
    c2.update_distribution([dist_data])
    never = MagicMock(side_effect=AssertionError('Must skip release pkg within failure_retry_delta'))
    p2 = CachedManifestProvider(c2, [never])
    assert p2('humble', c2.distribution_file.repositories['andino_rel'].release_repository, 'andino_pkg', 'package.xml') is None
    assert p2.last_fetch_info['fetch_type'] == 'cached_failure'
    never.assert_not_called()

    # 4. Version bump, tag template change, TTL expiry, delta=0, or removal all invalidate
    c3 = DistributionCache('humble', data=loaded)
    c3.update_distribution([_rel_dist(version='1.1.0-1')])
    assert 'andino_pkg' not in c3.failed_release_packages
    ok_mp = MagicMock(return_value=pkg_xml('andino_pkg', '1.1.0'))
    assert CachedManifestProvider(c3, [ok_mp])('humble', c3.distribution_file.repositories['andino_rel'].release_repository, 'andino_pkg', 'package.xml') is not None
    assert ok_mp.call_count == 1 and 'andino_pkg' in c3.release_resources and 'andino_pkg' not in c3.failed_release_packages

    c_retag = DistributionCache('humble', data=loaded)
    c_retag.update_distribution([_rel_dist(tag='v2/humble/{package}/{version}')])
    assert 'andino_pkg' not in c_retag.failed_release_packages

    # Permanent failure stays cached after 2h (within 7d permanent_failure_retry_delta),
    # expires after > 7 days; transient failure expires after failure_retry_delta (1h).
    c_kept = DistributionCache('humble', data=loaded)
    c_kept.failed_release_packages['andino_pkg']['failed_at'] = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    ).isoformat()
    c_kept.update_distribution([dist_data])
    assert 'andino_pkg' in c_kept.failed_release_packages

    c_exp = DistributionCache('humble', data=loaded)
    c_exp.failed_release_packages['andino_pkg']['failed_at'] = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=8)
    ).isoformat()
    c_exp.update_distribution([dist_data])
    assert 'andino_pkg' not in c_exp.failed_release_packages

    c_trans = DistributionCache('humble', data=loaded)
    c_trans.failed_release_packages['andino_pkg']['permanent'] = False
    c_trans.failed_release_packages['andino_pkg']['failed_at'] = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    ).isoformat()
    c_trans.update_distribution([dist_data])
    assert 'andino_pkg' not in c_trans.failed_release_packages

    c_zero = DistributionCache('humble', data=loaded)
    c_zero.apply_config({'permanent_failure_retry_delta': 0})
    c_zero.update_distribution([dist_data])
    assert c_zero.failed_release_packages == {}

    # failure_retry_delta=0 alone keeps permanent failures cached (only forces transient retries)
    c_zero_transient = DistributionCache('humble', data=loaded)
    c_zero_transient.apply_config({'failure_retry_delta': 0})
    c_zero_transient.update_distribution([dist_data])
    assert 'andino_pkg' in c_zero_transient.failed_release_packages

    c_rem = DistributionCache('humble', data=loaded)
    c_rem.update_distribution([{'type': 'distribution', 'version': 2, 'repositories': {}}])
    assert c_rem.failed_release_packages == {}

    # 5. End-to-end InvalidPackage failure cached across runs and skips GraphQL prefetch
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    index_path = write_index_and_distros(tmp_path, {
        'humble': {
            'bad_xml_rel': {
                'release': {
                    'packages': ['bad_xml_pkg'],
                    'tags': {'release': 'release/humble/{package}/{version}'},
                    'url': 'https://github.com/org/bad-xml-release.git',
                    'version': '1.0.0-1',
                }
            }
        },
    })
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    fetch_calls = []

    def invalid_xml_mp(_d, _r, pkg, filepath='package.xml'):
        fetch_calls.append((pkg, filepath))
        return '<package format="2"><name>bad_xml_pkg</name><version>1.0.0</version></package>'

    cfg_e2e = {
        'release_package_resources': {'package.xml': True, 'README.md': True},
        'source_package_resources': {},
        'source_repo_metadata': {},
        'failure_retry_delta': 3600,
    }
    with patch('rosdistro.Distribution.default_manifest_providers', [invalid_xml_mp]), capture_logs(level=logging.ERROR):
        r1 = generate_distribution_caches(index_path, dist_names=['humble'], preclean=True, config=cfg_e2e, include_source=False, output_dir=str(out_dir), strict=False)
    assert r1['humble'].failed_release_packages['bad_xml_pkg']['permanent'] is True
    assert 'invalid package.xml' in r1['humble'].failed_release_packages['bad_xml_pkg']['error']
    assert 'bad_xml_pkg' not in r1['humble'].release_resources and len(fetch_calls) == 1

    fetch_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [invalid_xml_mp]), \
         patch('rosdistro.manifest_provider.github.prefetch_github_release_resources', side_effect=AssertionError('Must skip GraphQL prefetch')), \
         capture_logs(level=logging.ERROR):
        r2 = generate_distribution_caches(index_path, dist_names=['humble'], preclean=False, config=cfg_e2e, include_source=False, output_dir=str(out_dir), strict=False)
    assert fetch_calls == [] and 'bad_xml_pkg' in r2['humble'].failed_release_packages


def test_temp_git_clone_permanent_errors_skip_full_clone_and_checkout_ref_not_found():
    repo = SourceRepositorySpecification('perm_git_repo', {
        'type': 'git',
        'url': 'https://bitbucket.org/org/private_repo.git',
        'version': 'master',
    })

    # 1. Permanent repo/host errors (auth denied, DNS, TLS) fail fast on shallow clone
    # without attempting a second full clone and raise repo_level PermanentManifestError.
    for err_text in (
        "Cloning into '.'...\nfatal: could not read Username for 'https://bitbucket.org': terminal prompts disabled",
        "ssh: Could not resolve hostname git.gitorious.org: Name or service not known",
        "fatal: unable to access 'https://git.fawkesrobotics.org/x.git/': SSL: certificate subject name (other) does not match target hostname 'git.fawkesrobotics.org'",
    ):
        calls = []

        def fake_perm_cmd(self, *args, _err=err_text):
            if args == ('--version',):
                return {'returncode': 0, 'output': 'git version 2.40.0'}
            calls.append(args)
            return {'returncode': 128, 'timed_out': False, 'output': '', 'error': _err}

        with patch('rosdistro.manifest_provider.git.Git.command', fake_perm_cmd):
            try:
                git_source_manifest_provider(repo)
                assert False, 'Expected PermanentManifestError'
            except PermanentManifestError as e:
                assert e.repo_level is True
        assert len(calls) == 1
        assert '--depth' in calls[0]

    # 2. Missing checkout ref after full clone succeeds raises PermanentManifestError(repo_level=False)
    checkout_calls = []

    def fake_checkout_missing(self, *args):
        if args == ('--version',):
            return {'returncode': 0, 'output': 'git version 2.40.0'}
        checkout_calls.append(args)
        if args[0] == 'clone' and '--depth' in args:
            return {
                'returncode': 128, 'timed_out': False, 'output': '',
                'error': 'fatal: Remote branch master not found in upstream origin',
            }
        if args[0] == 'clone':
            return {'returncode': 0, 'timed_out': False, 'output': '', 'error': ''}
        if args[0] == 'checkout':
            return {
                'returncode': 1, 'timed_out': False, 'output': '',
                'error': "error: pathspec 'master' did not match any file(s) known to git",
            }
        return {'returncode': 0, 'output': '', 'error': ''}

    with patch('rosdistro.manifest_provider.git.Git.command', fake_checkout_missing):
        try:
            git_source_manifest_provider(repo)
            assert False, 'Expected PermanentManifestError on missing checkout ref'
        except PermanentManifestError as e:
            assert e.repo_level is False
    assert [c[0] for c in checkout_calls] == ['clone', 'clone', 'checkout']


def test_permanent_dns_and_tls_errors_across_http_providers():
    import ssl
    from urllib.error import URLError
    from rosdistro.manifest_provider import is_permanent_network_error
    from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
    from rosdistro.manifest_provider.tar import tar_manifest_provider

    dns_err = URLError(socket.gaierror(getattr(socket, 'EAI_NONAME', -2), 'Name or service not known'))
    tls_err = URLError(ssl.SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] hostname mismatch'))
    transient_dns = URLError(socket.gaierror(getattr(socket, 'EAI_AGAIN', -3), 'Temporary failure in name resolution'))
    transient_timeout = URLError(TimeoutError('timed out'))

    assert is_permanent_network_error(dns_err) is True
    assert is_permanent_network_error(tls_err) is True
    assert is_permanent_network_error(URLError(ssl.SSLError(1, '[SSL: WRONG_VERSION_NUMBER] wrong version number'))) is True
    assert is_permanent_network_error(transient_dns) is False
    assert is_permanent_network_error(transient_timeout) is False
    for err_name in ('EAI_FAIL', 'EAI_SYSTEM', 'EAI_MEMORY'):
        code = getattr(socket, err_name, None)
        if code is not None:
            assert is_permanent_network_error(URLError(socket.gaierror(code, err_name))) is False
    assert is_permanent_network_error(URLError('getaddrinfo failed')) is False
    for ssl_cls in ('SSLEOFError', 'SSLZeroReturnError', 'SSLSyscallError'):
        cls = getattr(ssl, ssl_cls, None)
        if cls is not None:
            assert is_permanent_network_error(URLError(cls('transient tls'))) is False
    assert is_permanent_network_error(URLError(ssl.SSLError('generic transport reset'))) is False
    # Untrusted HTTPError reason phrases must never be misclassified as DNS/TLS failures
    for code, phrase in (
        (502, 'Bad Gateway: name or service not known'),
        (429, 'rate limit: certificate verify failed'),
        (503, 'Service Unavailable: getaddrinfo failed'),
    ):
        http_err = HTTPError('https://example.com', code, phrase, {}, None)
        assert is_permanent_network_error(http_err) is False
        wrapped = RuntimeError('wrapped')
        wrapped.__cause__ = http_err
        assert is_permanent_network_error(wrapped) is False

    gh_src = SourceRepositorySpecification('gh_dead', {
        'type': 'git', 'url': 'https://github.com/org/repo.git', 'version': 'main',
    })
    gl_src = SourceRepositorySpecification('gl_dead', {
        'type': 'git', 'url': 'https://gitlab.com/org/repo.git', 'version': 'main',
    })
    bb_rel = ReleaseRepositorySpecification('bb_dead', {
        'type': 'git', 'url': 'https://bitbucket.org/org/repo-release.git',
        'version': '1.0.0-1', 'tags': {'release': 'release/humble/{package}/{version}'},
    })
    tar_rel = ReleaseRepositorySpecification('tar_dead', {
        'type': 'tar', 'url': 'https://dead.example.invalid/repo.tar.gz',
        'version': '1.0.0-1', 'tags': {'release': 'repo-1.0.0'},
    })

    for net_err in (dns_err, tls_err):
        with patch('rosdistro.manifest_provider.github.urlopen', side_effect=net_err):
            try:
                github_mp.github_source_manifest_provider(gh_src)
                assert False, 'Expected PermanentManifestError for GitHub'
            except PermanentManifestError as e:
                assert e.repo_level is True

        with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=net_err):
            try:
                gitlab_mp.gitlab_source_manifest_provider(gl_src)
                assert False, 'Expected PermanentManifestError for GitLab'
            except PermanentManifestError as e:
                assert e.repo_level is True

        with patch.object(bb_rel, 'has_remote_tag', return_value=True), \
                patch('rosdistro.manifest_provider.bitbucket.urlopen', side_effect=net_err):
            try:
                bitbucket_manifest_provider('humble', bb_rel, 'bb_dead', 'package.xml')
                assert False, 'Expected PermanentManifestError for Bitbucket'
            except PermanentManifestError as e:
                assert e.repo_level is True

        with patch('rosdistro.manifest_provider.tar.urlopen', side_effect=net_err):
            try:
                tar_manifest_provider('humble', tar_rel, 'tar_dead', 'package.xml')
                assert False, 'Expected PermanentManifestError for Tar'
            except PermanentManifestError as e:
                assert e.repo_level is True


def test_invalid_package_xml_and_unsupported_vcs_are_permanent():
    # 1. InvalidPackage during source tree scan skips git clone fallback and records permanent=True
    dist_file_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'bad_pkg_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://github.com/org/bad_pkg_repo.git',
                    'version': 'main',
                }
            },
            'svn_legacy_repo': {
                'source': {
                    'type': 'svn',
                    'url': 'https://swri-ros-pkg.googlecode.com/svn/branches/groovy/abb',
                    'version': 'trunk',
                }
            },
        },
    }
    cache = DistributionCache(
        'humble',
        distribution_file_data=dist_file_data,
        config={'source_package_resources': {'package.xml': True}},
    )

    sha = 'a' * 40
    tree_payload = json.dumps({
        'truncated': False,
        'tree': [{'path': 'package.xml', 'type': 'blob'}],
    })
    broken_xml = '<package format="2"><name>bad_pkg</name></package>'  # missing required tags

    def fake_gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        resp = MagicMock()
        if '/commits/' in url:
            resp.read.return_value = sha.encode('utf-8')
        elif '/git/trees/' in url:
            resp.read.return_value = tree_payload.encode('utf-8')
        else:
            resp.read.return_value = broken_xml.encode('utf-8')
        resp.headers = {}
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    git_fallback = MagicMock(side_effect=AssertionError('Must not clone on InvalidPackage'))
    cached_src = CachedSourceManifestProvider(cache, [github_mp.github_source_manifest_provider, git_fallback])
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_gh_urlopen), \
            capture_logs(level=logging.ERROR):
        assert cached_src(cache.distribution_file.repositories['bad_pkg_repo'].source_repository) is None
    git_fallback.assert_not_called()
    assert 'bad_pkg_repo' in cache.failed_source_repos
    assert cache.failed_source_repos['bad_pkg_repo']['permanent'] is True

    # 2. Non-git/non-tar VCS (all providers raise SkipManifestProvider) is recorded as permanent=True
    cached_src_full = CachedSourceManifestProvider(cache, Distribution.default_source_manifest_providers)
    with capture_logs(level=logging.ERROR):
        assert cached_src_full(cache.distribution_file.repositories['svn_legacy_repo'].source_repository) is None
    assert 'svn_legacy_repo' in cache.failed_source_repos
    assert cache.failed_source_repos['svn_legacy_repo']['permanent'] is True


def test_release_optional_resource_and_repo_level_failure_caching(tmp_path, monkeypatch):
    from rosdistro.distribution_cache_generator import write_distribution_cache

    dist_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'dead_multi_rel': {
                'release': {
                    'packages': ['pkg_a', 'pkg_b', 'pkg_c'],
                    'tags': {'release': 'release/foxy/{package}/{version}'},
                    'url': 'https://github.com/org/dead_multi-release.git',
                    'version': '1.0.0-1',
                },
            },
            'partial_tag_rel': {
                'release': {
                    'packages': ['missing_tag_pkg', 'good_sibling_pkg'],
                    'tags': {'release': 'release/foxy/{package}/{version}'},
                    'url': 'https://github.com/org/partial_tag-release.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    monkeypatch.setattr(github_mp, 'GITHUB_TOKEN', None)
    dist_dir = tmp_path / 'foxy'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {'foxy': {'distribution': ['foxy/distribution.yaml']}},
    }), encoding='utf-8')
    out_dir = tmp_path / 'out'
    out_dir.mkdir()

    # Seed a warm cache that ALREADY has package.xml for all packages (like legacy caches)
    # but is missing README.md and CHANGELOG.rst.
    cfg = CacheConfig({
        'release_package_resources': {
            'package.xml': True,
            'README.md': True,
            'CHANGELOG.rst': True,
        },
        'source_package_resources': {},
        'source_repo_metadata': {},
        'min_update_delta': 21600,  # 6h
    })
    seed_cache = DistributionCache('foxy', distribution_file_data=dist_data, config=cfg)
    for pkg in ('pkg_a', 'pkg_b', 'pkg_c', 'missing_tag_pkg', 'good_sibling_pkg'):
        seed_cache.release_resources[pkg] = {
            'version': '1.0.0-1',
            'package.xml': pkg_xml(pkg, '1.0.0'),
        }
    write_distribution_cache(
        'foxy', seed_cache, write_extended=True, output_dir=str(out_dir)
    )

    ls_remote_calls = []

    def fake_git_cmd(self, *args):
        if args == ('--version',):
            return {'returncode': 0, 'output': 'git version 2.40.0'}
        ls_remote_calls.append(args)
        url = args[1] if len(args) > 1 else ''
        if 'dead_multi-release.git' in url:
            return {
                'returncode': 128,
                'output': '',
                'error': "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
            }
        # partial_tag-release.git has good_sibling_pkg tag, NOT missing_tag_pkg tag
        return {
            'returncode': 0,
            'output': 'b' * 40 + '\trefs/tags/release/foxy/good_sibling_pkg/1.0.0-1',
            'error': '',
        }

    def fake_raw_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if 'good_sibling_pkg' in url and url.endswith('README.md'):
            resp = MagicMock()
            resp.read.return_value = b'# Good sibling README\n'
            resp.headers = {}
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp
        raise HTTPError(url, 404, 'Not Found', {}, None)

    # Run 1: dead_multi-release.git fails once with repo-level auth denial;
    # git_manifest_provider is NEVER called; partial_tag-release.git fails only missing_tag_pkg.
    with patch('rosdistro.vcs.Git.command', fake_git_cmd), \
            patch('rosdistro.manifest_provider.git._temp_git_clone', side_effect=AssertionError('Must not git clone')), \
            patch('rosdistro.manifest_provider.github.prefetch_github_release_resources', return_value=({}, {})), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_raw_urlopen), \
            capture_logs(level=logging.ERROR):
        caches_r1 = generate_distribution_caches(
            str(index_path), dist_names=['foxy'], preclean=False, config=cfg,
            include_source=False, output_dir=str(out_dir), max_workers=1,
        )

    c1 = caches_r1['foxy']
    validate_cache_data(c1.get_data(version=3))
    # dead_multi-release.git ran git ls-remote AT MOST ONCE across all 3 packages!
    dead_ls_calls = [a for a in ls_remote_calls if 'dead_multi-release.git' in str(a)]
    assert len(dead_ls_calls) == 1
    # Cached package.xml stayed intact for all packages, and optional-doc failures were persisted!
    for pkg in ('pkg_a', 'pkg_b', 'pkg_c', 'missing_tag_pkg'):
        assert 'package.xml' in c1.release_resources[pkg]
        assert pkg in c1.failed_release_packages
        assert c1.failed_release_packages[pkg]['permanent'] is True
    # Sibling package in partial_tag-release.git succeeded cleanly (not poisoned by tag-level error)!
    assert 'good_sibling_pkg' not in c1.failed_release_packages
    assert c1.release_resources['good_sibling_pkg']['README.md'] == '# Good sibling README'
    assert c1.release_resources['good_sibling_pkg']['CHANGELOG.rst'] is None

    # Age failures by 2 days (> 6h min_update_delta, < 7d permanent_failure_retry_delta) on disk.
    ext_json_path = out_dir / 'foxy-extended-cache.json'
    ext_gz_path = out_dir / 'foxy-extended-cache.json.gz'
    two_days_ago = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
    ).strftime('%Y-%m-%dT%H:%M:%SZ')
    disk_data = json.loads(ext_json_path.read_text(encoding='utf-8'))
    for rname in ('dead_multi_rel', 'partial_tag_rel'):
        for fail_entry in disk_data['repositories'][rname].get('release_failures', {}).values():
            fail_entry['failed_at'] = two_days_ago
    ext_json_path.write_text(json.dumps(disk_data), encoding='utf-8')
    ext_gz_path.unlink()

    # Run 2 (2 days later): skips BOTH GraphQL prefetch AND git/HTTP provider calls for all 4 failed pkgs!
    with patch('rosdistro.vcs.Git.command', side_effect=AssertionError('Must skip cached failure')), \
            patch('rosdistro.manifest_provider.git._temp_git_clone', side_effect=AssertionError('Must not git clone')), \
            patch('rosdistro.manifest_provider.github.prefetch_github_release_resources', side_effect=AssertionError('Must skip GraphQL prefetch')), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('Must skip raw HTTP')):
        caches_r2 = generate_distribution_caches(
            str(index_path), dist_names=['foxy'], preclean=False, config=cfg,
            include_source=False, output_dir=str(out_dir), max_workers=1,
        )
    c2 = caches_r2['foxy']
    for pkg in ('pkg_a', 'pkg_b', 'pkg_c', 'missing_tag_pkg'):
        assert 'package.xml' in c2.release_resources[pkg]
        assert pkg in c2.failed_release_packages

    # Switching config back to minimal (package.xml only) clears optional-resource failures!
    c2_minimal = DistributionCache('foxy', data=c2.get_data(version=3))
    c2_minimal.apply_config(CacheConfig.minimal())
    assert c2_minimal.failed_release_packages == {}

    # Run 3 (8 days later, > 7d permanent_failure_retry_delta): entries expire and recover cleanly!
    eight_days_ago = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=8)
    ).strftime('%Y-%m-%dT%H:%M:%SZ')
    disk_data = json.loads(ext_json_path.read_text(encoding='utf-8'))
    for rname in ('dead_multi_rel', 'partial_tag_rel'):
        for fail_entry in disk_data['repositories'][rname].get('release_failures', {}).values():
            fail_entry['failed_at'] = eight_days_ago
    ext_json_path.write_text(json.dumps(disk_data), encoding='utf-8')
    if ext_gz_path.exists():
        ext_gz_path.unlink()

    def recovered_tags(self, *args):
        if args == ('--version',):
            return {'returncode': 0, 'output': 'git version 2.40.0'}
        lines = [
            'c' * 40 + '\trefs/tags/release/foxy/%s/1.0.0-1' % p
            for p in ('pkg_a', 'pkg_b', 'pkg_c', 'missing_tag_pkg', 'good_sibling_pkg')
        ]
        return {'returncode': 0, 'output': '\n'.join(lines), 'error': ''}

    def recovered_raw(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if url.endswith('README.md'):
            resp = MagicMock()
            resp.read.return_value = b'# Recovered README\n'
            resp.headers = {}
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp
        raise HTTPError(url, 404, 'Not Found', {}, None)

    with patch('rosdistro.repository_specification.Git.command', recovered_tags), \
            patch('rosdistro.manifest_provider.github.prefetch_github_release_resources', return_value=({}, {})), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=recovered_raw):
        caches_r3 = generate_distribution_caches(
            str(index_path), dist_names=['foxy'], preclean=False, config=cfg,
            include_source=False, output_dir=str(out_dir), max_workers=1,
        )
    c3 = caches_r3['foxy']
    assert c3.failed_release_packages == {}
    for pkg in ('pkg_a', 'pkg_b', 'pkg_c', 'missing_tag_pkg'):
        assert c3.release_resources[pkg]['README.md'] == '# Recovered README'
        assert c3.release_resources[pkg]['CHANGELOG.rst'] is None


def test_cross_distro_within_run_failure_sharing_and_cli_overrides(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main as build_cache_main

    distro_a_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'timeout_repo': {
                'source': {'type': 'git', 'url': 'https://dead.example/timeout.git', 'version': 'master'},
            },
            'dead_host_repo': {
                'source': {'type': 'git', 'url': 'https://bitbucket.org/org/private.git', 'version': 'branch_a'},
            },
            'missing_branch_repo': {
                'source': {'type': 'git', 'url': 'https://github.com/org/partial.git', 'version': 'missing_branch'},
            },
            'dead_release_repo': {
                'release': {
                    'packages': ['dead_rel_a'],
                    'tags': {'release': 'release/distro_a/{package}/{version}'},
                    'url': 'https://github.com/org/dead-rel.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }
    distro_b_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            # Exact same (url, version) as distro_a -> skipped in distro_b
            'timeout_repo': {
                'source': {'type': 'git', 'url': 'https://dead.example/timeout.git', 'version': 'master'},
            },
            # Different branch on same repo-level permanently failed URL -> skipped in distro_b
            'dead_host_repo': {
                'source': {'type': 'git', 'url': 'https://bitbucket.org/org/private.git', 'version': 'branch_b'},
            },
            # Same missing branch -> skipped in distro_b; valid branch on same URL -> still fetched!
            'missing_branch_repo': {
                'source': {'type': 'git', 'url': 'https://github.com/org/partial.git', 'version': 'missing_branch'},
            },
            'good_branch_repo': {
                'source': {'type': 'git', 'url': 'https://github.com/org/partial.git', 'version': 'main'},
            },
            # Same dead release repo URL -> skipped in distro_b (including GraphQL prefetch)
            'dead_release_repo': {
                'release': {
                    'packages': ['dead_rel_b'],
                    'tags': {'release': 'release/distro_b/{package}/{version}'},
                    'url': 'https://github.com/org/dead-rel.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }
    monkeypatch.chdir(tmp_path)
    for dname, ddata in (('distro_a', distro_a_data), ('distro_b', distro_b_data)):
        ddir = tmp_path / dname
        ddir.mkdir()
        (ddir / 'distribution.yaml').write_text(yaml.safe_dump(ddata), encoding='utf-8')
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {
            'distro_a': {'distribution': ['distro_a/distribution.yaml']},
            'distro_b': {'distribution': ['distro_b/distribution.yaml']},
        },
    }), encoding='utf-8')

    src_calls = []
    rel_calls = []

    def fake_src_mp(repo, filepaths=None, metadata=None):
        src_calls.append((repo.url, repo.version))
        if 'timeout.git' in repo.url:
            raise RuntimeError('Command timed out after 120 seconds')
        if 'private.git' in repo.url:
            raise PermanentManifestError('terminal prompts disabled', repo_level=True)
        if 'partial.git' in repo.url and repo.version == 'missing_branch':
            raise PermanentManifestError('HTTP Error 422: Unprocessable Entity', repo_level=False)
        rc = SourceRepositoryCache.from_ref('f' * 40)
        rc.add('good_pkg', '', pkg_xml('good_pkg'), 'package.xml')
        return rc

    def fake_rel_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        rel_calls.append((dist_name, repo.url, pkg_name, filepath))
        raise PermanentManifestError('terminal prompts disabled', repo_level=True)

    cfg = CacheConfig({
        'release_package_resources': {'package.xml': True},
        'source_package_resources': {'package.xml': True},
        'source_repo_metadata': {},
    })
    out_dir = tmp_path / 'out'
    out_dir.mkdir()

    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src_mp]), \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel_mp]), \
            capture_logs(level=logging.ERROR):
        caches = generate_distribution_caches(
            str(index_path),
            dist_names=['distro_a', 'distro_b'],
            preclean=True,
            config=cfg,
            output_dir=str(out_dir),
            max_workers=1,
            strict=False,
        )

    # Each broken repo/ref was attempted ONLY ONCE across both distros, while good_branch_repo succeeded!
    assert src_calls == [
        ('https://bitbucket.org/org/private.git', 'branch_a'),
        ('https://github.com/org/partial.git', 'missing_branch'),
        ('https://dead.example/timeout.git', 'master'),
        ('https://github.com/org/partial.git', 'main'),
    ]
    assert rel_calls == [
        ('distro_a', 'https://github.com/org/dead-rel.git', 'dead_rel_a', 'package.xml'),
    ]

    # Failures were persisted in BOTH distros' caches with accurate permanent flags
    for dname, rel_pkg in (('distro_a', 'dead_rel_a'), ('distro_b', 'dead_rel_b')):
        c = caches[dname]
        assert c.failed_source_repos['timeout_repo']['permanent'] is False
        assert c.failed_source_repos['dead_host_repo']['permanent'] is True
        assert c.failed_source_repos['missing_branch_repo']['permanent'] is True
        assert c.failed_release_packages[rel_pkg]['permanent'] is True
    assert 'good_branch_repo' in caches['distro_b'].source_repo_resources

    # CLI --failure-retry-delta 0 forces retrying transient timeout_repo while keeping permanent failures cached!
    src_calls.clear()
    rel_calls.clear()
    monkeypatch.chdir(out_dir)
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src_mp]), \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel_mp]), \
            capture_logs(level=logging.ERROR):
        rc = build_cache_main([
            str(index_path), 'distro_a', '--config', 'minimal',
            '--include-source', '--no-strict',
            '--failure-retry-delta', '0',
        ])
    assert not rc
    # Only the transient timeout_repo was retried; permanent dead_host_repo, missing_branch_repo,
    # and dead_rel_a stayed skipped!
    assert src_calls == [('https://dead.example/timeout.git', 'master')]
    assert rel_calls == []
    disk_a = json.loads((out_dir / 'distro_a-extended-cache.json').read_text(encoding='utf-8'))
    assert disk_a['config']['failure_retry_delta'] == 0
    assert disk_a['config']['permanent_failure_retry_delta'] == 604800

    # CLI --permanent-failure-retry-delta 0 forces retrying permanent failures too!
    src_calls.clear()
    rel_calls.clear()
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src_mp]), \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel_mp]), \
            capture_logs(level=logging.ERROR):
        rc = build_cache_main([
            str(index_path), 'distro_a', '--config', 'minimal',
            '--include-source', '--no-strict',
            '--permanent-failure-retry-delta', '0',
        ])
    assert not rc
    assert ('https://bitbucket.org/org/private.git', 'branch_a') in src_calls
    assert ('https://github.com/org/partial.git', 'missing_branch') in src_calls
    assert ('distro_a', 'https://github.com/org/dead-rel.git', 'dead_rel_a', 'package.xml') in rel_calls
    disk_a2 = json.loads((out_dir / 'distro_a-extended-cache.json').read_text(encoding='utf-8'))
    assert disk_a2['config']['permanent_failure_retry_delta'] == 0


def test_common_iso_timestamp_normalization_and_astimezone_guard():
    import re as _re
    from rosdistro.common import format_utc_timestamp, parse_iso_timestamp

    # Verify normalized strings are strictly Python 3.9/3.10 fromisoformat()-compatible
    py39_re = _re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{6})?)?(?:[+-]\d{2}:\d{2}(?::\d{2})?)?$')
    orig_fromiso = datetime.datetime.fromisoformat
    seen_inputs = []

    class _StrictDatetime(datetime.datetime):
        @classmethod
        def fromisoformat(cls, s):
            seen_inputs.append(s)
            assert py39_re.match(s), 'Not Python 3.9/3.10 compatible: %r' % (s,)
            return orig_fromiso(s)

    with patch('rosdistro.common.datetime.datetime', _StrictDatetime):
        for raw, expected in (
            ('2026-04-01T12:00:00.1Z', '2026-04-01T12:00:00.100000Z'),
            ('2026-04-01t12:00:00.123456789z', '2026-04-01T12:00:00.123456Z'),
            ('2026-04-01T14:30:00+0230', '2026-04-01T12:00:00Z'),
            ('2026-04-01 05:00:00.25-0700', '2026-04-01T12:00:00.250000Z'),
            ('2026-04-01T14:00:00+02', '2026-04-01T12:00:00Z'),
        ):
            parsed = parse_iso_timestamp(raw)
            assert parsed is not None
            assert format_utc_timestamp(raw) == expected
    assert len(seen_inputs) == 10
    assert parse_iso_timestamp('not-a-timestamp') is None
    assert parse_iso_timestamp('') is None

    # Guard against astimezone() raising OSError/OverflowError/ValueError on naive datetimes
    class _OverflowDatetime(datetime.datetime):
        def astimezone(self, tz=None):
            raise OverflowError('out of range')

    naive = _OverflowDatetime(1, 1, 1, 0, 0, 0)
    assert format_utc_timestamp(naive) == '0001-01-01T00:00:00Z'


def test_offline_conftest_blocks_external_http_and_clears_token(tmp_path):
    import http.client
    import urllib.request

    assert os.getenv('GITHUB_TOKEN') is None
    assert github_mp.GITHUB_TOKEN is None
    for call in (
        lambda: urllib.request.urlopen('https://api.github.com/graphql'),
        lambda: github_mp.urlopen(urllib.request.Request('http://example.com/')),
        lambda: http.client.HTTPConnection('example.com', 80).connect(),
        lambda: http.client.HTTPSConnection('api.github.com', 443).connect(),
    ):
        with pytest.raises(pytest.fail.Exception):
            call()
    local = tmp_path / 'sample.txt'
    local.write_text('ok', encoding='utf-8')
    with urllib.request.urlopen(local.as_uri()) as fh:
        assert fh.read() == b'ok'
    with patch('urllib.request.urlopen', return_value='mocked'):
        assert urllib.request.urlopen('https://example.com/') == 'mocked'
