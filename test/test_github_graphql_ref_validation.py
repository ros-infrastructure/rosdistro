import datetime
import io
import json
import re
import threading
from unittest.mock import patch
from urllib.error import HTTPError

from rosdistro.distribution_cache import CacheConfig, DistributionCache
from rosdistro.distribution_cache_generator import _NeighborCachePool, generate_distribution_caches
from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider import github as github_mp
from rosdistro.rate_limiter import RateLimiter, use_rate_limiter

from .helpers import (
    make_source_repo_cache,
    mock_http_response,
    pkg_xml,
    write_index_and_distros,
)

_REPO_HDR_RE = re.compile(r'(r\d+):\s*repository\(owner:\s*"([^"]+)",\s*name:\s*"([^"]+)"\)\s*\{')
_FIELD_REF_RE = re.compile(r'([htq]\d+):\s*ref\(qualifiedName:\s*"([^"]+)"\)')
_RELEASE_OBJ_RE = re.compile(r'(f\d+_\d+):\s*object\(expression:\s*"([^"]+)"\)')


def _make_sha(idx):
    return '%040x' % (idx + 1)


def _make_expired_cache(dist_name, repos, cached_shas, min_update_delta=3600):
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cache = DistributionCache(
        dist_name,
        distribution_file_data=dist_data,
        config=CacheConfig({'source_package_resources': {'package.xml': True}, 'min_update_delta': min_update_delta}),
    )
    old_ts = datetime.datetime.now() - datetime.timedelta(hours=3)
    for repo_name, sha in cached_shas.items():
        cache.source_repo_resources[repo_name] = make_source_repo_cache(
            ref=sha,
            packages={repo_name + '_pkg': {'package_path': '', 'package.xml': '<package><name>%s_pkg</name></package>' % repo_name}},
            last_update_time=old_ts,
        )
    return cache, dist_data


def _parse_graphql_request(req):
    assert req.get_full_url() == github_mp.GITHUB_GRAPHQL_URL
    assert req.get_method() == 'POST'
    assert req.get_header('Authorization') == 'Bearer test-token'
    assert req.get_header('Content-type') == 'application/json'
    return json.loads(req.data.decode('utf-8'))['query']


def _build_graphql_response(query, ref_table=None, blob_table=None, rate_limit=None, errors=None, repo_overrides=None):
    """Evaluate a GraphQL query against ref_table and optional blob_table."""
    data = {}
    ref_table = ref_table or {}
    blob_table = blob_table or {}
    repo_overrides = repo_overrides or {}
    pos = 0
    while True:
        m = _REPO_HDR_RE.search(query, pos)
        if not m:
            break
        alias, owner, name = m.group(1), m.group(2), m.group(3)
        body_start = m.end()
        depth, i = 1, body_start
        while i < len(query) and depth > 0:
            depth += (query[i] == '{') - (query[i] == '}')
            i += 1
        block, pos = query[body_start:i - 1], i
        if (owner, name) in repo_overrides:
            data[alias] = repo_overrides[(owner, name)]
            continue
        repo_obj = {fa: ref_table.get((owner, name, qn)) for fa, qn in _FIELD_REF_RE.findall(block)}
        for oa, expr in _RELEASE_OBJ_RE.findall(block):
            repo_obj[oa] = blob_table.get((owner, name, expr))
        data[alias] = repo_obj

    data['rateLimit'] = rate_limit if rate_limit is not None else {
        'remaining': 4999, 'resetAt': '2026-11-20T07:00:00Z', 'cost': 1,
    }
    resp_obj = {'data': data}
    if errors is not None:
        resp_obj['errors'] = errors
    return mock_http_response(resp_obj)


def test_graphql_batching_chunking_ttl_refresh_and_console_quiet(monkeypatch, capsys):
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.setenv('ROSDISTRO_GITHUB_GRAPHQL_BATCH_SIZE', '50')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)

    repos, cached_shas, ref_table = {}, {}, {}
    for i in range(120):
        name, sha = 'repo_%03d' % i, _make_sha(i)
        repos[name] = {'source': {'type': 'git', 'url': 'https://github.com/ros2/%s.git' % name, 'version': 'rolling'}}
        cached_shas[name] = _make_sha(9999) if i == 119 else sha
        ref_table[('ros2', name, 'refs/heads/rolling')] = {'target': {'oid': sha}}

    cache, dist_data = _make_expired_cache('rolling', repos, cached_shas)
    gql_calls, lock = [], threading.Lock()

    def fake_urlopen(req, timeout=None):
        query = _parse_graphql_request(req)
        with lock:
            gql_calls.append(query)
        return _build_graphql_response(query, ref_table)

    before = datetime.datetime.now(datetime.timezone.utc)
    with use_reporter(FetchReporter(debug=False)), \
         patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        cache.update_distribution([dist_data], max_workers=4)

    assert len(gql_calls) == 3
    mock_git.return_value.command.assert_not_called()
    assert len(cache.source_repo_resources) == 119 and 'repo_119' not in cache.source_repo_resources
    assert cache.source_repo_resources['repo_000'].last_update_time() >= before

    out = capsys.readouterr().out
    assert 'github_graphql=120' in out and 'kept=119, dropped=1' in out
    assert 'repo_000 via=github_graphql' not in out
    assert 'repo_119 via=github_graphql (dropped' in out

    # Immediate second run skips GraphQL & git ls-remote because TTL was refreshed
    gql_calls.clear()
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
         patch('rosdistro.distribution_cache.Git') as mock_git2:
        cache.update_distribution([dist_data], max_workers=4)
    assert gql_calls == []
    mock_git2.return_value.command.assert_not_called()


def test_graphql_ref_types_grouping_and_ambiguous_fallback(monkeypatch, capsys):
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)

    branch_sha, light_sha, annot_sha, qual_sha, both_sha = (_make_sha(i) for i in range(1, 6))
    ref_table = {
        ('ros2', 'rclcpp', 'refs/heads/rolling'): {'target': {'oid': branch_sha}},
        ('ros2', 'rclcpp', 'refs/tags/v1.0.0'): {'target': {'oid': light_sha}},
        ('ros2', 'rclcpp', 'refs/tags/v2.0.0'): {'target': {'target': {'oid': annot_sha}}},
        ('ros2', 'rclcpp', 'refs/heads/qualified'): {'target': {'oid': qual_sha}},
        ('ros2', 'rclcpp', 'refs/heads/same_ref'): {'target': {'oid': both_sha}},
        ('ros2', 'rclcpp', 'refs/tags/same_ref'): {'target': {'target': {'oid': both_sha}}},
    }
    queries = []

    def fake_urlopen(req, timeout=None):
        query = _parse_graphql_request(req)
        queries.append(query)
        return _build_graphql_response(query, ref_table)

    pairs = [
        ('https://github.com/ros2/rclcpp.git', 'rolling'),
        ('https://github.com/ROS2/rclcpp', 'rolling'),
        ('https://github.com/ros2/rclcpp.git', 'v1.0.0'),
        ('https://github.com/ros2/rclcpp.git', 'v2.0.0'),
        ('https://github.com/ros2/rclcpp.git', 'refs/heads/qualified'),
        ('https://github.com/ros2/rclcpp.git', 'same_ref'),
    ]
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen):
        resolved = github_mp.resolve_github_remote_refs(pairs, batch_size=50, max_workers=2)

    assert len(queries) == 1 and queries[0].count('repository(owner:') == 1
    assert 'q3: ref(qualifiedName: "refs/heads/qualified")' in queries[0]
    assert resolved == {
        pairs[0]: branch_sha, pairs[1]: branch_sha, pairs[2]: light_sha,
        pairs[3]: annot_sha, pairs[4]: qual_sha, pairs[5]: both_sha,
    }

    # Ambiguous branch vs tag with differing OIDs falls back to git ls-remote
    b_sha, t_sha = _make_sha(10), _make_sha(11)
    repos = {'ambig': {'source': {'type': 'git', 'url': 'https://github.com/org/ambig.git', 'version': 'v1'}}}
    cache, dist_data = _make_expired_cache('rolling', repos, {'ambig': t_sha})
    ambig_table = {
        ('org', 'ambig', 'refs/heads/v1'): {'target': {'oid': b_sha}},
        ('org', 'ambig', 'refs/tags/v1'): {'target': {'oid': t_sha}},
    }
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda r, timeout=None: _build_graphql_response(_parse_graphql_request(r), ambig_table)), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/v1\n%s\trefs/tags/v1\n' % (b_sha, t_sha)}
        cache.update_distribution([dist_data], max_workers=2)
    mock_git.return_value.command.assert_called_once()
    assert 'ambig' in cache.source_repo_resources and 'git_ls_remote=1' in capsys.readouterr().out


def test_graphql_mixed_hosts_and_partial_errors_fallback_without_poisoning(monkeypatch, capsys):
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)

    gh_ok, gh_priv, gl_sha, bb_sha, cust_sha = (_make_sha(i) for i in range(20, 25))
    urls = {
        'gh_ok': 'https://github.com/org/gh_ok.git',
        'gh_missing': 'https://github.com/org/gh_missing.git',
        'gl_repo': 'https://gitlab.com/org/gl_repo.git',
        'bb_repo': 'https://bitbucket.org/org/bb_repo.git',
        'custom_repo': 'https://git.example.org/org/custom.git',
    }
    repos = {k: {'source': {'type': 'git', 'url': u, 'version': 'main'}} for k, u in urls.items()}
    shas = {'gh_ok': gh_ok, 'gh_missing': gh_priv, 'gl_repo': gl_sha, 'bb_repo': bb_sha, 'custom_repo': cust_sha}
    cache, dist_data = _make_expired_cache('rolling', repos, shas)

    def fake_urlopen(req, timeout=None):
        query = _parse_graphql_request(req)
        for non_gh in ('gitlab.com', 'bitbucket.org', 'example.org'):
            assert non_gh not in query
        m_missing = re.search(r'(r\d+):\s*repository\(owner:\s*"org",\s*name:\s*"gh_missing"\)', query)
        assert m_missing is not None
        return _build_graphql_response(
            query, {('org', 'gh_ok', 'refs/heads/main'): {'target': {'oid': gh_ok}}},
            repo_overrides={('org', 'gh_missing'): None},
            errors=[{'type': 'NOT_FOUND', 'path': [m_missing.group(1)], 'message': 'Could not resolve'}],
        )

    ls_remote_urls = []
    sha_by_url = {urls[k]: shas[k] for k in ('gh_missing', 'gl_repo', 'bb_repo', 'custom_repo')}

    def fake_git(*args):
        ls_remote_urls.append(args[1])
        return {'returncode': 0, 'output': '%s\trefs/heads/main\n' % sha_by_url[args[1]]}

    known_refs = {}
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git
        cache.update_distribution([dist_data], known_remote_refs=known_refs, max_workers=4)

    assert sorted(ls_remote_urls) == sorted(sha_by_url)
    assert known_refs[(urls['gh_ok'], 'main')] == gh_ok
    assert known_refs[(urls['gh_missing'], 'main')] == gh_priv
    assert len(cache.source_repo_resources) == 5 and cache.failed_source_repos == {}
    out = capsys.readouterr().out
    assert 'github_graphql=1' in out and 'git_ls_remote=4' in out


def test_graphql_batch_errors_rate_limit_and_disable_flags(monkeypatch):
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    pairs = [('https://github.com/org/r%d.git' % i, 'main') for i in range(6)]

    # 1. HTTP 401, HTTP 502, and GraphQL RATE_LIMITED all stop cleanly without raising
    for subset, handler in (
        (pairs, lambda req, timeout=None: (_ for _ in ()).throw(HTTPError(req.get_full_url(), 401, 'Unauthorized', {}, None))),
        (pairs[:2], lambda req, timeout=None: (_ for _ in ()).throw(HTTPError(req.get_full_url(), 502, 'Bad Gateway', {}, None))),
        (pairs, lambda req, timeout=None: mock_http_response({'data': None, 'errors': [{'type': 'RATE_LIMITED', 'message': 'limit'}]})),
    ):
        calls = [0]

        def wrapped(req, timeout=None, _h=handler, _c=calls):
            _c[0] += 1
            return _h(req, timeout=timeout)

        with patch('rosdistro.manifest_provider.github.urlopen', side_effect=wrapped):
            assert github_mp.resolve_github_remote_refs(subset, batch_size=2, max_workers=1) == {}
        assert calls[0] == 1

    # 2. Low rateLimit.remaining (< 50) keeps batch 1 results and stops batches 2 & 3
    calls = [0]
    ref_table = {('org', 'r%d' % i, 'refs/heads/main'): {'target': {'oid': _make_sha(i)}} for i in range(6)}

    def low_rem(req, timeout=None):
        calls[0] += 1
        return _build_graphql_response(
            _parse_graphql_request(req), ref_table,
            rate_limit={'remaining': 12, 'resetAt': '2026-11-20T07:00:00Z', 'cost': 1},
        )

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=low_rem):
        res = github_mp.resolve_github_remote_refs(pairs, batch_size=2, max_workers=1)
    assert calls[0] == 1 and set(res.keys()) == {pairs[0], pairs[1]}

    # 3. HostRateLimitError on http_graphql stops GraphQL without blocking REST http bucket
    limiter = RateLimiter(http_host_intervals={'api.github.com': 0.0})
    limiter.record_rate_limit('http_graphql', 'api.github.com', retry_after=600.0, remaining_budget=30.0, status_code=403)
    with use_rate_limiter(limiter), \
         patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('should not call HTTP')):
        assert github_mp.resolve_github_remote_refs(pairs, batch_size=2, max_workers=1) == {}
    with limiter.request_slot('http', 'api.github.com', remaining_budget=1.0) as waited:
        assert waited == 0.0

    # 4. Disabled without GITHUB_TOKEN or with ROSDISTRO_GITHUB_GRAPHQL=0 -> falls back to git ls-remote
    repos = {'r0': {'source': {'type': 'git', 'url': 'https://github.com/org/r0.git', 'version': 'main'}}}
    sha = _make_sha(50)
    for token, flag in ((None, None), ('test-token', '0')):
        if token is None:
            monkeypatch.delenv('GITHUB_TOKEN', raising=False)
            monkeypatch.setattr(github_mp, 'GITHUB_TOKEN', None)
        else:
            monkeypatch.setenv('GITHUB_TOKEN', token)
        if flag is None:
            monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
        else:
            monkeypatch.setenv('ROSDISTRO_GITHUB_GRAPHQL', flag)
        cache, dist_data = _make_expired_cache('rolling', repos, {'r0': sha})
        with patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('no GraphQL')), \
             patch('rosdistro.distribution_cache.Git') as mock_git:
            mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main\n' % sha}
            cache.update_distribution([dist_data], max_workers=2)
        mock_git.return_value.command.assert_called_once()


def test_graphql_prescan_exclusions_cross_distro_reuse_and_profiling(monkeypatch, capsys):
    from rosdistro import cache_profiler as cache_profiler_mod

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)

    sha_exp, sha_fresh, sha_pin, sha_known = (_make_sha(i) for i in range(60, 64))
    repos = {
        'expired_repo': {'source': {'type': 'git', 'url': 'https://github.com/org/expired.git', 'version': 'main'}},
        'fresh_repo': {'source': {'type': 'git', 'url': 'https://github.com/org/fresh.git', 'version': 'main'}},
        'pinned_repo': {'source': {'type': 'git', 'url': 'https://github.com/org/pinned.git', 'version': sha_pin}},
        'known_repo': {'source': {'type': 'git', 'url': 'https://github.com/org/known.git', 'version': 'main'}},
    }
    cache_a, dist_a = _make_expired_cache('distro_a', repos, {
        'expired_repo': sha_exp, 'fresh_repo': sha_fresh, 'pinned_repo': sha_pin, 'known_repo': sha_known,
    })
    cache_a.source_repo_resources['fresh_repo'].set_last_update_time(datetime.datetime.now())

    pool = _NeighborCachePool()
    pool.record_remote_ref('https://github.com/org/known.git', 'main', sha_known)
    queries = []

    def fake_urlopen(req, timeout=None):
        query = _parse_graphql_request(req)
        queries.append(query)
        return _build_graphql_response(query, {('org', 'expired', 'refs/heads/main'): {'target': {'oid': sha_exp}}})

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        cache_a.update_distribution([dist_a], known_remote_refs=pool.known_remote_refs, max_workers=2)

    assert len(queries) == 1 and 'expired' in queries[0]
    for skipped in ('fresh', 'pinned', 'known'):
        assert skipped not in queries[0]
    mock_git.return_value.command.assert_not_called()
    assert pool.known_remote_refs[('https://github.com/org/expired.git', 'main')] == sha_exp

    # Second distro reuses pool.known_remote_refs without GraphQL or git ls-remote
    cache_b, dist_b = _make_expired_cache('distro_b', {'expired_repo': repos['expired_repo']}, {'expired_repo': sha_exp})
    capsys.readouterr()
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('should reuse known_remote_refs')), \
         patch('rosdistro.distribution_cache.Git') as mock_git_b:
        cache_b.update_distribution([dist_b], known_remote_refs=pool.known_remote_refs, max_workers=2)
    mock_git_b.return_value.command.assert_not_called()
    assert 'known_remote_ref=1' in capsys.readouterr().out

    # OpenTelemetry profiling metadata and slowest_events filter
    if cache_profiler_mod.HAS_OTEL_API and cache_profiler_mod.HAS_OTEL_SDK:
        monkeypatch.setenv('ROSDISTRO_GITHUB_GRAPHQL_BATCH_SIZE', '2')
        p_repos, p_shas, p_refs = {}, {}, {}
        for i in range(4):
            n, s = 'gh_%d' % i, _make_sha(80 + i)
            p_repos[n] = {'source': {'type': 'git', 'url': 'https://github.com/org/%s.git' % n, 'version': 'main'}}
            p_shas[n] = s
            p_refs[('org', n, 'refs/heads/main')] = {'target': {'oid': s}}
        gl_sha = _make_sha(90)
        p_repos['gl_0'] = {'source': {'type': 'git', 'url': 'https://gitlab.com/org/gl_0.git', 'version': 'main'}}
        p_shas['gl_0'] = gl_sha
        p_cache, p_dist = _make_expired_cache('rolling', p_repos, p_shas)
        profiler = cache_profiler_mod.CacheProfiler(enabled=True, record_spans=True, record_trace_events=True)
        with cache_profiler_mod.use_profiler(profiler), \
             patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda r, timeout=None: _build_graphql_response(_parse_graphql_request(r), p_refs)), \
             patch('rosdistro.distribution_cache.Git') as mock_git_p:
            mock_git_p.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main\n' % gl_sha}
            with profiler.span('build_cache', kind='root'), \
                 profiler.span('distro:rolling', kind='distro', dist_name='rolling'), \
                 profiler.span('phase:update_cache', kind='phase', dist_name='rolling'):
                p_cache.update_distribution([p_dist], max_workers=2)
        report = profiler.to_dict(include_trace_events=True)
        profiler.shutdown()
        events = report['traceEvents']
        batch_ev = [e for e in events if e['name'].startswith('cache:github_graphql_batch')]
        assert len(batch_ev) == 1 and batch_ev[0]['args'].get('fetch_type') == 'github_graphql'
        assert batch_ev[0]['args'].get('detail') == 'requested=4, resolved=4'
        post_ev = [e for e in events if e['name'] == 'http:post [via=github_graphql]']
        assert sorted(e['args'].get('detail') for e in post_ev) == ['batch=1/2, repos=2', 'batch=2/2, repos=2']
        assert all(ev['fetch_type'] != 'github_graphql' for ev in report['rosdistroProfile']['slowest_events'])


def test_graphql_release_prefetch_batches_and_error_handling(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    monkeypatch.setenv('ROSDISTRO_GITHUB_GRAPHQL_BATCH_SIZE', '50')
    monkeypatch.setenv('ROSDISTRO_GITHUB_BLOB_BATCH_SIZE', '4')

    def _rel_stanza(pkgs, slug):
        return {'release': {'packages': pkgs, 'tags': {'release': 'release/rolling/{package}/{version}'}, 'url': 'https://github.com/ros2-gbp/%s.git' % slug, 'version': '1.0.0-1'}}

    index_path = write_index_and_distros(tmp_path, {
        'rolling': {
            'shared_rel': _rel_stanza(['pkg_a', 'pkg_b'], 'shared-release'),
            'binary_rel': _rel_stanza(['pkg_bin'], 'bin-release'),
            'missing_tag_rel': _rel_stanza(['pkg_missing_tag'], 'missing-release'),
        },
    })
    tag_a = 'refs/tags/release/rolling/pkg_a/1.0.0-1'
    tag_b = 'refs/tags/release/rolling/pkg_b/1.0.0-1'
    tag_bin = 'refs/tags/release/rolling/pkg_bin/1.0.0-1'
    tag_table = {
        ('ros2-gbp', 'shared-release', tag_a): {'target': {'oid': _make_sha(1)}},
        ('ros2-gbp', 'shared-release', tag_b): {'target': {'target': {'oid': _make_sha(2)}}},
        ('ros2-gbp', 'bin-release', tag_bin): {'target': {'oid': _make_sha(3)}},
    }
    blob_table = {
        ('ros2-gbp', 'shared-release', '%s:package.xml' % tag_a): {'text': pkg_xml('pkg_a'), 'isBinary': False},
        ('ros2-gbp', 'shared-release', '%s:README.md' % tag_a): {'text': '# pkg_a', 'isBinary': False},
        ('ros2-gbp', 'shared-release', '%s:package.xml' % tag_b): {'text': pkg_xml('pkg_b'), 'isBinary': False},
        ('ros2-gbp', 'shared-release', '%s:README.md' % tag_b): {'text': '# pkg_b', 'isBinary': False},
        ('ros2-gbp', 'shared-release', '%s:CHANGELOG.rst' % tag_b): {'text': '1.0.0', 'isBinary': False},
        ('ros2-gbp', 'bin-release', '%s:package.xml' % tag_bin): {'text': pkg_xml('pkg_bin'), 'isBinary': False},
        ('ros2-gbp', 'bin-release', '%s:README.md' % tag_bin): {'text': None, 'isBinary': True},
        ('ros2-gbp', 'bin-release', '%s:CHANGELOG.rst' % tag_bin): None,
    }
    gql_queries, raw_urls, ls_remote_urls = [], [], []
    lock = threading.Lock()

    def fake_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if url == github_mp.GITHUB_GRAPHQL_URL:
            query = _parse_graphql_request(req)
            with lock:
                gql_queries.append(query)
            return _build_graphql_response(query, tag_table, blob_table)
        with lock:
            raw_urls.append(url)
        if 'bin-release/release/rolling/pkg_bin/1.0.0-1/README.md' in url:
            return mock_http_response('# fallback raw README')
        raise AssertionError('Unexpected raw URL fetched: %s' % url)

    def fake_git(self, *args):
        if args and args[0] == 'ls-remote':
            with lock:
                ls_remote_urls.append(args[1])
            return {'returncode': 0, 'output': ''}
        raise AssertionError('Unexpected git command: %r' % (args,))

    cfg = CacheConfig({
        'release_package_resources': {'package.xml': True, 'README.md': True, 'CHANGELOG.rst': True},
        'source_package_resources': {}, 'source_repo_metadata': {},
    })
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen), \
         patch('rosdistro.repository_specification.Git.command', fake_git), \
         patch('rosdistro.Distribution.default_manifest_providers', [github_mp.github_manifest_provider]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=True, config=cfg, include_source=False, max_workers=4, strict=False,
        )

    assert len(gql_queries) >= 3
    assert ls_remote_urls == ['https://github.com/ros2-gbp/missing-release.git']
    assert len(raw_urls) == 1 and raw_urls[0].endswith('/bin-release/release/rolling/pkg_bin/1.0.0-1/README.md')
    cache = caches['rolling']
    assert '<name>pkg_a</name>' in cache.release_resources['pkg_a']['package.xml']
    assert cache.release_resources['pkg_a']['README.md'] == '# pkg_a'
    assert cache.release_resources['pkg_a']['CHANGELOG.rst'] is None
    assert cache.release_resources['pkg_b']['CHANGELOG.rst'] == '1.0.0'
    assert cache.release_resources['pkg_bin']['README.md'] == '# fallback raw README'
    assert 'pkg_missing_tag' not in cache.release_resources
    for r in cache.distribution_file.repositories.values():
        if r.release_repository is not None:
            assert not hasattr(r.release_repository, '_prefetched_tag_files')

    # Disabled via env / missing token, low remaining, empty Tree object {}, and HTTP 403
    reqs = [
        ('https://github.com/org/repo_a.git', 'v1.0.0', ['package.xml', 'README.md']),
        ('https://github.com/org/repo_b.git', 'v1.0.0', ['package.xml', 'README.md']),
    ]
    monkeypatch.setenv('ROSDISTRO_GITHUB_GRAPHQL', '0')
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('no call')):
        assert github_mp.prefetch_github_release_resources(reqs) == ({}, {})
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    monkeypatch.setattr(github_mp, 'GITHUB_TOKEN', None)
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('no call')):
        assert github_mp.prefetch_github_release_resources(reqs) == ({}, {})

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    low_tags = {
        ('org', 'repo_a', 'refs/tags/v1.0.0'): {'target': {'oid': _make_sha(1)}},
        ('org', 'repo_b', 'refs/tags/v1.0.0'): {'target': {'oid': _make_sha(2)}},
    }
    low_blobs = {
        ('org', 'repo_a', 'refs/tags/v1.0.0:package.xml'): {'text': '<package/>', 'isBinary': False},
        ('org', 'repo_a', 'refs/tags/v1.0.0:README.md'): {},
        ('org', 'repo_b', 'refs/tags/v1.0.0:package.xml'): {'text': '<package/>', 'isBinary': False},
    }
    calls = []

    def fake_low(req, timeout=None):
        q = _parse_graphql_request(req)
        calls.append(q)
        return _build_graphql_response(q, low_tags, low_blobs, rate_limit={'remaining': 10, 'resetAt': '2026-11-20T07:00:00Z', 'cost': 1})

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_low):
        tags, files = github_mp.prefetch_github_release_resources(reqs, batch_size=1, blob_batch_size=10, max_workers=1)
    assert len(calls) == 1
    assert ('https://github.com/org/repo_a.git', 'v1.0.0') in tags
    assert ('https://github.com/org/repo_b.git', 'v1.0.0') not in tags
    assert files == {('https://github.com/org/repo_a.git', 'v1.0.0', 'package.xml'): '<package/>'}

    err_403 = HTTPError(github_mp.GITHUB_GRAPHQL_URL, 403, 'Forbidden', {'X-RateLimit-Remaining': '4999'}, io.BytesIO(b'{"message": "denied"}'))
    calls.clear()

    def fake_403(req, timeout=None):
        calls.append(req)
        raise err_403

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_403):
        assert github_mp.prefetch_github_release_resources(reqs, batch_size=1, blob_batch_size=10, max_workers=1) == ({}, {})
    assert len(calls) == 1


def test_graphql_rate_limit_persistence_pathless_errors_and_incomplete_read(monkeypatch):
    import http.client
    from rosdistro.manifest_provider.engine import ManifestQuery
    from .helpers import src_repo

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    future_reset = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
    for payload in ({'data': {'r0': None, 'rateLimit': {'remaining': 5, 'resetAt': future_reset, 'cost': 1}}}, {'data': None, 'errors': [{'type': 'RATE_LIMITED', 'message': 'slow'}]}):
        lim, calls = RateLimiter(http_host_intervals={'api.github.com': 0.0}), [0]
        with use_rate_limiter(lim), patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda r, timeout=None, _p=payload, _c=calls: (_c.__setitem__(0, _c[0] + 1), mock_http_response(_p))[1]):
            github_mp.resolve_github_remote_refs([('https://github.com/o/a.git', 'main')])
            github_mp.prefetch_github_release_resources([('https://github.com/o/b.git', 'v1', ['package.xml'])])
        assert calls[0] == 1
        with lim.request_slot('http', 'api.github.com', remaining_budget=1.0) as waited:
            assert waited == 0.0
    for errs in ([{'message': 'boom'}], [{'type': 'RATE_LIMITED', 'path': ['r0', 'f0_0'], 'message': 'limit'}]):
        body = {'data': {'r0': {'t0': {'target': {'oid': _make_sha(1)}}, 'f0_0': None, 'f0_1': {'text': '# ok', 'isBinary': False}}}, 'errors': errs}
        with patch('rosdistro.manifest_provider.github.urlopen', return_value=mock_http_response(body)):
            tags, files = github_mp.prefetch_github_release_resources([('https://github.com/o/r.git', 'v1', ['package.xml', 'README.md'])])
        assert ('https://github.com/o/r.git', 'v1') in tags and ('https://github.com/o/r.git', 'v1', 'package.xml') not in files and files[('https://github.com/o/r.git', 'v1', 'README.md')] == '# ok'
    q, paths = ManifestQuery.for_source(src_repo('https://github.com/o/r.git')), [f'm{i}.msg' for i in range(10)]
    sess = github_mp._GitHubSession(q)
    sess.ref = _make_sha(2)
    with patch('rosdistro.manifest_provider.github.urlopen', return_value=mock_http_response({'data': {'repository': {'f0': None, 'f1': {'text': 'ok', 'isBinary': False}}}, 'errors': [{'message': 'partial'}]})):
        sess.prefetch_files(paths)
    assert 'm0.msg' not in sess._prefetched_files and sess._prefetched_files['m1.msg'] == 'ok'
    stream, sess2 = io.StringIO(), github_mp._GitHubSession(q)
    sess2.ref = _make_sha(2)
    with use_reporter(FetchReporter(debug=True, console_stream=stream)), patch('rosdistro.manifest_provider.github.urlopen', return_value=mock_http_response({'data': None, 'errors': [{'type': 'RATE_LIMITED'}]})):
        sess2.prefetch_files(paths)
    assert 'failed' in stream.getvalue()
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=http.client.IncompleteRead(b'')):
        assert github_mp.resolve_github_remote_refs([('https://github.com/o/a.git', 'main')]) == {}
