import os
from unittest.mock import patch

import pytest

from rosdistro.rate_limiter import HostRateLimitError, RateLimiter, use_rate_limiter
from rosdistro.repository_specification import RepositorySpecification
from rosdistro.vcs import Git


def test_repository_specification():
    data = {'type': 'git', 'url': 'https://github.com/ros/catkin.git'}
    r = RepositorySpecification("test", data)
    assert r.get_data() == data
    assert r.version is None
    assert r.get_url_parts() == ('github.com', 'ros/catkin')

    r.url = 'http://github.com/ros/catkin'
    assert r.get_url_parts() == ('github.com', 'ros/catkin')

    r.url = 'ssh://example.com/a/b/c.git'
    assert r.get_url_parts() == ('example.com', 'a/b/c')

    r.url = 'git://example.com/a/b/c/d.git'
    assert r.get_url_parts() == ('example.com', 'a/b/c/d')

    r.url = 'git@example.com:a/b/c/d/e.git'
    assert r.get_url_parts() == ('example.com', 'a/b/c/d/e')

    r.url = 'https://1234567890abcdeABCDE1234567890abcdeABCDE@example.com:a/b/c/d/e.git'
    assert r.get_url_parts() == ('1234567890abcdeABCDE1234567890abcdeABCDE@example.com', 'a/b/c/d/e')

    r.url = 'https://example.com/a.b/c.d/e.git'
    assert r.get_url_parts() == ('example.com', 'a.b/c.d/e')


def test_remote_refs_backoff_empty_cache_and_preamble_parsing():
    # 1. Empty 0-ref repository caches {} and does not re-run git ls-remote
    empty_calls = []
    empty_repo = RepositorySpecification('empty', {'url': 'https://github.com/org/empty.git'})
    with patch.object(Git, 'command', side_effect=lambda *a: (empty_calls.append(a), {'returncode': 0, 'output': ''})[1]):
        assert empty_repo.remote_refs == {}
        assert empty_repo.remote_tags == {}
        assert empty_repo.has_remote_tag('v1.0.0') is False
    assert len(empty_calls) == 1

    # 2. Non-tab preamble lines are skipped cleanly
    preamble_repo = RepositorySpecification('preamble', {'url': 'https://github.com/org/preamble.git'})
    out = "Warning: Permanently added 'github.com' to known hosts.\n\n" + ('a' * 40) + '\trefs/tags/v1.2.3\n'
    with patch.object(Git, 'command', return_value={'returncode': 0, 'output': out}):
        assert preamble_repo.remote_tags == {'v1.2.3': 'a' * 40}

    # 3. Retries 429 via run_git_with_backoff and raises HostRateLimitError when exhausted
    rl_calls = []
    sleeps = []

    def flaky_429(self, *args):
        rl_calls.append(args)
        if len(rl_calls) == 1:
            return {'returncode': 128, 'output': '', 'error': 'The requested URL returned error: 429'}
        return {'returncode': 0, 'output': ('b' * 40) + '\trefs/tags/v2.0.0\n', 'error': ''}

    rl_repo = RepositorySpecification('rl', {'url': 'https://github.com/org/rl.git'})
    with use_rate_limiter(RateLimiter(default_git_interval=0.0, jitter_fn=lambda d: d)), \
            patch.object(Git, 'command', flaky_429), \
            patch('rosdistro.repository_specification.time.sleep', side_effect=sleeps.append), \
            patch.dict(os.environ, {'ROSDISTRO_RETRY_MAX': '10'}, clear=False):
        assert rl_repo.has_remote_tag('v2.0.0') is True
    assert len(rl_calls) == 2 and sleeps == [1.0]

    exhausted_repo = RepositorySpecification('ex', {'url': 'https://user:SECRET@github.com/org/ex.git'})
    with patch.object(Git, 'command', return_value={'returncode': 128, 'output': '', 'error': 'HTTP 429 Too Many Requests'}), \
            patch.dict(os.environ, {'ROSDISTRO_RETRY_MAX': '0'}, clear=False):
        with pytest.raises(HostRateLimitError) as exc_info:
            _ = exhausted_repo.remote_refs
        assert 'SECRET' not in str(exc_info.value)
