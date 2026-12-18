import copy
import datetime
import gzip
import io
import json
import pickle
from unittest.mock import patch
from urllib.error import URLError

import pytest
import yaml

from rosdistro import (
    CacheConfig,
    DistributionCache,
    ResourceNotCrawledError,
    get_index,
)
from rosdistro.cli.rosdistro_build_cache import main as build_cache_main
from rosdistro.common import format_utc_timestamp
from rosdistro.distribution_cache_generator import (
    _get_cached_distribution,
    generate_distribution_caches,
)
from rosdistro.distribution_file import DistributionFile
from rosdistro.manifest_provider.sanitize import set_truncation_entry, truncate_doc_with_metadata
from rosdistro.rosdep_cache import build_rosdep_cache, merge_rosdep_caches_offline
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url
from .helpers import (
    make_source_repo_cache,
    pkg_xml,
    validate_cache_data,
    write_extended_cache_gz,
    write_legacy_cache_gz,
)


def _make_full_src_cache(ref, pkg_name='pkg_a', pkg_version='1.0.0', readme='# README', changelog='1.0.0\n* init', stars=10, last_update_time=None):
    rc = make_source_repo_cache(
        ref=ref, stars=stars, description='%s repo' % pkg_name, tags=['ros2'],
        last_commit_time='2026-04-01T12:00:00Z', contributing='# Contributing', readme='# Root README',
    )
    for k, v in (
        ('package.xml', pkg_xml(pkg_name, pkg_version, fmt=2)),
        ('README.md', readme), ('CHANGELOG.rst', changelog),
        ('launch_files', []), ('msg_files', []), ('srv_files', []), ('action_files', []),
        ('msg_definitions', {}), ('srv_definitions', {}), ('action_definitions', {}),
        ('plugin_definitions', {}), ('launch_summaries', {}),
    ):
        rc.add(pkg_name, pkg_name, v, k)
    if last_update_time is not None:
        rc.set_last_update_time(last_update_time)
    return rc


def _rel_stanza(pkg_name, version, dist_name='rolling', url=None, packages=None):
    pkgs = packages if packages is not None else [pkg_name]
    return {
        'release': {
            'packages': pkgs,
            'tags': {'release': 'release/%s/{package}/{version}' % dist_name},
            'url': url or ('https://github.com/org/%s-release.git' % pkg_name),
            'version': version,
        },
    }


def _src_stanza(url, version='main', vcs_type='git'):
    stanza = {'type': vcs_type, 'url': url}
    if version is not None:
        stanza['version'] = version
    return {'source': stanza}


def _extended_no_rosdep_config(**overrides):
    cfg = CacheConfig.extended().to_dict()
    cfg['rosdep'] = False
    cfg.update(overrides)
    return CacheConfig(cfg)


def _write_index(tmp_path, dist_entries, filename='index-v4.yaml'):
    index_path = tmp_path / filename
    index_path.write_text(yaml.safe_dump({'type': 'index', 'version': 4, 'distributions': dist_entries}), encoding='utf-8')
    return str(index_path)


def _setup_merge_env(tmp_path, monkeypatch, target_dist_data, local_cache=None, remote_cache=None, extra_index=None, dist_url=None):
    local_dir, remote_dir = tmp_path / 'local', tmp_path / 'remote'
    local_dir.mkdir(parents=True, exist_ok=True)
    remote_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(local_dir)
    if target_dist_data is not None:
        dist_dir = tmp_path / 'rolling'
        dist_dir.mkdir(exist_ok=True)
        (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(target_dist_data), encoding='utf-8')
    if local_cache is not None:
        write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    if remote_cache is not None:
        write_extended_cache_gz(remote_gz, remote_cache)
    entry = {'distribution': [dist_url or 'rolling/distribution.yaml']}
    if remote_cache is not None:
        entry['extended_distribution_cache'] = path_to_url(str(remote_gz))
    if extra_index:
        entry.update(extra_index)
    return local_dir, remote_gz, _write_index(tmp_path, {'rolling': entry})


def _rel_entry(pkg, ver, readme='# README', changelog=None):
    return {'version': ver, 'package.xml': pkg_xml(pkg, ver.split('-')[0], fmt=2), 'README.md': readme, 'CHANGELOG.rst': changelog}


def test_merge_release_resources_local_remote_and_both_outdated(tmp_path, monkeypatch, capsys):
    target_repos = {
        'repo_remote_fresh': _rel_stanza('pkg_remote_fresh', '1.1.0-1'),
        'repo_local_fresh': _rel_stanza('pkg_local_fresh', '2.0.0-1'),
        'repo_both_stale': _rel_stanza('pkg_both_stale', '3.0.0-1'),
        'repo_new_in_remote': _rel_stanza('pkg_new_in_remote', '1.0.0-1'),
    }
    local_repos = {
        'repo_remote_fresh': _rel_stanza('pkg_remote_fresh', '1.0.0-1'),
        'repo_local_fresh': _rel_stanza('pkg_local_fresh', '2.0.0-1'),
        'repo_both_stale': _rel_stanza('pkg_both_stale', '1.0.0-1'),
    }
    remote_repos = {
        'repo_remote_fresh': _rel_stanza('pkg_remote_fresh', '1.1.0-1'),
        'repo_local_fresh': _rel_stanza('pkg_local_fresh', '1.9.0-1'),
        'repo_both_stale': _rel_stanza('pkg_both_stale', '2.0.0-1'),
        'repo_new_in_remote': _rel_stanza('pkg_new_in_remote', '1.0.0-1'),
    }
    cfg = _extended_no_rosdep_config()
    local_cache = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': local_repos}, config=cfg)
    local_cache.release_resources = {
        'pkg_remote_fresh': _rel_entry('pkg_remote_fresh', '1.0.0-1', '# old local'),
        'pkg_local_fresh': _rel_entry('pkg_local_fresh', '2.0.0-1', '# fresh local README', 'local changelog'),
        'pkg_both_stale': _rel_entry('pkg_both_stale', '1.0.0-1', '# old local'),
    }
    remote_cache = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': remote_repos}, config=cfg)
    remote_cache.release_resources = {
        'pkg_remote_fresh': _rel_entry('pkg_remote_fresh', '1.1.0-1', '# fresh remote README'),
        'pkg_local_fresh': _rel_entry('pkg_local_fresh', '1.9.0-1', '# old remote'),
        'pkg_both_stale': _rel_entry('pkg_both_stale', '2.0.0-1', '# old remote'),
        'pkg_new_in_remote': _rel_entry('pkg_new_in_remote', '1.0.0-1', '# new remote README', 'remote changelog'),
    }
    local_dir, _, index_path = _setup_merge_env(
        tmp_path, monkeypatch, {'type': 'distribution', 'version': 2, 'repositories': target_repos},
        local_cache=local_cache, remote_cache=remote_cache,
        extra_index={'distribution_type': 'ros2', 'distribution_status': 'rolling', 'python_version': 3},
    )

    rel_calls = []

    def fake_rel(_d, _r, pkg, fp='package.xml'):
        rel_calls.append((pkg, fp))
        return pkg_xml(pkg, '3.0.0', fmt=2) if fp == 'package.xml' else '# fetched %s %s' % (pkg, fp)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        merged = generate_distribution_caches(index_path, dist_names=['rolling'], config=cfg, output_dir=str(local_dir))['rolling']

    assert {pkg for pkg, _ in rel_calls} == {'pkg_both_stale'}
    assert merged.release_resources['pkg_remote_fresh']['README.md'] == '# fresh remote README'
    assert merged.release_resources['pkg_remote_fresh']['CHANGELOG.rst'] is None
    assert merged.release_resources['pkg_local_fresh']['README.md'] == '# fresh local README'
    assert merged.release_resources['pkg_new_in_remote']['README.md'] == '# new remote README'
    assert '<version>3.0.0</version>' in merged.release_resources['pkg_both_stale']['package.xml']
    out = capsys.readouterr().out
    assert '[rolling] [cache:load] rolling via=local_file (ok,' in out
    assert '[rolling] [cache:load] rolling via=remote_cache (ok,' in out
    assert 'local=1, remote=2, merged=0' in out
    validate_cache_data(merged.get_data(version=3))


def test_merge_release_per_resource_v2_v3_truncation_and_max_lines(tmp_path, monkeypatch):
    long_doc = '\n'.join('Line %d' % i for i in range(1, 161))
    trunc_100, meta_100 = truncate_doc_with_metadata(long_doc, 100)
    trunc_50, meta_50 = truncate_doc_with_metadata(long_doc, 50)
    repos = {'repo_a': _rel_stanza('pkg_a', '1.0.0-1'), 'repo_b': _rel_stanza('pkg_b', '2.0.0-1')}
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}

    # Case 1: Local v2 (package.xml only) + Remote v3 extended
    local_v2 = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.minimal())
    local_v2.release_resources = {
        'pkg_a': {'version': '1.0.0-1', 'package.xml': pkg_xml('pkg_a', '1.0.0', fmt=2)},
        'pkg_b': {'version': '2.0.0-1', 'package.xml': pkg_xml('pkg_b', '2.0.0', fmt=2)},
    }
    remote_v3 = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {'repo_a': repos['repo_a'], 'repo_b': _rel_stanza('pkg_b', '1.9.0-1')}},
        config=_extended_no_rosdep_config(),
    )
    pkg_a_entry = _rel_entry('pkg_a', '1.0.0-1', trunc_100, None)
    set_truncation_entry(pkg_a_entry, 'README.md', meta_100)
    remote_v3.release_resources = {'pkg_a': pkg_a_entry, 'pkg_b': _rel_entry('pkg_b', '1.9.0-1', '# old remote')}
    local_dir, _, index_path = _setup_merge_env(tmp_path, monkeypatch, dist_data, remote_cache=remote_v3)
    write_legacy_cache_gz(local_dir / 'rolling-cache.yaml.gz', local_v2)

    rel_calls = []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda _d, _r, p, fp='package.xml': (rel_calls.append((p, fp)), pkg_xml(p, '2.0.0', fmt=2) if fp == 'package.xml' else '# fetched')[1]]):
        merged = generate_distribution_caches(index_path, dist_names=['rolling'], config=_extended_no_rosdep_config())['rolling']
    assert set(rel_calls) == {('pkg_b', 'README.md'), ('pkg_b', 'CHANGELOG.rst')}
    assert merged.release_resources['pkg_a']['README.md'] == trunc_100
    assert merged.release_resources['pkg_a']['_truncation'] == {'README.md': meta_100}
    assert '<version>2.0.0</version>' in merged.release_resources['pkg_b']['package.xml']
    validate_cache_data(merged.get_data(version=3))

    # Case 2: Local truncated at max_lines=50 (invalidated for target 100), remote supplies max_lines=100
    local_dir_2 = tmp_path / 'local2'
    local_dir_2.mkdir()
    local_50 = DistributionCache(
        'rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {'repo_a': repos['repo_a']}},
        config=_extended_no_rosdep_config(release_package_resources={'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 50}, 'CHANGELOG.rst': True}),
    )
    pkg_a_50 = _rel_entry('pkg_a', '1.0.0-1', trunc_50, 'local changelog')
    set_truncation_entry(pkg_a_50, 'README.md', meta_50)
    local_50.release_resources['pkg_a'] = pkg_a_50
    write_extended_cache_gz(local_dir_2 / 'rolling-extended-cache.json.gz', local_50)
    (tmp_path / 'rolling' / 'distribution.yaml').write_text(yaml.safe_dump({'type': 'distribution', 'version': 2, 'repositories': {'repo_a': repos['repo_a']}}), encoding='utf-8')
    rel_calls_2 = []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda *a: rel_calls_2.append(a)]):
        c2 = generate_distribution_caches(index_path, dist_names=['rolling'], config=_extended_no_rosdep_config(), output_dir=str(local_dir_2))['rolling']
    assert rel_calls_2 == [] and c2.release_resources['pkg_a']['README.md'] == trunc_100
    assert c2.release_resources['pkg_a']['CHANGELOG.rst'] == 'local changelog'

    # Case 3: Local v3 + Remote legacy v2 fallback
    local_dir_3, remote_dir_3 = tmp_path / 'local3', tmp_path / 'remote3'
    local_dir_3.mkdir()
    remote_dir_3.mkdir()
    (tmp_path / 'rolling' / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')
    local_ext = DistributionCache(
        'rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {'repo_a': repos['repo_a'], 'repo_b': _rel_stanza('pkg_b', '1.9.0-1')}},
        config=_extended_no_rosdep_config(),
    )
    local_ext.release_resources = {'pkg_a': copy.deepcopy(pkg_a_entry), 'pkg_b': _rel_entry('pkg_b', '1.9.0-1', '# old local')}
    write_extended_cache_gz(local_dir_3 / 'rolling-extended-cache.json.gz', local_ext)
    remote_legacy_gz = remote_dir_3 / 'rolling-cache.yaml.gz'
    write_legacy_cache_gz(remote_legacy_gz, local_v2)
    index_legacy = _write_index(tmp_path, {'rolling': {'distribution': ['rolling/distribution.yaml'], 'distribution_cache': path_to_url(str(remote_legacy_gz))}}, filename='legacy.yaml')
    rel_calls_3 = []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda _d, _r, p, fp='package.xml': (rel_calls_3.append((p, fp)), '# fetched')[1]]):
        c3 = generate_distribution_caches(index_legacy, dist_names=['rolling'], config=_extended_no_rosdep_config(), output_dir=str(local_dir_3))['rolling']
    assert set(rel_calls_3) == {('pkg_b', 'README.md'), ('pkg_b', 'CHANGELOG.rst')}
    assert c3.release_resources['pkg_a']['README.md'] == trunc_100
    assert '<version>2.0.0</version>' in c3.release_resources['pkg_b']['package.xml']


def test_merge_source_repos_ttl_freshness_expired_ls_remote_and_graphql(tmp_path, monkeypatch):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    tz_pst, tz_jst = datetime.timezone(datetime.timedelta(hours=-8)), datetime.timezone(datetime.timedelta(hours=9))
    ts_expired = now_utc - datetime.timedelta(hours=4)
    ts_remote_fresh = now_utc - datetime.timedelta(minutes=15)
    cfg = _extended_no_rosdep_config()

    # 1. TTL freshness & cross-timezone comparison
    repos = {
        'repo_remote_fresh': _src_stanza('https://example.com/r1.git'),
        'repo_local_fresh': _src_stanza('https://example.com/r2.git'),
        'repo_both_fresh_remote_newer': _src_stanza('https://example.com/r3.git'),
        'repo_both_fresh_local_newer': _src_stanza('https://example.com/r4.git'),
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    lc = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    rc = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    specs = [
        ('repo_remote_fresh', 'p1', '1' * 40, ts_expired, '2' * 40, ts_remote_fresh),
        ('repo_local_fresh', 'p2', '3' * 40, (now_utc - datetime.timedelta(minutes=10)).astimezone(tz_pst), '4' * 40, ts_expired),
        ('repo_both_fresh_remote_newer', 'p3', '5' * 40, (now_utc - datetime.timedelta(minutes=45)).astimezone(tz_pst), '6' * 40, now_utc - datetime.timedelta(minutes=5)),
        ('repo_both_fresh_local_newer', 'p4', '7' * 40, (now_utc - datetime.timedelta(minutes=5)).astimezone(tz_jst), '8' * 40, now_utc - datetime.timedelta(minutes=45)),
    ]
    for rname, pkg, l_sha, l_ts, r_sha, r_ts in specs:
        lc.source_repo_resources[rname] = _make_full_src_cache(l_sha, pkg_name=pkg, last_update_time=l_ts)
        rc.source_repo_resources[rname] = _make_full_src_cache(r_sha, pkg_name=pkg, last_update_time=r_ts)

    _, _, index_path = _setup_merge_env(tmp_path / 'ttl', monkeypatch, dist_data, local_cache=lc, remote_cache=rc)
    src_calls = []
    with patch('rosdistro.Distribution.default_source_manifest_providers', [lambda r, **kw: src_calls.append(r.name)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        srcs = generate_distribution_caches(index_path, dist_names=['rolling'], config=cfg)['rolling'].source_repo_resources
    assert src_calls == []
    mock_git.return_value.command.assert_not_called()
    assert srcs['repo_remote_fresh'].ref() == '2' * 40 and srcs['repo_remote_fresh'].last_update_time() == ts_remote_fresh
    assert srcs['repo_local_fresh'].ref() == '3' * 40
    assert srcs['repo_both_fresh_remote_newer'].ref() == '6' * 40
    assert srcs['repo_both_fresh_local_newer'].ref() == '7' * 40

    # 2. Both expired -> single ls-remote per repo + min_update_delta=0 forces ls-remote but still reuses matches
    sha_a, sha_b, sha_c = 'a' * 40, 'b' * 40, 'c' * 40
    exp_repos = {
        'repo_match_remote': _src_stanza('https://example.com/match_remote.git'),
        'repo_match_local': _src_stanza('https://example.com/match_local.git'),
        'repo_match_both': _src_stanza('https://example.com/match_both.git'),
        'repo_both_stale': _src_stanza('https://example.com/both_stale.git'),
    }
    exp_dist = {'type': 'distribution', 'version': 2, 'repositories': exp_repos}
    elc = DistributionCache('rolling', distribution_file_data=exp_dist, config=cfg)
    erc = DistributionCache('rolling', distribution_file_data=exp_dist, config=cfg)
    t_old, t_new = now_utc - datetime.timedelta(hours=5), now_utc - datetime.timedelta(hours=2)
    for rname, pkg in (('repo_match_remote', 'p1'), ('repo_match_local', 'p2'), ('repo_both_stale', 'p4')):
        elc.source_repo_resources[rname] = _make_full_src_cache(sha_a, pkg_name=pkg, last_update_time=t_old)
        erc.source_repo_resources[rname] = _make_full_src_cache(sha_b, pkg_name=pkg, last_update_time=t_new)
    elc.source_repo_resources['repo_match_both'] = _make_full_src_cache(sha_a, pkg_name='p3', stars=10, last_update_time=t_old)
    erc.source_repo_resources['repo_match_both'] = _make_full_src_cache(sha_a, pkg_name='p3', stars=99, last_update_time=t_new)

    exp_local_dir, exp_remote_gz, exp_idx = _setup_merge_env(tmp_path / 'exp', monkeypatch, exp_dist, local_cache=elc, remote_cache=erc)
    upstream = {
        'https://example.com/match_remote.git': sha_b,
        'https://example.com/match_local.git': sha_a,
        'https://example.com/match_both.git': sha_a,
        'https://example.com/both_stale.git': sha_c,
    }
    ls_calls, src_calls = [], []

    def fake_git(*args, **_kw):
        ls_calls.append(args[1])
        return {'returncode': 0, 'output': '%s\trefs/heads/main' % upstream[args[1]]}

    def fake_src(repo, **_kw):
        src_calls.append(repo.name)
        return _make_full_src_cache(sha_c, pkg_name='p4', readme='# freshly crawled C')

    before = datetime.datetime.now(datetime.timezone.utc)
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git
        esrcs = generate_distribution_caches(exp_idx, dist_names=['rolling'], config=cfg, max_workers=2)['rolling'].source_repo_resources
    assert len(ls_calls) == 4 and src_calls == ['repo_both_stale']
    assert esrcs['repo_match_remote'].ref() == sha_b and esrcs['repo_match_remote'].last_update_time() >= before
    assert esrcs['repo_match_local'].ref() == sha_a and esrcs['repo_match_both'].get_metadata('stars') == 99
    assert esrcs['repo_both_stale'].get_package_resources('p4')['README.md'] == '# freshly crawled C'

    fresh_ts = now_utc - datetime.timedelta(minutes=1)
    for c_obj in (elc, erc):
        for entry in c_obj.source_repo_resources.values():
            entry.set_last_update_time(fresh_ts)
    write_extended_cache_gz(exp_local_dir / 'rolling-extended-cache.json.gz', elc)
    write_extended_cache_gz(exp_remote_gz, erc)
    ls_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git
        zsrcs = generate_distribution_caches(exp_idx, dist_names=['rolling'], config=cfg, min_update_delta=0, max_workers=2)['rolling'].source_repo_resources
    assert len(ls_calls) == 4 and src_calls == ['repo_both_stale']
    assert zsrcs['repo_match_remote'].ref() == sha_b and zsrcs['repo_match_local'].ref() == sha_a

    # 3. GitHub GraphQL skips TTL-fresh remote and batches expired repos
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    gh_dist = {
        'type': 'distribution', 'version': 2,
        'repositories': {
            'gh_remote_fresh': _src_stanza('https://github.com/org/fresh.git'),
            'gh_expired_match_remote': _src_stanza('https://github.com/org/match_remote.git'),
            'gh_expired_both_stale': _src_stanza('https://github.com/org/both_stale.git'),
        },
    }
    glc = DistributionCache('rolling', distribution_file_data=gh_dist, config=cfg)
    grc = DistributionCache('rolling', distribution_file_data=gh_dist, config=cfg)
    for rname, pkg, r_ts in (('gh_remote_fresh', 'p1', ts_remote_fresh), ('gh_expired_match_remote', 'p2', ts_expired), ('gh_expired_both_stale', 'p3', ts_expired)):
        glc.source_repo_resources[rname] = _make_full_src_cache(sha_a, pkg_name=pkg, last_update_time=ts_expired)
        grc.source_repo_resources[rname] = _make_full_src_cache(sha_b, pkg_name=pkg, last_update_time=r_ts)
    queried = []
    with patch('rosdistro.manifest_provider.github.resolve_github_remote_refs', side_effect=lambda pairs, max_workers=1: (queried.extend(pairs), {('https://github.com/org/match_remote.git', 'main'): sha_b, ('https://github.com/org/both_stale.git', 'main'): sha_c})[1]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        glc.update_distribution([gh_dist], max_workers=2, secondary_caches=[('remote', grc)])
    mock_git.return_value.command.assert_not_called()
    assert set(queried) == {('https://github.com/org/match_remote.git', 'main'), ('https://github.com/org/both_stale.git', 'main')}
    assert glc.source_repo_resources['gh_remote_fresh'].ref() == sha_b
    assert glc.source_repo_resources['gh_expired_match_remote'].ref() == sha_b
    assert 'gh_expired_both_stale' not in glc.source_repo_resources


def test_merge_source_pinned_url_change_rename_and_known_remote_ref():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh, old = now_utc - datetime.timedelta(minutes=5), now_utc - datetime.timedelta(hours=5)
    pinned_sha, other_sha, new_sha = '1234567890abcdef' * 2 + '12345678', 'a' * 40, 'b' * 40
    cfg = _extended_no_rosdep_config()

    target_repos = {
        'pinned_repo': _src_stanza('https://example.com/pinned.git', version=pinned_sha),
        'url_changed_repo': _src_stanza('https://example.com/new_url.git'),
        'renamed_repo': _src_stanza('https://example.com/renamed.git'),
        'shared_ref_repo': _src_stanza('https://example.com/shared.git'),
    }
    lc = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {
        'pinned_repo': _src_stanza('https://example.com/pinned.git', version=other_sha),
        'url_changed_repo': _src_stanza('https://example.com/old_url.git'),
        'shared_ref_repo': _src_stanza('https://example.com/shared.git'),
    }}, config=cfg)
    lc.source_repo_resources = {
        'pinned_repo': _make_full_src_cache(other_sha, pkg_name='p_pin', last_update_time=fresh),
        'url_changed_repo': _make_full_src_cache(other_sha, pkg_name='p_url', readme='# stale old url', last_update_time=fresh),
        'shared_ref_repo': _make_full_src_cache(other_sha, pkg_name='p_shared', readme='# stale local', last_update_time=fresh),
    }
    rc = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {
        'pinned_repo': _src_stanza('https://example.com/pinned.git'),
        'url_changed_repo': _src_stanza('https://example.com/new_url.git'),
        'old_repo_name': _src_stanza('https://example.com/renamed.git'),
        'shared_ref_repo': _src_stanza('https://example.com/shared.git'),
    }}, config=cfg)
    rc.source_repo_resources = {
        'pinned_repo': _make_full_src_cache(pinned_sha, pkg_name='p_pin', last_update_time=old),
        'url_changed_repo': _make_full_src_cache(new_sha, pkg_name='p_url', readme='# new url remote', last_update_time=fresh),
        'old_repo_name': _make_full_src_cache(new_sha, pkg_name='p_ren', readme='# renamed remote', last_update_time=fresh),
        'shared_ref_repo': _make_full_src_cache(new_sha, pkg_name='p_shared', readme='# matching remote', last_update_time=old),
    }

    with patch('rosdistro.distribution_cache.Git') as mock_git:
        lc.update_distribution(
            [{'type': 'distribution', 'version': 2, 'repositories': target_repos}],
            known_remote_refs={('https://example.com/shared.git', 'main'): new_sha},
            secondary_caches=[('remote', rc)],
        )
    mock_git.return_value.command.assert_not_called()
    srcs = lc.source_repo_resources
    assert srcs['pinned_repo'].ref() == pinned_sha and srcs['pinned_repo'].last_update_time() == old
    assert srcs['url_changed_repo'].get_package_resources('p_url')['README.md'] == '# new url remote'
    assert srcs['renamed_repo'].get_package_resources('p_ren')['README.md'] == '# renamed remote'
    assert srcs['shared_ref_repo'].get_package_resources('p_shared')['README.md'] == '# matching remote'


def test_merge_failed_source_and_release_rules(tmp_path, monkeypatch):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh_older, fresh_newer = now_utc - datetime.timedelta(minutes=25), now_utc - datetime.timedelta(minutes=5)
    expired = now_utc - datetime.timedelta(hours=3)
    old_sha, new_sha = 'a' * 40, 'b' * 40

    # 1. Source failures
    src_dist = {'type': 'distribution', 'version': 2, 'repositories': {
        'repo_remote_succeeded': _src_stanza('https://example.com/ok.git'),
        'repo_moved_clears_failure': _src_stanza('https://example.com/moved.git'),
        'repo_dead_in_remote': _src_stanza('https://example.com/dead.git'),
        'repo_failed_in_both': _src_stanza('https://example.com/both_dead.git'),
    }}
    cfg = _extended_no_rosdep_config()
    slc = DistributionCache('rolling', distribution_file_data=src_dist, config=cfg)
    src = DistributionCache('rolling', distribution_file_data=src_dist, config=cfg)
    slc.record_source_repo_failure('repo_remote_succeeded', 'https://example.com/ok.git', 'main', error='transient', failed_at=fresh_newer)
    src.source_repo_resources['repo_remote_succeeded'] = _make_full_src_cache(new_sha, pkg_name='p_ok', last_update_time=fresh_older)
    slc.source_repo_resources['repo_moved_clears_failure'] = _make_full_src_cache(old_sha, pkg_name='p_moved', last_update_time=expired)
    src.record_source_repo_failure('repo_moved_clears_failure', 'https://example.com/moved.git', 'main', error='old 500', failed_at=fresh_newer)
    src.record_source_repo_failure('repo_dead_in_remote', 'https://example.com/dead.git', 'main', error='404 Not Found', permanent=True, failed_at=fresh_newer)
    slc.record_source_repo_failure('repo_failed_in_both', 'https://example.com/both_dead.git', 'main', error='older local', failed_at=fresh_older)
    src.record_source_repo_failure('repo_failed_in_both', 'https://example.com/both_dead.git', 'main', error='newer remote', failed_at=fresh_newer)

    _, _, src_idx = _setup_merge_env(tmp_path / 'src_fail', monkeypatch, src_dist, local_cache=slc, remote_cache=src)
    src_calls = []
    with patch('rosdistro.Distribution.default_source_manifest_providers', [lambda r, **kw: (src_calls.append(r.name), _make_full_src_cache(new_sha, pkg_name='p_moved'))[1]]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main' % new_sha}
        merged_s = generate_distribution_caches(src_idx, dist_names=['rolling'], config=cfg)['rolling']
    assert src_calls == ['repo_moved_clears_failure']
    assert 'repo_remote_succeeded' in merged_s.source_repo_resources and 'repo_remote_succeeded' not in merged_s.failed_source_repos
    assert 'repo_moved_clears_failure' in merged_s.source_repo_resources and 'repo_moved_clears_failure' not in merged_s.failed_source_repos
    assert merged_s.failed_source_repos['repo_dead_in_remote']['error'] == '404 Not Found'
    assert merged_s.failed_source_repos['repo_failed_in_both']['error'] == 'newer remote'

    # 2. Release failures (online + offline merge_caches)
    rel_dist = {'type': 'distribution', 'version': 2, 'repositories': {
        'repo_remote_ok': _rel_stanza('pkg_remote_ok', '1.0.0-1', url='https://example.com/ok-release.git'),
        'repo_dead_remote': _rel_stanza('pkg_dead_remote', '1.0.0-1', url='https://example.com/dead-release.git', packages=['pkg_dead_remote', 'pkg_ok_sibling']),
        'repo_failed_both': _rel_stanza('pkg_failed_both', '1.0.0-1', url='https://example.com/both-release.git'),
    }}
    rcfg = CacheConfig({'release_package_resources': {'package.xml': True}, 'source_package_resources': {}, 'source_repo_metadata': {}, 'failure_retry_delta': 3600})
    rlc = DistributionCache('rolling', distribution_file_data=rel_dist, config=rcfg)
    rrc = DistributionCache('rolling', distribution_file_data=rel_dist, config=rcfg)
    rlc.record_release_package_failure('pkg_remote_ok', 'https://example.com/ok-release.git', '1.0.0-1', tag='release/rolling/pkg_remote_ok/1.0.0-1', error='transient', failed_at=fresh_newer)
    rrc.release_resources['pkg_remote_ok'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('pkg_remote_ok', fmt=2)}
    rlc.release_resources['pkg_ok_sibling'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('pkg_ok_sibling', fmt=2)}
    rrc.record_release_package_failure('pkg_dead_remote', 'https://example.com/dead-release.git', '1.0.0-1', tag='release/rolling/pkg_dead_remote/1.0.0-1', error='404 Not Found', permanent=True, failed_at=fresh_newer)
    rlc.record_release_package_failure('pkg_failed_both', 'https://example.com/both-release.git', '1.0.0-1', tag='release/rolling/pkg_failed_both/1.0.0-1', error='older local', failed_at=fresh_older)
    rrc.record_release_package_failure('pkg_failed_both', 'https://example.com/both-release.git', '1.0.0-1', tag='release/rolling/pkg_failed_both/1.0.0-1', error='newer remote', failed_at=fresh_newer)

    _, _, rel_idx = _setup_merge_env(tmp_path / 'rel_fail', monkeypatch, rel_dist, local_cache=rlc, remote_cache=rrc)
    rel_calls = []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda _d, _r, p, fp='package.xml': rel_calls.append(p)]):
        merged_r = generate_distribution_caches(rel_idx, dist_names=['rolling'], config=rcfg, include_source=False, strict=False)['rolling']
    assert rel_calls == []
    for m in (merged_r, DistributionCache.merge_caches(rlc, rrc)):
        assert 'pkg_remote_ok' in m.release_resources and 'pkg_remote_ok' not in m.failed_release_packages
        assert 'pkg_ok_sibling' in m.release_resources and 'pkg_ok_sibling' not in m.failed_release_packages
        assert m.failed_release_packages['pkg_dead_remote']['error'] == '404 Not Found'
        assert m.failed_release_packages['pkg_failed_both']['error'] == 'newer remote'
        validate_cache_data(m.get_data(version=3))


def test_merge_rosdep_resources_apt_pip_url_forms_and_mirror_isolation(tmp_path, monkeypatch):
    rosdep_dir = tmp_path / 'rosdep'
    rosdep_dir.mkdir()
    (rosdep_dir / 'base.yaml').write_text(
        'ace:\n  debian:\n    bookworm: [libace-dev]\n  ubuntu:\n    noble: [libace-dev]\n'
        'py-deps:\n  "*":\n    pip: [pip-local-fresh, pip-remote-fresh, pip-both-stale]\n',
        encoding='utf-8',
    )
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': {}, 'release_platforms': {'debian': ['bookworm'], 'ubuntu': ['noble']}}
    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    fresh_iso, expired_iso = (now_utc - datetime.timedelta(hours=1)).isoformat(), (now_utc - datetime.timedelta(days=3)).isoformat()

    def _rosdep_blob(sources, ubu_ts, deb_ts, pip_ts, ubu_desc, deb_desc, pip_descs):
        return {
            'last_update_time': fresh_iso, 'sources': sources,
            'provider_state': {
                'apt:ubuntu:noble': {'last_update_time': ubu_ts, 'status': 'ok'},
                'apt:debian:bookworm': {'last_update_time': deb_ts, 'status': 'ok'},
                'pip': {k: {'last_update_time': ts, 'status': 'ok'} for k, ts in pip_ts.items()},
            },
            'keys': {
                'ace': {
                    'raw': {'debian': {'bookworm': ['libace-dev']}, 'ubuntu': {'noble': ['libace-dev']}},
                    'resolved': {
                        'debian': {'bookworm': {'apt': {'packages': {'libace-dev': {'description': deb_desc, 'version': '1', 'url': 'u'}}}}},
                        'ubuntu': {'noble': {'apt': {'packages': {'libace-dev': {'description': ubu_desc, 'version': '2', 'url': 'u'}}}}},
                    },
                },
                'py-deps': {
                    'raw': {'*': {'pip': ['pip-local-fresh', 'pip-remote-fresh', 'pip-both-stale']}},
                    'resolved': {'*': {'*': {'pip': {'packages': {k: {'description': d, 'version': '1.0', 'url': 'u'} for k, d in pip_descs.items()}}}}},
                },
            },
        }

    local_cfg = CacheConfig({'rosdep': {'enabled': True, 'sources': ['rosdep/base.yaml'], 'min_update_delta': 86400}})
    remote_cfg = CacheConfig({'rosdep': {'enabled': True, 'sources': ['https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/base.yaml'], 'min_update_delta': 86400}})
    lc = DistributionCache('rolling', distribution_file_data=dist_data, config=local_cfg)
    lc.rosdep_resources = _rosdep_blob(
        [path_to_url(str(rosdep_dir / 'base.yaml'))], fresh_iso, expired_iso,
        {'pip-local-fresh': fresh_iso, 'pip-remote-fresh': expired_iso, 'pip-both-stale': expired_iso},
        'fresh local ubu', 'old local deb',
        {'pip-local-fresh': 'fresh local pip', 'pip-remote-fresh': 'old local pip', 'pip-both-stale': 'old stale pip'},
    )
    rc = DistributionCache('rolling', distribution_file_data=dist_data, config=remote_cfg)
    rc.rosdep_resources = _rosdep_blob(
        ['https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/base.yaml'], expired_iso, fresh_iso,
        {'pip-local-fresh': expired_iso, 'pip-remote-fresh': fresh_iso, 'pip-both-stale': expired_iso},
        'old remote ubu', 'fresh remote deb',
        {'pip-local-fresh': 'old remote pip', 'pip-remote-fresh': 'fresh remote pip', 'pip-both-stale': 'old stale remote'},
    )
    _, _, index_path = _setup_merge_env(tmp_path, monkeypatch, dist_data, local_cache=lc, remote_cache=rc)

    real_urlopen = __import__('urllib.request', fromlist=['urlopen']).urlopen
    http_urls = []

    def fake_urlopen(url, timeout=30):
        if url.startswith('file://'):
            return real_urlopen(url, timeout=timeout)
        http_urls.append(url)
        if url.endswith('/pip-both-stale/json'):
            return io.BytesIO(json.dumps({'info': {'summary': 'live fetched pip', 'version': '3.0'}}).encode())
        raise AssertionError('Unexpected HTTP request: %s' % url)

    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_urlopen):
        merged = generate_distribution_caches(index_path, dist_names=['rolling'], config=local_cfg)['rolling']

    assert http_urls == ['https://pypi.org/pypi/pip-both-stale/json']
    res = merged.rosdep_resources
    assert res['keys']['ace']['resolved']['ubuntu']['noble']['apt']['packages']['libace-dev']['description'] == 'fresh local ubu'
    assert res['keys']['ace']['resolved']['debian']['bookworm']['apt']['packages']['libace-dev']['description'] == 'fresh remote deb'
    pip_pkgs = res['keys']['py-deps']['resolved']['*']['*']['pip']['packages']
    assert (pip_pkgs['pip-local-fresh']['description'], pip_pkgs['pip-remote-fresh']['description'], pip_pkgs['pip-both-stale']['description']) == ('fresh local pip', 'fresh remote pip', 'live fetched pip')
    assert merged._rosdep_merge_candidates is None and pickle.loads(pickle.dumps(merged))._rosdep_merge_candidates is None
    validate_cache_data(merged.get_data(version=3))

    # Apt union across partial local + full remote, and mirror mismatch isolation
    index_obj, df = get_index(path_to_url(index_path)), DistributionFile('rolling', dist_data)
    partial_yaml = 'k1:\n  ubuntu:\n    noble: [pkg-a]\nk2:\n  ubuntu:\n    noble: [pkg-b]\n'
    ts_t1 = format_utc_timestamp(now_utc - datetime.timedelta(minutes=30), strip_microseconds=True)
    ts_t2 = format_utc_timestamp(now_utc - datetime.timedelta(minutes=10), strip_microseconds=True)
    cand_a = ({'last_update_time': ts_t2, 'sources': [], 'provider_state': {'apt:ubuntu:noble': {'last_update_time': ts_t2, 'status': 'ok'}}, 'keys': {'k1': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pkg-a': {'description': 'A new', 'version': '2', 'url': 'u'}}}}}}}}}, {'ubuntu_base_url': 'https://packages.ubuntu.com', 'pypi_base_url': 'https://pypi.org/pypi'})
    cand_b = ({'last_update_time': ts_t1, 'sources': [], 'provider_state': {'apt:ubuntu:noble': {'last_update_time': ts_t1, 'status': 'ok'}}, 'keys': {'k2': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pkg-b': {'description': 'B remote', 'version': '1', 'url': 'u'}}}}}}}}}, {'ubuntu_base_url': 'https://packages.ubuntu.com', 'pypi_base_url': 'https://pypi.org/pypi'})

    union_http = []
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=lambda u, timeout=30: (union_http.append(u), io.BytesIO(partial_yaml.encode()))[1]):
        r_union = build_rosdep_cache(index_obj, {'sources': ['https://example.org/partial.yaml'], 'min_update_delta': 86400}, distribution_file=df, previous_cache=cand_a, extra_previous_caches=[cand_b], now=now_utc)
    assert union_http == ['https://example.org/partial.yaml'] and r_union['provider_state']['apt:ubuntu:noble']['last_update_time'] == ts_t1
    assert r_union['keys']['k1']['resolved']['ubuntu']['noble']['apt']['packages']['pkg-a']['description'] == 'A new'
    assert r_union['keys']['k2']['resolved']['ubuntu']['noble']['apt']['packages']['pkg-b']['description'] == 'B remote'

    mirror_http = []

    def fake_open_mirror(url, timeout=30):
        mirror_http.append(url)
        if url.endswith('partial.yaml'):
            return io.BytesIO(partial_yaml.encode())
        return io.BytesIO(gzip.compress(b'pkg-a (1.0) Live A\npkg-b (1.0) Live B\n'))

    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open_mirror):
        r_mirror = build_rosdep_cache(index_obj, {'sources': ['https://example.org/partial.yaml'], 'min_update_delta': 86400}, distribution_file=df, previous_cache=(cand_b[0], {'ubuntu_base_url': 'https://custom-mirror.example.org'}), now=now_utc)
    assert any('packages.ubuntu.com/noble/allpackages' in u for u in mirror_http)
    assert r_mirror['keys']['k2']['resolved']['ubuntu']['noble']['apt']['packages']['pkg-b']['description'] == 'Live B'


def test_cli_flags_error_recovery_and_same_file_detection(tmp_path, monkeypatch, capsys):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh, expired = now_utc - datetime.timedelta(minutes=5), now_utc - datetime.timedelta(hours=3)
    sha_old, sha_new = 'a' * 40, 'b' * 40
    repos = {'my_repo': {**_rel_stanza('my_pkg', '1.1.0-1'), **_src_stanza('https://example.com/my_repo.git')}}
    old_repos = {'my_repo': {**_rel_stanza('my_pkg', '1.0.0-1'), **_src_stanza('https://example.com/my_repo.git')}}
    cfg = _extended_no_rosdep_config()
    cfg_path = tmp_path / 'cfg.yaml'
    cfg_path.write_text(yaml.safe_dump(cfg.to_dict()), encoding='utf-8')

    lc = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': old_repos}, config=cfg)
    lc.release_resources['my_pkg'] = _rel_entry('my_pkg', '1.0.0-1', '# old local')
    lc.source_repo_resources['my_repo'] = _make_full_src_cache(sha_old, pkg_name='my_pkg', last_update_time=expired)
    rc = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos}, config=cfg)
    rc.release_resources['my_pkg'] = _rel_entry('my_pkg', '1.1.0-1', '# fresh remote')
    rc.source_repo_resources['my_repo'] = _make_full_src_cache(sha_new, pkg_name='my_pkg', last_update_time=fresh)
    local_dir, _, index_path = _setup_merge_env(tmp_path, monkeypatch, {'type': 'distribution', 'version': 2, 'repositories': repos}, local_cache=lc, remote_cache=rc)

    rel_calls, src_calls = [], []
    fake_rel = lambda _d, _r, p, fp='package.xml': (rel_calls.append((p, fp)), pkg_xml(p, '1.1.0', fmt=2) if fp == 'package.xml' else '# live')[1]
    fake_src = lambda repo, **_kw: (src_calls.append(repo.name), _make_full_src_cache(sha_new, pkg_name='my_pkg', readme='# live src'))[1]

    # 1. --ignore-remote
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main' % sha_new}
        assert not build_cache_main([index_path, 'rolling', '--config', str(cfg_path), '--ignore-remote'])
    assert len(rel_calls) == 3 and src_calls == ['my_repo'] and 'via=remote_cache' not in capsys.readouterr().out

    # 2. Corrupt local recovers from remote
    (local_dir / 'rolling-extended-cache.json').unlink(missing_ok=True)
    (local_dir / 'rolling-extended-cache.json.gz').write_bytes(b'corrupt gzip')
    rel_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        assert not build_cache_main([index_path, 'rolling', '--config', str(cfg_path)])
    assert rel_calls == [] and src_calls == []
    mock_git.return_value.command.assert_not_called()
    assert json.loads((local_dir / 'rolling-extended-cache.json').read_text())['repositories']['my_repo']['packages']['my_pkg']['release']['README.md'] == '# fresh remote'

    # 3. Unreachable remote falls back to fresh local
    bad_idx = _write_index(tmp_path, {'rolling': {'distribution': ['rolling/distribution.yaml'], 'extended_distribution_cache': 'https://example.invalid/c.json.gz'}}, filename='bad.yaml')
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache', side_effect=URLError('offline')), \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        assert not build_cache_main([bad_idx, 'rolling', '--config', str(cfg_path)])
    assert rel_calls == [] and src_calls == []

    # 4. Same-file file:// remote skips redundant remote load
    same_idx = _write_index(tmp_path, {'rolling': {'distribution': ['rolling/distribution.yaml'], 'extended_distribution_cache': path_to_url(str(local_dir / 'rolling-extended-cache.json'))}}, filename='same.yaml')
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache') as mock_rget, \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git'):
        assert generate_distribution_caches(same_idx, dist_names=['rolling'], config=cfg, output_dir=str(local_dir))['rolling'].source_repo_resources['my_repo'].ref() == sha_new
    mock_rget.assert_not_called()

    # 5. --preclean ignores both local & remote
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache') as mock_rget, \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        assert not build_cache_main([index_path, 'rolling', '--config', str(cfg_path), '--preclean'])
    mock_rget.assert_not_called()
    assert len(rel_calls) == 3 and src_calls == ['my_repo']

    # 6. --ignore-local uses remote only
    capsys.readouterr()
    write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', lc)
    (local_dir / 'rolling-extended-cache.json').unlink(missing_ok=True)
    rel_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        assert not build_cache_main([index_path, 'rolling', '--config', str(cfg_path), '--ignore-local'])
    assert rel_calls == [] and src_calls == []
    out_il = capsys.readouterr().out
    assert 'via=local_file' not in out_il and '[rolling] [cache:load] rolling via=remote_cache (ok,' in out_il


def test_multi_distro_merge_with_neighbor_pool_and_shared_known_refs(tmp_path, monkeypatch):
    local_dir, remote_dir = tmp_path / 'local', tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh, expired = now_utc - datetime.timedelta(minutes=5), now_utc - datetime.timedelta(hours=3)
    old_sha, new_sha, extra_sha = '1' * 40, '2' * 40, '3' * 40
    repos = {
        'shared_repo': {**_rel_stanza('shared_pkg', '1.0.0-1', dist_name='shared'), **_src_stanza('https://example.com/shared.git')},
        'neighbor_only_repo': {**_rel_stanza('neighbor_pkg', '1.0.0-1', dist_name='shared'), **_src_stanza('https://example.com/neighbor_only.git')},
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = _extended_no_rosdep_config()
    for d in ('distro_a', 'distro_b'):
        (tmp_path / d).mkdir()
        (tmp_path / d / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')

    la = DistributionCache('distro_a', distribution_file_data=dist_data, config=cfg)
    la.release_resources['shared_pkg'] = _rel_entry('shared_pkg', '1.0.0-1', '# shared')
    la.source_repo_resources['shared_repo'] = _make_full_src_cache(old_sha, pkg_name='shared_pkg', last_update_time=expired)
    write_extended_cache_gz(local_dir / 'distro_a-extended-cache.json.gz', la)

    ra = DistributionCache('distro_a', distribution_file_data=dist_data, config=cfg)
    ra.release_resources['neighbor_pkg'] = _rel_entry('neighbor_pkg', '1.0.0-1', '# neighbor')
    ra.source_repo_resources['shared_repo'] = _make_full_src_cache(new_sha, pkg_name='shared_pkg', last_update_time=expired)
    ra.source_repo_resources['neighbor_only_repo'] = _make_full_src_cache(extra_sha, pkg_name='neighbor_pkg', last_update_time=fresh)
    ra_gz = remote_dir / 'distro_a-extended-cache.json.gz'
    write_extended_cache_gz(ra_gz, ra)

    lb = DistributionCache('distro_b', distribution_file_data=dist_data, config=cfg)
    lb.source_repo_resources['shared_repo'] = _make_full_src_cache(old_sha, pkg_name='shared_pkg', last_update_time=fresh)
    write_extended_cache_gz(local_dir / 'distro_b-extended-cache.json.gz', lb)

    rb = DistributionCache('distro_b', distribution_file_data=dist_data, config=cfg)
    rb.source_repo_resources['shared_repo'] = _make_full_src_cache(new_sha, pkg_name='shared_pkg', last_update_time=expired)
    rb_gz = remote_dir / 'distro_b-extended-cache.json.gz'
    write_extended_cache_gz(rb_gz, rb)

    index_path = _write_index(tmp_path, {
        'distro_a': {'distribution': ['distro_a/distribution.yaml'], 'extended_distribution_cache': path_to_url(str(ra_gz))},
        'distro_b': {'distribution': ['distro_b/distribution.yaml'], 'extended_distribution_cache': path_to_url(str(rb_gz))},
    })
    ls_calls, rel_calls, src_calls = [], [], []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda *a: rel_calls.append(a)]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: src_calls.append(a)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = lambda *args, **_kw: (ls_calls.append(args), {'returncode': 0, 'output': '%s\trefs/heads/main' % new_sha})[1]
        caches = generate_distribution_caches(index_path, dist_names=['distro_a', 'distro_b'], config=cfg, output_dir=str(local_dir))
    assert rel_calls == [] and src_calls == [] and ls_calls == [('ls-remote', 'https://example.com/shared.git', 'main')]
    assert caches['distro_a'].source_repo_resources['shared_repo'].ref() == new_sha
    assert caches['distro_b'].source_repo_resources['shared_repo'].ref() == new_sha
    assert caches['distro_b'].source_repo_resources['neighbor_only_repo'].ref() == extra_sha
    assert caches['distro_b'].release_resources['neighbor_pkg']['README.md'] == '# neighbor'


def test_direct_update_distribution_secondary_config_projection_and_non_mutation():
    fresh = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
    long_doc = '\n'.join('Line %d' % i for i in range(1, 81))
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': {'my_repo': {**_rel_stanza('my_pkg', '1.0.0-1'), **_src_stanza('https://example.com/my_repo.git')}}}
    subset_cfg = CacheConfig({
        'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 20}},
        'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 20}},
        'source_repo_metadata': {'stars': True},
    })
    lc = DistributionCache('rolling', distribution_file_data=dist_data, config=subset_cfg, generated_at='2026-12-01T00:00:00Z')
    rc = DistributionCache('rolling', distribution_file_data=dist_data, config=_extended_no_rosdep_config(), generated_at='2026-12-01T00:00:00Z')
    rc.release_resources['my_pkg'] = _rel_entry('my_pkg', '1.0.0-1', long_doc, 'should be stripped')
    rc.source_repo_resources['my_repo'] = _make_full_src_cache('a' * 40, pkg_name='my_pkg', readme=long_doc, stars=77, last_update_time=fresh)
    remote_snapshot = copy.deepcopy(rc.get_data(version=3))

    lc.update_distribution([dist_data], secondary_caches=[rc])
    assert rc.get_data(version=3) == remote_snapshot
    assert 'CHANGELOG.rst' not in lc.release_resources['my_pkg']
    assert len(lc.release_resources['my_pkg']['README.md'].splitlines()) == 20
    assert lc.release_resources['my_pkg']['_truncation'] == {'README.md': {'kept_lines': 20, 'total_lines': 80}}
    src = lc.source_repo_resources['my_repo']
    assert src.get_metadata('stars') == 77 and '_description' not in src._data
    assert len(src.get_package_resources('my_pkg')['README.md'].splitlines()) == 20
    assert src.get_resource_truncation('my_pkg', 'README.md') == {'kept_lines': 20, 'total_lines': 80}


def test_cache_only_merges_local_and_remote_without_any_upstream_queries(tmp_path, monkeypatch, capsys):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    t_5h, t_3h, t_2h, t_1h = (now_utc - datetime.timedelta(hours=h) for h in (5, 3, 2, 1))
    sha_l_old, sha_l_new, sha_r_old, sha_r_new, sha_ok, sha_jazzy = ('1' * 40, '2' * 40, '3' * 40, '4' * 40, '5' * 40, '6' * 40)

    remote_dist = {
        'type': 'distribution', 'version': 2, 'release_platforms': {'ubuntu': ['noble'], 'debian': ['bookworm']},
        'repositories': {
            'pkg_merged': _rel_stanza('pkg_merged', '1.0.0-1'),
            'pkg_local_only': _rel_stanza('pkg_local_only', '1.0.0-1'),
            'pkg_remote_only': _rel_stanza('pkg_remote_only', '1.0.0-1'),
            'pkg_missing': _rel_stanza('pkg_missing', '1.0.0-1'),
            'repo_local_newer': _src_stanza('https://github.com/org/local_newer.git', 'rolling'),
            'repo_remote_newer': _src_stanza('https://github.com/org/remote_newer.git', 'rolling'),
            'repo_missing': _src_stanza('https://github.com/org/missing.git', 'rolling'),
            'repo_fail_vs_ok': _src_stanza('https://github.com/org/fail_vs_ok.git', 'rolling'),
            'repo_fail_both': _src_stanza('https://github.com/org/fail_both.git', 'rolling'),
            'repo_branch_changed': _src_stanza('https://github.com/org/branch_changed.git', 'rolling'),
        },
    }
    local_dist = copy.deepcopy(remote_dist)
    local_dist['repositories']['repo_branch_changed']['source']['version'] = 'jazzy'
    cfg = CacheConfig.extended()
    trunc_readme, trunc_meta = truncate_doc_with_metadata('\n'.join('L%d' % i for i in range(60)), 10)

    lc = DistributionCache('rolling', distribution_file_data=local_dist, config=cfg)
    lc.release_resources = {
        'pkg_merged': {'version': '1.0.0-1', 'package.xml': pkg_xml('pkg_merged', fmt=2)},
        'pkg_local_only': _rel_entry('pkg_local_only', '1.0.0-1', '# local only'),
    }
    lc.source_repo_resources = {
        'repo_local_newer': _make_full_src_cache(sha_l_new, pkg_name='p_ln', last_update_time=t_2h),
        'repo_remote_newer': _make_full_src_cache(sha_l_old, pkg_name='p_rn', last_update_time=t_5h),
        'repo_branch_changed': _make_full_src_cache(sha_jazzy, pkg_name='p_bc', last_update_time=t_2h),
    }
    lc.failed_source_repos = {
        'repo_fail_vs_ok': {'url': 'https://github.com/org/fail_vs_ok.git', 'version': 'rolling', 'failed_at': t_2h.isoformat(), 'error': 'transient'},
        'repo_fail_both': {'url': 'https://github.com/org/fail_both.git', 'version': 'rolling', 'failed_at': t_2h.isoformat(), 'error': 'newer failure in local'},
    }
    lc.rosdep_resources = {
        'last_update_time': t_3h.isoformat(), 'sources': ['rosdep/base.yaml'],
        'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_1h.isoformat()}, 'apt:debian:bookworm': {'status': 'ok', 'last_update_time': t_3h.isoformat()}, 'pip': {'numpy': {'status': 'ok', 'last_update_time': t_5h.isoformat()}}},
        'keys': {
            'foo-apt': {'raw': {'ubuntu': ['libfoo-dev'], 'debian': ['libfoo-dev']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libfoo-dev': {'version': '2.0-local-newer'}}}}}, 'debian': {'bookworm': {'apt': {'packages': {'libfoo-dev': {'version': '1.5-local-ok'}}}}}}},
            'python3-numpy': {'raw': {'ubuntu': {'pip': {'packages': ['numpy']}}}, 'resolved': {'ubuntu': {'*': {'pip': {'packages': {'numpy': {'version': '1.24.0'}}}}}}},
        },
    }

    rc = DistributionCache('rolling', distribution_file_data=remote_dist, config=cfg)
    rm_entry = {'version': '1.0.0-1', 'README.md': trunc_readme, 'CHANGELOG.rst': '1.0.0\n* remote'}
    set_truncation_entry(rm_entry, 'README.md', trunc_meta)
    rc.release_resources = {'pkg_merged': rm_entry, 'pkg_remote_only': _rel_entry('pkg_remote_only', '1.0.0-1', '# remote only')}
    rc.source_repo_resources = {
        'repo_local_newer': _make_full_src_cache(sha_r_old, pkg_name='p_ln', last_update_time=t_5h),
        'repo_remote_newer': _make_full_src_cache(sha_r_new, pkg_name='p_rn', last_update_time=t_1h),
        'repo_fail_vs_ok': _make_full_src_cache(sha_ok, pkg_name='p_ok', last_update_time=t_3h),
    }
    rc.failed_source_repos = {'repo_fail_both': {'url': 'https://github.com/org/fail_both.git', 'version': 'rolling', 'failed_at': t_5h.isoformat(), 'error': 'older remote'}}
    rc.rosdep_resources = {
        'last_update_time': t_2h.isoformat(), 'sources': ['https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/base.yaml'],
        'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_5h.isoformat()}, 'apt:debian:bookworm': {'status': 'error', 'last_update_time': t_1h.isoformat(), 'error': '503'}, 'pip': {'numpy': {'status': 'ok', 'last_update_time': t_1h.isoformat()}}},
        'keys': {
            'foo-apt': {'raw': {'ubuntu': ['libfoo-dev'], 'debian': ['libfoo-dev']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libfoo-dev': {'version': '1.0-remote-old'}}}}}, 'debian': {'bookworm': {'apt': {'packages': {'libfoo-dev': {}}}}}}},
            'python3-numpy': {'raw': {'ubuntu': {'pip': {'packages': ['numpy']}}}, 'resolved': {'ubuntu': {'*': {'pip': {'packages': {'numpy': {'version': '2.1.0'}}}}}}},
        },
    }
    local_dir, _, index_path = _setup_merge_env(
        tmp_path, monkeypatch, None, local_cache=lc, remote_cache=rc,
        dist_url='https://example.invalid/rolling/distribution.yaml',
        extra_index={'distribution_type': 'ros2', 'distribution_status': 'rolling', 'python_version': 3},
    )

    with patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('no dist')), \
            patch('rosdistro.Distribution.default_manifest_providers', [lambda *a: (_ for _ in ()).throw(AssertionError('no rel'))]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: (_ for _ in ()).throw(AssertionError('no src'))]), \
            patch('rosdistro.distribution_cache.Git') as mock_git, \
            patch('rosdistro.manifest_provider.github.resolve_github_remote_refs', side_effect=AssertionError('no gql')), \
            patch('rosdistro.rosdep_cache.build_rosdep_cache', side_effect=AssertionError('no rosdep')):
        merged = generate_distribution_caches(index_path, dist_names=['rolling'], config='extended', min_update_delta=0, cache_only=True, output_dir=str(local_dir))['rolling']
        dist, _ = _get_cached_distribution(get_index(path_to_url(index_path)), 'rolling', cache_dir=str(local_dir), cache_only=True)
        assert not dist._has_lazy_release_providers() and dist.get_release_package_xml('pkg_missing') is None

    mock_git.return_value.command.assert_not_called()
    assert merged.release_resources['pkg_merged']['package.xml'] == pkg_xml('pkg_merged', fmt=2)
    assert merged.release_resources['pkg_merged']['README.md'] == trunc_readme and merged.release_resources['pkg_merged']['_truncation'] == {'README.md': trunc_meta}
    assert merged.release_resources['pkg_local_only']['README.md'] == '# local only'
    assert merged.release_resources['pkg_remote_only']['README.md'] == '# remote only'
    assert 'pkg_missing' not in merged.release_resources
    assert merged.source_repo_resources['repo_local_newer'].ref() == sha_l_new
    assert merged.source_repo_resources['repo_remote_newer'].ref() == sha_r_new
    assert merged.source_repo_resources['repo_fail_vs_ok'].ref() == sha_ok and 'repo_fail_vs_ok' not in merged.failed_source_repos
    assert merged.failed_source_repos['repo_fail_both']['error'] == 'newer failure in local'
    assert 'repo_missing' not in merged.source_repo_resources and 'repo_branch_changed' not in merged.source_repo_resources
    assert merged.rosdep_resources['keys']['foo-apt']['resolved']['ubuntu']['noble']['apt']['packages']['libfoo-dev']['version'] == '2.0-local-newer'
    assert merged.rosdep_resources['keys']['foo-apt']['resolved']['debian']['bookworm']['apt']['packages']['libfoo-dev']['version'] == '1.5-local-ok'
    assert merged.rosdep_resources['keys']['python3-numpy']['resolved']['ubuntu']['*']['pip']['packages']['numpy']['version'] == '2.1.0'
    assert (merged.distribution_type, merged.distribution_status, merged.python_version) == ('ros2', 'rolling', 3)
    validate_cache_data(json.loads((local_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8')))
    out = capsys.readouterr().out
    assert 'Load cache for "rolling" (cache-only)' in out and 'merged cache in cache-only mode' in out


def test_cache_only_single_source_config_preservation_mixed_v2_v3_and_errors(tmp_path, monkeypatch, capsys):
    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
    sha_remote = 'a' * 40
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': {'my_repo': {**_rel_stanza('my_pkg', '1.0.0-1'), **_src_stanza('https://example.com/my_repo.git')}}}
    older_cfg = CacheConfig({'release_package_resources': {'package.xml': True}, 'source_package_resources': {'package.xml': True}, 'source_repo_metadata': {'stars': True}, 'rosdep': False})
    rc = DistributionCache('rolling', distribution_file_data=dist_data, config=older_cfg)
    rc.release_resources['my_pkg'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('my_pkg', fmt=2)}
    src_entry = SourceRepositoryCache.from_ref(sha_remote)
    src_entry.set_metadata('stars', 42)
    src_entry.add('my_pkg', 'my_pkg', pkg_xml('my_pkg', fmt=2), 'package.xml')
    src_entry.set_last_update_time(expired)
    rc.source_repo_resources['my_repo'] = src_entry
    local_dir, _, index_path = _setup_merge_env(tmp_path / 'single', monkeypatch, None, remote_cache=rc, dist_url='https://example.invalid/rolling/distribution.yaml')

    # 1. Cold remote pull via CLI --cache-only without --extended still writes extended cache & preserves older config
    with patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('no dist')), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        assert not build_cache_main([index_path, 'rolling', '--cache-only'])
    mock_git.return_value.command.assert_not_called()
    assert (local_dir / 'rolling-extended-cache.json.gz').exists() and (local_dir / 'rolling-cache.yaml.gz').exists()

    # 2. Local-only --no-crawl --ignore-remote + passing config='extended' preserves older config without wiping source
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache', side_effect=AssertionError('no remote')), \
            patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('no dist')), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        assert not build_cache_main([index_path, 'rolling', '--no-crawl', '--ignore-remote'])
        preserved = generate_distribution_caches(index_path, dist_names=['rolling'], config='extended', cache_only=True, ignore_remote=True, output_dir=str(local_dir))['rolling']
    assert preserved.source_repo_resources['my_repo'].get_metadata('stars') == 42
    assert preserved.is_source_resource_crawled('package.xml', pkg_name='my_pkg') is True
    assert preserved.is_source_resource_crawled('README.md', pkg_name='my_pkg') is False
    dist, _ = _get_cached_distribution(get_index(path_to_url(index_path)), 'rolling', cache_dir=str(local_dir), cache_only=True, ignore_remote=True)
    with pytest.raises(ResourceNotCrawledError):
        dist.get_source_resource('my_pkg', 'README.md', require_crawled=True)

    # 3. Mixed v2/v3 both directions + contradictory flag errors + missing distro error
    mix_dir = tmp_path / 'mix'
    mix_dist = {'type': 'distribution', 'version': 2, 'repositories': {'pkg_a': _rel_stanza('pkg_a', '1.0.0-1'), 'pkg_b': {**_rel_stanza('pkg_b', '1.0.0-1'), **_src_stanza('https://example.com/pkg_b.git')}}}
    v2 = DistributionCache('rolling', distribution_file_data=mix_dist, config=CacheConfig.minimal())
    v2.release_resources['pkg_a'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('pkg_a', fmt=2)}
    v3 = DistributionCache('rolling', distribution_file_data=mix_dist, config=_extended_no_rosdep_config())
    v3.release_resources['pkg_b'] = _rel_entry('pkg_b', '1.0.0-1', '# pkg_b')
    v3.source_repo_resources['pkg_b'] = _make_full_src_cache('c' * 40, pkg_name='pkg_b', last_update_time=datetime.datetime.now(datetime.timezone.utc))

    m_local, m_remote_gz, _ = _setup_merge_env(mix_dir, monkeypatch, None, remote_cache=v3, dist_url='https://example.invalid/r.yaml')
    write_legacy_cache_gz(m_local / 'rolling-cache.yaml.gz', v2)
    mix_idx = _write_index(mix_dir, {
        'rolling': {'distribution': ['https://example.invalid/r.yaml'], 'extended_distribution_cache': path_to_url(str(m_remote_gz))},
        'missing_distro': {'distribution': ['https://example.invalid/m.yaml']},
    })
    c_mix = generate_distribution_caches(mix_idx, dist_names=['rolling'], cache_only=True, output_dir=str(m_local))['rolling']
    assert c_mix.release_resources['pkg_a']['package.xml'] == pkg_xml('pkg_a', fmt=2) and c_mix.source_repo_resources['pkg_b'].ref() == 'c' * 40

    rv2_dir = mix_dir / 'remote_v2'
    rv2_dir.mkdir()
    rv2_gz = rv2_dir / 'rolling-cache.yaml.gz'
    write_legacy_cache_gz(rv2_gz, v2)
    write_extended_cache_gz(m_local / 'rolling-extended-cache.json.gz', v3)
    (m_local / 'rolling-extended-cache.json').unlink(missing_ok=True)
    rev_idx = _write_index(mix_dir, {'rolling': {'distribution': ['https://example.invalid/r.yaml'], 'distribution_cache': path_to_url(str(rv2_gz))}}, filename='rev.yaml')
    c_rev = generate_distribution_caches(rev_idx, dist_names=['rolling'], cache_only=True, output_dir=str(m_local))['rolling']
    assert c_rev.release_resources['pkg_a']['package.xml'] == pkg_xml('pkg_a', fmt=2) and c_rev.source_repo_resources['pkg_b'].ref() == 'c' * 40

    with pytest.raises(ValueError, match='Cannot combine preclean and cache_only'):
        generate_distribution_caches(mix_idx, dist_names=['rolling'], preclean=True, cache_only=True)
    assert build_cache_main([mix_idx, 'rolling', '--preclean', '--cache-only']) == 1
    assert 'Cannot combine preclean and cache_only' in capsys.readouterr().err
    with pytest.raises(ValueError, match='Cannot combine ignore_local, ignore_remote, and cache_only'):
        generate_distribution_caches(mix_idx, dist_names=['rolling'], ignore_local=True, ignore_remote=True, cache_only=True)
    assert build_cache_main([mix_idx, 'rolling', '--ignore-local', '--ignore-remote', '--cache-only']) == 1

    out_dir = mix_dir / 'out'
    out_dir.mkdir()
    with pytest.raises(RuntimeError, match='No local or remote cache available for "missing_distro"'):
        generate_distribution_caches(mix_idx, dist_names=['rolling', 'missing_distro'], cache_only=True, output_dir=str(out_dir))
    assert (out_dir / 'rolling-extended-cache.json.gz').exists() and not (out_dir / 'missing_distro-cache.yaml').exists()
    assert build_cache_main([mix_idx, 'missing_distro', '--cache-only']) == 1
    assert 'No local or remote cache available for "missing_distro"' in capsys.readouterr().err


def test_merge_caches_and_merge_rosdep_offline_non_mutation_and_mirror_isolation():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    t_old, t_new = (now_utc - datetime.timedelta(hours=4)).isoformat(), (now_utc - datetime.timedelta(hours=1)).isoformat()
    dist_data = {'type': 'distribution', 'version': 2, 'release_platforms': {'ubuntu': ['noble']}, 'repositories': {'my_repo': _src_stanza('https://example.com/my_repo.git')}}
    dist_file, cfg = DistributionFile('rolling', dist_data), _extended_no_rosdep_config()

    lc = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg, generated_at='2026-12-01T00:00:00Z')
    lc.source_repo_resources['my_repo'] = _make_full_src_cache('d' * 40, pkg_name='my_pkg', last_update_time=now_utc - datetime.timedelta(hours=4))
    rc = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg, generated_at='2026-12-01T00:00:00Z')
    rc.source_repo_resources['my_repo'] = _make_full_src_cache('e' * 40, pkg_name='my_pkg', last_update_time=now_utc - datetime.timedelta(hours=1))
    local_snap, remote_snap = copy.deepcopy(lc.get_data(version=3)), copy.deepcopy(rc.get_data(version=3))

    assert DistributionCache.merge_caches(lc, rc).source_repo_resources['my_repo'].ref() == 'e' * 40
    assert lc.get_data(version=3) == local_snap and rc.get_data(version=3) == remote_snap
    assert DistributionCache.merge_caches(None, None) is None
    assert DistributionCache.merge_caches(lc, None) is not lc and DistributionCache.merge_caches(None, rc) is not rc

    primary_rosdep = {
        'last_update_time': t_new, 'sources': ['rosdep/base.yaml'],
        'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_old}, 'pip': {'numpy': {'status': 'ok', 'last_update_time': t_old}}},
        'keys': {'k1': {'raw': {'ubuntu': ['libk1']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libk1': {'version': '1.0-mirror-a'}}}}, '*': {'pip': {'packages': {'numpy': {'version': '1.0-pypi-a'}}}}}}}},
    }
    secondary_rosdep = {
        'last_update_time': t_old, 'sources': ['rosdep/base.yaml'],
        'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_new}, 'pip': {'numpy': {'status': 'ok', 'last_update_time': t_new}}},
        'keys': {
            'k1': {'raw': {'ubuntu': ['libk1']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libk1': {'version': '9.9-mirror-b'}}}}, '*': {'pip': {'packages': {'numpy': {'version': '9.9-pypi-b'}}}}}}},
            'k2_extra': {'raw': {'ubuntu': ['libk2']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libk2': {'version': '2.0'}}}}}}},
        },
    }
    m_iso = merge_rosdep_caches_offline(
        primary_rosdep, secondary_rosdep, distribution_file=dist_file,
        primary_config={'limit': 1, 'ubuntu_base_url': 'http://mirror-a.example/ubuntu', 'pypi_base_url': 'https://pypi-a.example/pypi'},
        secondary_config={'limit': None, 'ubuntu_base_url': 'http://mirror-b.example/ubuntu', 'pypi_base_url': 'https://pypi-b.example/pypi'},
    )
    assert m_iso['keys']['k1']['resolved']['ubuntu']['noble']['apt']['packages']['libk1']['version'] == '1.0-mirror-a'
    assert m_iso['keys']['k1']['resolved']['ubuntu']['*']['pip']['packages']['numpy']['version'] == '1.0-pypi-a'
    assert 'k2_extra' in m_iso['keys']

    m_compat = merge_rosdep_caches_offline(primary_rosdep, secondary_rosdep, distribution_file=dist_file, primary_config={'limit': None}, secondary_config={'limit': None})
    assert m_compat['keys']['k1']['resolved']['ubuntu']['noble']['apt']['packages']['libk1']['version'] == '9.9-mirror-b'
    assert m_compat['keys']['k1']['resolved']['ubuntu']['*']['pip']['packages']['numpy']['version'] == '9.9-pypi-b'
    assert 'k2_extra' not in m_compat['keys']


def test_merge_caches_generated_at_and_config_reconciliation():
    t1, t2, t3 = '2026-12-10T10:00:00Z', '2026-12-10T12:00:00Z', '2026-12-10T14:00:00Z'
    c_old = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {'a': _rel_stanza('a', '1.0.0-1'), 'b': _rel_stanza('b', '1.0.0-1')}}, generated_at=t1)
    c_old.failed_release_packages['a'] = {'url': 'u', 'version': '1.0.0-1', 'failed_at': t1, 'permanent': False}
    c_new = DistributionCache('rolling', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {'a': _rel_stanza('a', '1.0.0-1')}}, generated_at=t2)
    m_rel = DistributionCache.merge_caches(c_old, c_new)
    assert set(m_rel.distribution_file.repositories) == {'a'} and m_rel.generated_at == t2
    dist = {'type': 'distribution', 'version': 2, 'repositories': {'ra': {**_rel_stanza('pa', '1.0.0-1'), **_src_stanza('https://example.com/a.git')}, 'rb': {**_rel_stanza('pb', '1.0.0-1'), **_src_stanza('https://example.com/b.git')}}}
    long_doc = '\n'.join('L%d' % i for i in range(40))
    c_ext = DistributionCache('rolling', distribution_file_data=dist, config=dict(CacheConfig.extended().to_dict(), rosdep={'enabled': True, 'limit': None}), generated_at=t1)
    c_ext.release_resources['pa'] = _rel_entry('pa', '1.0.0-1', long_doc)
    c_ext.source_repo_resources['ra'] = _make_full_src_cache('a' * 40, pkg_name='pa', readme=long_doc, stars=9, last_update_time=t1)
    c_ext.rosdep_resources = {'last_update_time': t2, 'sources': [], 'keys': {}}
    c_nar = DistributionCache('rolling', distribution_file_data=dist, config={
        'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 10}},
        'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 10}},
        'source_repo_metadata': {}, 'rosdep': {'enabled': True, 'limit': 1}}, generated_at=t3)
    c_nar.rosdep_resources = {'last_update_time': t1, 'sources': [], 'keys': {}}
    m_nar = DistributionCache.merge_caches(c_nar, c_ext)
    assert len(m_nar.release_resources['pa']['README.md'].splitlines()) == 10 and m_nar.config['rosdep']['limit'] is None
    ra_p = m_nar.source_repo_resources['ra']
    assert len(ra_p.get_package_resources('pa')['README.md'].splitlines()) == 10 and 'stars' not in ra_p.get_all_metadata() and 'launch_summaries' not in ra_p.get_package_resources('pa')
    c_ext_base = DistributionCache('rolling', distribution_file_data=dist, config=CacheConfig.extended(), generated_at=t3)
    for other_cfg in (CacheConfig.from_input(None, include_source=True), CacheConfig.extended()):
        c_inc = DistributionCache('rolling', distribution_file_data=dist, config=other_cfg, generated_at=t1)
        rc_inc = SourceRepositoryCache.from_ref('b' * 40)
        rc_inc.add('pb', 'pb', pkg_xml('pb'), 'package.xml', increment_update_time=False)
        c_inc.source_repo_resources['rb'] = rc_inc
        m_ext = DistributionCache.merge_caches(c_ext_base, c_inc)
        assert 'rb' not in m_ext.source_repo_resources and not m_ext.is_source_resource_crawled('msg_definitions', pkg_name='pb') and not m_ext.is_source_metadata_crawled('stars', repo_name='rb')
