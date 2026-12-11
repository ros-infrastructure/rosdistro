import copy
import datetime
import gzip
import io
import json
import os
import pickle
from unittest.mock import patch
from urllib.error import URLError

from jsonschema import Draft202012Validator
import pytest
import yaml

from rosdistro import (
    CacheConfig,
    DistributionCache,
    ResourceNotCrawledError,
    compress_gzip,
    get_index,
)
from rosdistro.cli.rosdistro_build_cache import main as build_cache_main
from rosdistro.distribution_cache_generator import (
    _get_cached_distribution,
    generate_distribution_caches,
)
from rosdistro.distribution_file import DistributionFile
from rosdistro.manifest_provider.sanitize import (
    set_truncation_entry,
    truncate_doc_with_metadata,
)
from rosdistro.rosdep_cache import (
    build_rosdep_cache,
    merge_rosdep_caches_offline,
)
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url


SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'src', 'rosdistro', 'rosdistro_cache_3.schema.json',
)


def _load_validator():
    with open(SCHEMA_PATH, 'r', encoding='utf-8') as f:
        return Draft202012Validator(json.load(f))


def _pkg_xml(name, version='1.0.0'):
    return (
        '<?xml version="1.0"?>'
        '<package format="2">'
        '<name>%s</name>'
        '<version>%s</version>'
        '<description>%s description</description>'
        '<maintainer email="dev@example.com">Dev</maintainer>'
        '<license>BSD</license>'
        '</package>'
        % (name, version, name)
    )


def _make_source_repo_cache(
    ref,
    pkg_name='pkg_a',
    pkg_version='1.0.0',
    readme='# README',
    changelog='1.0.0\n* init',
    stars=10,
    last_update_time=None,
):
    rc = SourceRepositoryCache.from_ref(ref)
    rc.set_stars(stars)
    rc.set_description('%s repo' % pkg_name)
    rc.set_tags(['ros2'])
    rc.set_last_commit_time('2026-04-01T12:00:00Z')
    rc.set_contributing('# Contributing')
    rc.set_readme('# Root README')
    rc.add(pkg_name, pkg_name, _pkg_xml(pkg_name, pkg_version), 'package.xml')
    rc.add(pkg_name, pkg_name, readme, 'README.md')
    rc.add(pkg_name, pkg_name, changelog, 'CHANGELOG.rst')
    rc.add(pkg_name, pkg_name, [], 'launch_files')
    rc.add(pkg_name, pkg_name, [], 'msg_files')
    rc.add(pkg_name, pkg_name, [], 'srv_files')
    rc.add(pkg_name, pkg_name, [], 'action_files')
    rc.add(pkg_name, pkg_name, {}, 'msg_definitions')
    rc.add(pkg_name, pkg_name, {}, 'srv_definitions')
    rc.add(pkg_name, pkg_name, {}, 'action_definitions')
    rc.add(pkg_name, pkg_name, {}, 'plugin_definitions')
    rc.add(pkg_name, pkg_name, {}, 'launch_summaries')
    if last_update_time is not None:
        rc.set_last_update_time(last_update_time)
    return rc


def _write_extended_cache_gz(path, cache):
    raw = json.dumps(
        cache.get_data(version=3),
        separators=(',', ':'),
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    ).encode('utf-8')
    path.write_bytes(compress_gzip(raw))


def _write_legacy_cache_gz(path, cache, include_source=False):
    raw = yaml.safe_dump(cache.get_legacy_data(include_source=include_source)).encode('utf-8')
    with gzip.open(path, 'wb') as f:
        f.write(raw)


def _write_index(tmp_path, dist_entries, filename='index-v4.yaml'):
    index_path = tmp_path / filename
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': dist_entries,
    }), encoding='utf-8')
    return str(index_path)


def _rel_stanza(pkg_name, version, dist_name='rolling', url=None):
    return {
        'release': {
            'packages': [pkg_name],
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


def test_merge_release_resources_local_remote_and_both_outdated(tmp_path, monkeypatch, capsys):
    validator = _load_validator()
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    target_repos = {
        'repo_remote_fresh': _rel_stanza('pkg_remote_fresh', '1.1.0-1'),
        'repo_local_fresh': _rel_stanza('pkg_local_fresh', '2.0.0-1'),
        'repo_both_stale': _rel_stanza('pkg_both_stale', '3.0.0-1'),
        'repo_new_in_remote': _rel_stanza('pkg_new_in_remote', '1.0.0-1'),
    }
    local_old_repos = {
        'repo_remote_fresh': _rel_stanza('pkg_remote_fresh', '1.0.0-1'),
        'repo_local_fresh': _rel_stanza('pkg_local_fresh', '2.0.0-1'),
        'repo_both_stale': _rel_stanza('pkg_both_stale', '1.0.0-1'),
    }
    remote_old_repos = {
        'repo_remote_fresh': _rel_stanza('pkg_remote_fresh', '1.1.0-1'),
        'repo_local_fresh': _rel_stanza('pkg_local_fresh', '1.9.0-1'),
        'repo_both_stale': _rel_stanza('pkg_both_stale', '2.0.0-1'),
        'repo_new_in_remote': _rel_stanza('pkg_new_in_remote', '1.0.0-1'),
    }

    cfg = _extended_no_rosdep_config()
    local_cache = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': local_old_repos},
        config=cfg,
    )
    local_cache.release_resources['pkg_remote_fresh'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_remote_fresh', '1.0.0'),
        'README.md': '# old local', 'CHANGELOG.rst': None,
    }
    local_cache.release_resources['pkg_local_fresh'] = {
        'version': '2.0.0-1', 'package.xml': _pkg_xml('pkg_local_fresh', '2.0.0'),
        'README.md': '# fresh local README', 'CHANGELOG.rst': 'local changelog',
    }
    local_cache.release_resources['pkg_both_stale'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_both_stale', '1.0.0'),
        'README.md': '# old local', 'CHANGELOG.rst': None,
    }
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)

    remote_cache = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': remote_old_repos},
        config=cfg,
    )
    remote_cache.release_resources['pkg_remote_fresh'] = {
        'version': '1.1.0-1', 'package.xml': _pkg_xml('pkg_remote_fresh', '1.1.0'),
        'README.md': '# fresh remote README', 'CHANGELOG.rst': None,
    }
    remote_cache.release_resources['pkg_local_fresh'] = {
        'version': '1.9.0-1', 'package.xml': _pkg_xml('pkg_local_fresh', '1.9.0'),
        'README.md': '# old remote', 'CHANGELOG.rst': None,
    }
    remote_cache.release_resources['pkg_both_stale'] = {
        'version': '2.0.0-1', 'package.xml': _pkg_xml('pkg_both_stale', '2.0.0'),
        'README.md': '# old remote', 'CHANGELOG.rst': None,
    }
    remote_cache.release_resources['pkg_new_in_remote'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_new_in_remote', '1.0.0'),
        'README.md': '# new remote README', 'CHANGELOG.rst': 'remote changelog',
    }
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2, 'repositories': target_repos,
    }), encoding='utf-8')
    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
            'distribution_type': 'ros2',
            'distribution_status': 'rolling',
            'python_version': 3,
        },
    })

    rel_calls = []

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        rel_calls.append((pkg_name, filepath))
        if filepath == 'package.xml':
            return _pkg_xml(pkg_name, '3.0.0')
        return '# fetched %s %s' % (pkg_name, filepath)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=cfg, output_dir=str(local_dir)
        )

    # Only pkg_both_stale was out of date in both caches!
    assert {pkg for pkg, _ in rel_calls} == {'pkg_both_stale'}
    merged = caches['rolling']
    assert merged.release_resources['pkg_remote_fresh']['README.md'] == '# fresh remote README'
    assert merged.release_resources['pkg_remote_fresh']['CHANGELOG.rst'] is None
    assert merged.release_resources['pkg_local_fresh']['README.md'] == '# fresh local README'
    assert merged.release_resources['pkg_new_in_remote']['README.md'] == '# new remote README'
    assert '<version>3.0.0</version>' in merged.release_resources['pkg_both_stale']['package.xml']

    out = capsys.readouterr().out
    assert '[rolling] [cache:load] rolling via=local_file (ok,' in out
    assert '[rolling] [cache:load] rolling via=remote_cache (ok,' in out
    assert 'local=1, remote=2, merged=0' in out

    validator.validate(merged.get_data(version=3))


def test_merge_release_per_resource_v2_v3_truncation_and_max_lines(tmp_path, monkeypatch):
    validator = _load_validator()
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    long_doc = '\n'.join('Line %d' % i for i in range(1, 161))
    trunc_100, meta_100 = truncate_doc_with_metadata(long_doc, 100)
    trunc_50, meta_50 = truncate_doc_with_metadata(long_doc, 50)

    repos = {
        'repo_a': _rel_stanza('pkg_a', '1.0.0-1'),
        'repo_b': _rel_stanza('pkg_b', '2.0.0-1'),
    }
    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2, 'repositories': repos,
    }), encoding='utf-8')

    # Case 1: Local is legacy Format 2 (package.xml only); remote is Format 3 extended
    local_v2 = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=CacheConfig.minimal(),
    )
    local_v2.release_resources['pkg_a'] = {'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_a', '1.0.0')}
    local_v2.release_resources['pkg_b'] = {'version': '2.0.0-1', 'package.xml': _pkg_xml('pkg_b', '2.0.0')}
    _write_legacy_cache_gz(local_dir / 'rolling-cache.yaml.gz', local_v2)

    remote_repos = {
        'repo_a': _rel_stanza('pkg_a', '1.0.0-1'),
        'repo_b': _rel_stanza('pkg_b', '1.9.0-1'),  # outdated on remote
    }
    remote_v3 = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': remote_repos},
        config=_extended_no_rosdep_config(),
    )
    pkg_a_entry = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_a', '1.0.0'),
        'README.md': trunc_100,
        'CHANGELOG.rst': None,
    }
    set_truncation_entry(pkg_a_entry, 'README.md', meta_100)
    remote_v3.release_resources['pkg_a'] = pkg_a_entry
    remote_v3.release_resources['pkg_b'] = {
        'version': '1.9.0-1',
        'package.xml': _pkg_xml('pkg_b', '1.9.0'),
        'README.md': '# old remote',
        'CHANGELOG.rst': None,
    }
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_v3)

    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    rel_calls = []

    def fake_rel(_dist_name, _repo, pkg_name, filepath='package.xml'):
        rel_calls.append((pkg_name, filepath))
        if filepath == 'package.xml':
            return _pkg_xml(pkg_name, '2.0.0')
        return '# fetched %s %s' % (pkg_name, filepath)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=_extended_no_rosdep_config()
        )

    # pkg_a got README.md + _truncation + CHANGELOG.rst(None) from remote; pkg_b kept package.xml from local
    assert set(rel_calls) == {('pkg_b', 'README.md'), ('pkg_b', 'CHANGELOG.rst')}
    merged = caches['rolling']
    assert merged.release_resources['pkg_a']['README.md'] == trunc_100
    assert merged.release_resources['pkg_a']['_truncation'] == {'README.md': meta_100}
    assert merged.release_resources['pkg_a']['CHANGELOG.rst'] is None
    assert '<version>2.0.0</version>' in merged.release_resources['pkg_b']['package.xml']
    validator.validate(merged.get_data(version=3))

    # Case 2: Local truncated at max_lines=50 (invalidated on target max_lines=100), remote has max_lines=100
    local_dir_2 = tmp_path / 'local2'
    local_dir_2.mkdir()
    local_50_cfg = _extended_no_rosdep_config(
        release_package_resources={'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 50}, 'CHANGELOG.rst': True}
    )
    local_50 = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {'repo_a': repos['repo_a']}},
        config=local_50_cfg,
    )
    pkg_a_50 = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_a', '1.0.0'),
        'README.md': trunc_50,
        'CHANGELOG.rst': 'local changelog',
    }
    set_truncation_entry(pkg_a_50, 'README.md', meta_50)
    local_50.release_resources['pkg_a'] = pkg_a_50
    _write_extended_cache_gz(local_dir_2 / 'rolling-extended-cache.json.gz', local_50)

    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2, 'repositories': {'repo_a': repos['repo_a']},
    }), encoding='utf-8')
    rel_calls_2 = []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda *a: rel_calls_2.append(a)]):
        caches_2 = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=_extended_no_rosdep_config(),
            output_dir=str(local_dir_2),
        )
    assert rel_calls_2 == []
    assert caches_2['rolling'].release_resources['pkg_a']['README.md'] == trunc_100
    assert caches_2['rolling'].release_resources['pkg_a']['_truncation'] == {'README.md': meta_100}
    assert caches_2['rolling'].release_resources['pkg_a']['CHANGELOG.rst'] == 'local changelog'

    # Case 3: Local is extended v3; remote only has legacy v2 (extended_distribution_cache 404s)
    local_dir_3 = tmp_path / 'local3'
    remote_dir_3 = tmp_path / 'remote3'
    local_dir_3.mkdir()
    remote_dir_3.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2, 'repositories': repos,
    }), encoding='utf-8')

    local_ext = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': {
            'repo_a': _rel_stanza('pkg_a', '1.0.0-1'),
            'repo_b': _rel_stanza('pkg_b', '1.9.0-1'),  # outdated locally
        }},
        config=_extended_no_rosdep_config(),
    )
    local_ext.release_resources['pkg_a'] = copy.deepcopy(pkg_a_entry)
    local_ext.release_resources['pkg_b'] = {
        'version': '1.9.0-1', 'package.xml': _pkg_xml('pkg_b', '1.9.0'),
        'README.md': '# old local', 'CHANGELOG.rst': None,
    }
    _write_extended_cache_gz(local_dir_3 / 'rolling-extended-cache.json.gz', local_ext)

    remote_legacy = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=CacheConfig.minimal(),
    )
    remote_legacy.release_resources['pkg_a'] = {'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_a', '1.0.0')}
    remote_legacy.release_resources['pkg_b'] = {'version': '2.0.0-1', 'package.xml': _pkg_xml('pkg_b', '2.0.0')}
    remote_legacy_gz = remote_dir_3 / 'rolling-cache.yaml.gz'
    _write_legacy_cache_gz(remote_legacy_gz, remote_legacy)

    index_legacy_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            # Derived extended URL does not exist -> falls back to legacy remote
            'distribution_cache': path_to_url(str(remote_legacy_gz)),
        },
    })
    rel_calls_3 = []

    def fake_rel_3(_dist_name, _repo, pkg_name, filepath='package.xml'):
        rel_calls_3.append((pkg_name, filepath))
        return '# fetched %s %s' % (pkg_name, filepath)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel_3]):
        caches_3 = generate_distribution_caches(
            index_legacy_path, dist_names=['rolling'], config=_extended_no_rosdep_config(),
            output_dir=str(local_dir_3),
        )
    # pkg_a keeps all extended resources from local; pkg_b gets 2.0.0-1 package.xml from legacy remote!
    assert set(rel_calls_3) == {('pkg_b', 'README.md'), ('pkg_b', 'CHANGELOG.rst')}
    assert caches_3['rolling'].release_resources['pkg_a']['README.md'] == trunc_100
    assert '<version>2.0.0</version>' in caches_3['rolling'].release_resources['pkg_b']['package.xml']


def test_merge_source_repos_ttl_freshness_and_cross_timezone_timestamps(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    tz_pst = datetime.timezone(datetime.timedelta(hours=-8))
    tz_jst = datetime.timezone(datetime.timedelta(hours=9))

    repos = {
        'repo_remote_fresh': _src_stanza('https://example.com/r1.git'),
        'repo_local_fresh': _src_stanza('https://example.com/r2.git'),
        'repo_both_fresh_remote_newer': _src_stanza('https://example.com/r3.git'),
        'repo_both_fresh_local_newer': _src_stanza('https://example.com/r4.git'),
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = _extended_no_rosdep_config()

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)

    ts_remote_fresh = now_utc - datetime.timedelta(minutes=15)
    ts_local_fresh_pst = (now_utc - datetime.timedelta(minutes=10)).astimezone(tz_pst)
    ts_45m_pst = (now_utc - datetime.timedelta(minutes=45)).astimezone(tz_pst)
    ts_5m_utc = now_utc - datetime.timedelta(minutes=5)
    ts_5m_jst = (now_utc - datetime.timedelta(minutes=5)).astimezone(tz_jst)
    ts_45m_utc = now_utc - datetime.timedelta(minutes=45)
    ts_expired = now_utc - datetime.timedelta(hours=4)

    local_cache.source_repo_resources['repo_remote_fresh'] = _make_source_repo_cache(
        '1' * 40, pkg_name='p1', readme='# old local', last_update_time=ts_expired
    )
    remote_cache.source_repo_resources['repo_remote_fresh'] = _make_source_repo_cache(
        '2' * 40, pkg_name='p1', readme='# fresh remote', last_update_time=ts_remote_fresh
    )

    local_cache.source_repo_resources['repo_local_fresh'] = _make_source_repo_cache(
        '3' * 40, pkg_name='p2', readme='# fresh local', last_update_time=ts_local_fresh_pst
    )
    remote_cache.source_repo_resources['repo_local_fresh'] = _make_source_repo_cache(
        '4' * 40, pkg_name='p2', readme='# old remote', last_update_time=ts_expired
    )

    local_cache.source_repo_resources['repo_both_fresh_remote_newer'] = _make_source_repo_cache(
        '5' * 40, pkg_name='p3', readme='# older local', last_update_time=ts_45m_pst
    )
    remote_cache.source_repo_resources['repo_both_fresh_remote_newer'] = _make_source_repo_cache(
        '6' * 40, pkg_name='p3', readme='# newer remote', last_update_time=ts_5m_utc
    )

    local_cache.source_repo_resources['repo_both_fresh_local_newer'] = _make_source_repo_cache(
        '7' * 40, pkg_name='p4', readme='# newer local', last_update_time=ts_5m_jst
    )
    remote_cache.source_repo_resources['repo_both_fresh_local_newer'] = _make_source_repo_cache(
        '8' * 40, pkg_name='p4', readme='# older remote', last_update_time=ts_45m_utc
    )

    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')
    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    src_calls = []
    with patch('rosdistro.Distribution.default_source_manifest_providers', [lambda r, **kw: src_calls.append(r.name)]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        caches = generate_distribution_caches(index_path, dist_names=['rolling'], config=cfg)

    assert src_calls == []
    mock_git.return_value.command.assert_not_called()

    srcs = caches['rolling'].source_repo_resources
    assert srcs['repo_remote_fresh'].ref() == '2' * 40
    # ttl_skip preserves timestamp without sliding it forward
    assert srcs['repo_remote_fresh'].last_update_time() == ts_remote_fresh
    assert srcs['repo_local_fresh'].ref() == '3' * 40
    assert srcs['repo_both_fresh_remote_newer'].ref() == '6' * 40
    assert srcs['repo_both_fresh_local_newer'].ref() == '7' * 40


def test_merge_source_repos_both_expired_single_ls_remote_and_min_update_delta_zero(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    expired_older = now_utc - datetime.timedelta(hours=5)
    expired_newer = now_utc - datetime.timedelta(hours=2)

    repos = {
        'repo_match_remote': _src_stanza('https://example.com/match_remote.git'),
        'repo_match_local': _src_stanza('https://example.com/match_local.git'),
        'repo_match_both': _src_stanza('https://example.com/match_both.git'),
        'repo_both_stale': _src_stanza('https://example.com/both_stale.git'),
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = _extended_no_rosdep_config()

    sha_a, sha_b, sha_c = 'a' * 40, 'b' * 40, 'c' * 40

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)

    for rname, pkg in (
        ('repo_match_remote', 'p1'),
        ('repo_match_local', 'p2'),
        ('repo_both_stale', 'p4'),
    ):
        local_cache.source_repo_resources[rname] = _make_source_repo_cache(
            sha_a, pkg_name=pkg, readme='# local A', last_update_time=expired_older
        )
        remote_cache.source_repo_resources[rname] = _make_source_repo_cache(
            sha_b, pkg_name=pkg, readme='# remote B', last_update_time=expired_newer
        )

    # Both have sha_a, but remote has newer timestamp + fresher stars metadata
    local_cache.source_repo_resources['repo_match_both'] = _make_source_repo_cache(
        sha_a, pkg_name='p3', stars=10, last_update_time=expired_older
    )
    remote_cache.source_repo_resources['repo_match_both'] = _make_source_repo_cache(
        sha_a, pkg_name='p3', stars=99, last_update_time=expired_newer
    )

    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')
    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    upstream_refs = {
        'https://example.com/match_remote.git': sha_b,
        'https://example.com/match_local.git': sha_a,
        'https://example.com/match_both.git': sha_a,
        'https://example.com/both_stale.git': sha_c,
    }
    ls_remote_calls = []

    def fake_git_cmd(*args, **kwargs):
        assert args[0] == 'ls-remote'
        ls_remote_calls.append((args[1], args[2]))
        return {'returncode': 0, 'output': '%s\trefs/heads/main' % upstream_refs[args[1]]}

    src_calls = []

    def fake_src(repo, filepaths=None, metadata=None):
        src_calls.append(repo.name)
        return _make_source_repo_cache(sha_c, pkg_name='p4', readme='# freshly crawled C')

    before = datetime.datetime.now(datetime.timezone.utc)
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git_cmd
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=cfg, max_workers=2
        )

    # Exactly 1 ls-remote per expired repo, and ONLY repo_both_stale crawled!
    assert len(ls_remote_calls) == 4
    assert src_calls == ['repo_both_stale']
    srcs = caches['rolling'].source_repo_resources
    assert srcs['repo_match_remote'].ref() == sha_b
    assert srcs['repo_match_remote'].last_update_time() >= before
    assert srcs['repo_match_local'].ref() == sha_a
    assert srcs['repo_match_local'].last_update_time() >= before
    assert srcs['repo_match_both'].stars() == 99
    assert srcs['repo_both_stale'].ref() == sha_c
    assert srcs['repo_both_stale']['p4']['README.md'] == '# freshly crawled C'

    # Now test min_update_delta=0 with fresh timestamps: forces ls-remote, still reuses matching cache!
    fresh_ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1)
    for rc in local_cache.source_repo_resources.values():
        rc.set_last_update_time(fresh_ts)
    for rc in remote_cache.source_repo_resources.values():
        rc.set_last_update_time(fresh_ts)
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    _write_extended_cache_gz(remote_gz, remote_cache)

    ls_remote_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git_cmd
        caches_zero = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=cfg, min_update_delta=0, max_workers=2
        )
    assert len(ls_remote_calls) == 4
    assert src_calls == ['repo_both_stale']
    assert caches_zero['rolling'].source_repo_resources['repo_match_remote'].ref() == sha_b
    assert caches_zero['rolling'].source_repo_resources['repo_match_local'].ref() == sha_a


def test_merge_source_repos_github_graphql_skips_fresh_and_batches_expired(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    expired = now_utc - datetime.timedelta(hours=3)
    fresh = now_utc - datetime.timedelta(minutes=10)
    sha_a, sha_b, sha_c = 'a' * 40, 'b' * 40, 'c' * 40

    repos = {
        'gh_remote_fresh': _src_stanza('https://github.com/org/fresh.git'),
        'gh_expired_match_remote': _src_stanza('https://github.com/org/match_remote.git'),
        'gh_expired_both_stale': _src_stanza('https://github.com/org/both_stale.git'),
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = _extended_no_rosdep_config()

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)

    local_cache.source_repo_resources['gh_remote_fresh'] = _make_source_repo_cache(
        sha_a, pkg_name='p1', last_update_time=expired
    )
    remote_cache.source_repo_resources['gh_remote_fresh'] = _make_source_repo_cache(
        sha_b, pkg_name='p1', last_update_time=fresh
    )
    local_cache.source_repo_resources['gh_expired_match_remote'] = _make_source_repo_cache(
        sha_a, pkg_name='p2', last_update_time=expired
    )
    remote_cache.source_repo_resources['gh_expired_match_remote'] = _make_source_repo_cache(
        sha_b, pkg_name='p2', last_update_time=expired
    )
    local_cache.source_repo_resources['gh_expired_both_stale'] = _make_source_repo_cache(
        sha_a, pkg_name='p3', last_update_time=expired
    )
    remote_cache.source_repo_resources['gh_expired_both_stale'] = _make_source_repo_cache(
        sha_b, pkg_name='p3', last_update_time=expired
    )

    queried_pairs = []

    def fake_resolve_graphql(ref_pairs, max_workers=1):
        queried_pairs.extend(ref_pairs)
        return {
            ('https://github.com/org/match_remote.git', 'main'): sha_b,
            ('https://github.com/org/both_stale.git', 'main'): sha_c,
        }

    with patch('rosdistro.manifest_provider.github.resolve_github_remote_refs', side_effect=fake_resolve_graphql), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        local_cache.update_distribution(
            [dist_data], max_workers=2, secondary_caches=[('remote', remote_cache)]
        )

    mock_git.return_value.command.assert_not_called()
    # gh_remote_fresh was TTL-fresh in remote -> NOT sent to GraphQL!
    assert set(queried_pairs) == {
        ('https://github.com/org/match_remote.git', 'main'),
        ('https://github.com/org/both_stale.git', 'main'),
    }
    assert local_cache.source_repo_resources['gh_remote_fresh'].ref() == sha_b
    assert local_cache.source_repo_resources['gh_expired_match_remote'].ref() == sha_b
    assert 'gh_expired_both_stale' not in local_cache.source_repo_resources


def test_merge_source_pinned_url_change_rename_and_known_remote_ref(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh = now_utc - datetime.timedelta(minutes=5)
    old = now_utc - datetime.timedelta(hours=5)
    pinned_sha = '1234567890abcdef' * 2 + '12345678'
    other_sha = 'a' * 40
    new_sha = 'b' * 40

    target_repos = {
        'pinned_repo': _src_stanza('https://example.com/pinned.git', version=pinned_sha),
        'url_changed_repo': _src_stanza('https://example.com/new_url.git', version='main'),
        'renamed_repo': _src_stanza('https://example.com/renamed.git', version='main'),
        'shared_ref_repo': _src_stanza('https://example.com/shared.git', version='main'),
    }
    local_old_repos = {
        'pinned_repo': _src_stanza('https://example.com/pinned.git', version=other_sha),
        'url_changed_repo': _src_stanza('https://example.com/old_url.git', version='main'),
        'shared_ref_repo': _src_stanza('https://example.com/shared.git', version='main'),
    }
    remote_old_repos = {
        'pinned_repo': _src_stanza('https://example.com/pinned.git', version='main'),
        'url_changed_repo': _src_stanza('https://example.com/new_url.git', version='main'),
        'old_repo_name': _src_stanza('https://example.com/renamed.git', version='main'),
        'shared_ref_repo': _src_stanza('https://example.com/shared.git', version='main'),
    }

    cfg = _extended_no_rosdep_config()
    local_cache = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': local_old_repos},
        config=cfg,
    )
    local_cache.source_repo_resources['pinned_repo'] = _make_source_repo_cache(
        other_sha, pkg_name='p_pin', last_update_time=fresh
    )
    local_cache.source_repo_resources['url_changed_repo'] = _make_source_repo_cache(
        other_sha, pkg_name='p_url', readme='# stale old url', last_update_time=fresh
    )
    # Local is TTL-fresh at old commit other_sha, but known_remote_refs already proved upstream is new_sha!
    local_cache.source_repo_resources['shared_ref_repo'] = _make_source_repo_cache(
        other_sha, pkg_name='p_shared', readme='# stale local', last_update_time=fresh
    )

    remote_cache = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': remote_old_repos},
        config=cfg,
    )
    remote_cache.source_repo_resources['pinned_repo'] = _make_source_repo_cache(
        pinned_sha, pkg_name='p_pin', last_update_time=old
    )
    remote_cache.source_repo_resources['url_changed_repo'] = _make_source_repo_cache(
        new_sha, pkg_name='p_url', readme='# new url remote', last_update_time=fresh
    )
    remote_cache.source_repo_resources['old_repo_name'] = _make_source_repo_cache(
        new_sha, pkg_name='p_ren', readme='# renamed remote', last_update_time=fresh
    )
    remote_cache.source_repo_resources['shared_ref_repo'] = _make_source_repo_cache(
        new_sha, pkg_name='p_shared', readme='# matching remote', last_update_time=old
    )

    known_refs = {('https://example.com/shared.git', 'main'): new_sha}
    with patch('rosdistro.distribution_cache.Git') as mock_git:
        local_cache.update_distribution(
            [{'type': 'distribution', 'version': 2, 'repositories': target_repos}],
            known_remote_refs=known_refs,
            secondary_caches=[('remote', remote_cache)],
        )

    mock_git.return_value.command.assert_not_called()
    srcs = local_cache.source_repo_resources
    assert srcs['pinned_repo'].ref() == pinned_sha
    assert srcs['pinned_repo'].last_update_time() == old
    assert srcs['url_changed_repo'].ref() == new_sha
    assert srcs['url_changed_repo']['p_url']['README.md'] == '# new url remote'
    assert srcs['renamed_repo'].ref() == new_sha
    assert srcs['renamed_repo']['p_ren']['README.md'] == '# renamed remote'
    assert srcs['shared_ref_repo'].ref() == new_sha
    assert srcs['shared_ref_repo']['p_shared']['README.md'] == '# matching remote'


def test_merge_failed_source_repos_rules(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh_older = now_utc - datetime.timedelta(minutes=25)
    fresh_newer = now_utc - datetime.timedelta(minutes=5)
    expired = now_utc - datetime.timedelta(hours=3)
    old_sha, new_sha = 'a' * 40, 'b' * 40

    repos = {
        'repo_remote_succeeded': _src_stanza('https://example.com/ok.git'),
        'repo_moved_clears_failure': _src_stanza('https://example.com/moved.git'),
        'repo_dead_in_remote': _src_stanza('https://example.com/dead.git'),
        'repo_failed_in_both': _src_stanza('https://example.com/both_dead.git'),
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = _extended_no_rosdep_config()

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)

    # 1. local failed, remote succeeded -> remote wins and failure is cleared
    local_cache.record_source_repo_failure(
        'repo_remote_succeeded', 'https://example.com/ok.git', 'main',
        error='transient local error', failed_at=fresh_newer,
    )
    remote_cache.source_repo_resources['repo_remote_succeeded'] = _make_source_repo_cache(
        new_sha, pkg_name='p_ok', last_update_time=fresh_older
    )

    # 2. local has expired entry at old_sha; ls-remote returns new_sha (live!); remote had stale failure
    local_cache.source_repo_resources['repo_moved_clears_failure'] = _make_source_repo_cache(
        old_sha, pkg_name='p_moved', last_update_time=expired
    )
    remote_cache.record_source_repo_failure(
        'repo_moved_clears_failure', 'https://example.com/moved.git', 'main',
        error='old remote 500', failed_at=fresh_newer,
    )

    # 3. dead repo only in remote failed_source_repos -> inherited so local skips crawling
    remote_cache.record_source_repo_failure(
        'repo_dead_in_remote', 'https://example.com/dead.git', 'main',
        error='404 Not Found', permanent=True, failed_at=fresh_newer,
    )

    # 4. failed in both -> keeps newer failed_at
    local_cache.record_source_repo_failure(
        'repo_failed_in_both', 'https://example.com/both_dead.git', 'main',
        error='older local error', failed_at=fresh_older,
    )
    remote_cache.record_source_repo_failure(
        'repo_failed_in_both', 'https://example.com/both_dead.git', 'main',
        error='newer remote error', failed_at=fresh_newer,
    )

    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')
    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    src_calls = []

    def fake_src(repo, filepaths=None, metadata=None):
        src_calls.append(repo.name)
        return _make_source_repo_cache(new_sha, pkg_name='p_moved')

    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {
            'returncode': 0, 'output': '%s\trefs/heads/main' % new_sha
        }
        caches = generate_distribution_caches(index_path, dist_names=['rolling'], config=cfg)

    merged = caches['rolling']
    # Only repo_moved_clears_failure was crawled; dead repos were skipped via cached_failure!
    assert src_calls == ['repo_moved_clears_failure']
    assert 'repo_remote_succeeded' in merged.source_repo_resources
    assert 'repo_remote_succeeded' not in merged.failed_source_repos
    assert 'repo_moved_clears_failure' in merged.source_repo_resources
    assert 'repo_moved_clears_failure' not in merged.failed_source_repos
    assert 'repo_dead_in_remote' in merged.failed_source_repos
    assert merged.failed_source_repos['repo_dead_in_remote']['error'] == '404 Not Found'
    assert merged.failed_source_repos['repo_failed_in_both']['error'] == 'newer remote error'


def test_merge_rosdep_resources_apt_pip_url_forms_and_mirror_isolation(tmp_path, monkeypatch):
    validator = _load_validator()
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    rosdep_dir = tmp_path / 'rosdep'
    rosdep_dir.mkdir()
    base_yaml = (
        'ace:\n'
        '  debian:\n'
        '    bookworm: [libace-dev]\n'
        '  ubuntu:\n'
        '    noble: [libace-dev]\n'
        'py-deps:\n'
        '  "*":\n'
        '    pip: [pip-local-fresh, pip-remote-fresh, pip-both-stale]\n'
    )
    (rosdep_dir / 'base.yaml').write_text(base_yaml, encoding='utf-8')

    dist_data = {
        'type': 'distribution', 'version': 2, 'repositories': {},
        'release_platforms': {'debian': ['bookworm'], 'ubuntu': ['noble']},
    }
    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')

    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    fresh_iso = (now_utc - datetime.timedelta(hours=1)).isoformat()
    expired_iso = (now_utc - datetime.timedelta(days=3)).isoformat()

    local_cfg = CacheConfig({
        'rosdep': {'enabled': True, 'sources': ['rosdep/base.yaml'], 'min_update_delta': 86400},
    })
    # Simulate CI remote cache built with absolute rosdep-base-url!
    remote_cfg = CacheConfig({
        'rosdep': {
            'enabled': True,
            'sources': ['https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/base.yaml'],
            'min_update_delta': 86400,
        },
    })

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=local_cfg)
    local_cache.rosdep_resources = {
        'last_update_time': fresh_iso,
        'sources': [path_to_url(str(rosdep_dir / 'base.yaml'))],
        'provider_state': {
            'apt:ubuntu:noble': {'last_update_time': fresh_iso, 'status': 'ok'},
            'apt:debian:bookworm': {'last_update_time': expired_iso, 'status': 'ok'},
            'pip': {
                'pip-local-fresh': {'last_update_time': fresh_iso, 'status': 'ok'},
                'pip-remote-fresh': {'last_update_time': expired_iso, 'status': 'ok'},
                'pip-both-stale': {'last_update_time': expired_iso, 'status': 'ok'},
            },
        },
        'keys': {
            'ace': {
                'raw': {'debian': {'bookworm': ['libace-dev']}, 'ubuntu': {'noble': ['libace-dev']}},
                'resolved': {
                    'debian': {'bookworm': {'apt': {'packages': {'libace-dev': {'description': 'old local deb', 'version': '1', 'url': 'u'}}}}},
                    'ubuntu': {'noble': {'apt': {'packages': {'libace-dev': {'description': 'fresh local ubu', 'version': '2', 'url': 'u'}}}}},
                },
            },
            'py-deps': {
                'raw': {'*': {'pip': ['pip-local-fresh', 'pip-remote-fresh', 'pip-both-stale']}},
                'resolved': {
                    '*': {'*': {'pip': {'packages': {
                        'pip-local-fresh': {'description': 'fresh local pip', 'version': '1.0', 'url': 'u'},
                        'pip-remote-fresh': {'description': 'old local pip', 'version': '0.1', 'url': 'u'},
                        'pip-both-stale': {'description': 'old stale pip', 'version': '0.1', 'url': 'u'},
                    }}}},
                },
            },
        },
    }
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)

    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=remote_cfg)
    remote_cache.rosdep_resources = {
        'last_update_time': fresh_iso,
        'sources': ['https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/base.yaml'],
        'provider_state': {
            'apt:ubuntu:noble': {'last_update_time': expired_iso, 'status': 'ok'},
            'apt:debian:bookworm': {'last_update_time': fresh_iso, 'status': 'ok'},
            'pip': {
                'pip-local-fresh': {'last_update_time': expired_iso, 'status': 'ok'},
                'pip-remote-fresh': {'last_update_time': fresh_iso, 'status': 'ok'},
                'pip-both-stale': {'last_update_time': expired_iso, 'status': 'ok'},
            },
        },
        'keys': {
            'ace': {
                'raw': {'debian': {'bookworm': ['libace-dev']}, 'ubuntu': {'noble': ['libace-dev']}},
                'resolved': {
                    'debian': {'bookworm': {'apt': {'packages': {'libace-dev': {'description': 'fresh remote deb', 'version': '7', 'url': 'u'}}}}},
                    'ubuntu': {'noble': {'apt': {'packages': {'libace-dev': {'description': 'old remote ubu', 'version': '1', 'url': 'u'}}}}},
                },
            },
            'py-deps': {
                'raw': {'*': {'pip': ['pip-local-fresh', 'pip-remote-fresh', 'pip-both-stale']}},
                'resolved': {
                    '*': {'*': {'pip': {'packages': {
                        'pip-local-fresh': {'description': 'old remote pip', 'version': '0.1', 'url': 'u'},
                        'pip-remote-fresh': {'description': 'fresh remote pip', 'version': '2.0', 'url': 'u'},
                        'pip-both-stale': {'description': 'old stale remote', 'version': '0.2', 'url': 'u'},
                    }}}},
                },
            },
        },
    }
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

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
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=local_cfg
        )

    # Zero apt fetches; ONLY pip-both-stale hit PyPI!
    assert http_urls == ['https://pypi.org/pypi/pip-both-stale/json']
    res = caches['rolling'].rosdep_resources
    assert res['keys']['ace']['resolved']['ubuntu']['noble']['apt']['packages']['libace-dev']['description'] == 'fresh local ubu'
    assert res['keys']['ace']['resolved']['debian']['bookworm']['apt']['packages']['libace-dev']['description'] == 'fresh remote deb'
    pip_pkgs = res['keys']['py-deps']['resolved']['*']['*']['pip']['packages']
    assert pip_pkgs['pip-local-fresh']['description'] == 'fresh local pip'
    assert pip_pkgs['pip-remote-fresh']['description'] == 'fresh remote pip'
    assert pip_pkgs['pip-both-stale']['description'] == 'live fetched pip'

    # Transient merge attribute must be cleaned up and pickle/schema safe
    assert caches['rolling']._rosdep_merge_candidates is None
    unpickled = pickle.loads(pickle.dumps(caches['rolling']))
    assert unpickled._rosdep_merge_candidates is None
    validator.validate(caches['rolling'].get_data(version=3))

    # Direct build_rosdep_cache check: apt union across partial local + full remote, and mirror mismatch isolation
    index_obj = get_index(path_to_url(index_path))
    df = DistributionFile('rolling', dist_data)
    partial_yaml = 'k1:\n  ubuntu:\n    noble: [pkg-a]\nk2:\n  ubuntu:\n    noble: [pkg-b]\n'
    from rosdistro.common import format_utc_timestamp
    ts_t1 = format_utc_timestamp(now_utc - datetime.timedelta(minutes=30), strip_microseconds=True)
    ts_t2 = format_utc_timestamp(now_utc - datetime.timedelta(minutes=10), strip_microseconds=True)
    cand_a = ({
        'last_update_time': ts_t2, 'sources': [],
        'provider_state': {'apt:ubuntu:noble': {'last_update_time': ts_t2, 'status': 'ok'}},
        'keys': {'k1': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pkg-a': {'description': 'A new', 'version': '2', 'url': 'u'}}}}}}}},
    }, {'ubuntu_base_url': 'https://packages.ubuntu.com', 'pypi_base_url': 'https://pypi.org/pypi'})
    cand_b = ({
        'last_update_time': ts_t1, 'sources': [],
        'provider_state': {'apt:ubuntu:noble': {'last_update_time': ts_t1, 'status': 'ok'}},
        'keys': {'k2': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pkg-b': {'description': 'B remote', 'version': '1', 'url': 'u'}}}}}}}},
    }, {'ubuntu_base_url': 'https://packages.ubuntu.com', 'pypi_base_url': 'https://pypi.org/pypi'})

    union_http = []

    def fake_open_union(url, timeout=30):
        union_http.append(url)
        if url.endswith('partial.yaml'):
            return io.BytesIO(partial_yaml.encode())
        raise AssertionError('Should not fetch apt when union covers all packages: %s' % url)

    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open_union):
        r_union = build_rosdep_cache(
            index_obj, {'sources': ['https://example.org/partial.yaml'], 'min_update_delta': 86400},
            distribution_file=df, previous_cache=cand_a, extra_previous_caches=[cand_b], now=now_utc,
        )
    assert union_http == ['https://example.org/partial.yaml']
    assert r_union['provider_state']['apt:ubuntu:noble']['last_update_time'] == ts_t1
    assert r_union['keys']['k1']['resolved']['ubuntu']['noble']['apt']['packages']['pkg-a']['description'] == 'A new'
    assert r_union['keys']['k2']['resolved']['ubuntu']['noble']['apt']['packages']['pkg-b']['description'] == 'B remote'

    # Mirror mismatch: candidate with different ubuntu_base_url must NOT be reused!
    cand_other_mirror = (cand_b[0], {'ubuntu_base_url': 'https://custom-mirror.example.org'})
    mirror_http = []

    def fake_open_mirror(url, timeout=30):
        mirror_http.append(url)
        if url.endswith('partial.yaml'):
            return io.BytesIO(partial_yaml.encode())
        if 'packages.ubuntu.com/noble/allpackages' in url:
            return io.BytesIO(gzip.compress(b'pkg-a (1.0) Live A\npkg-b (1.0) Live B\n'))
        raise AssertionError('Unexpected URL: %s' % url)

    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open_mirror):
        r_mirror = build_rosdep_cache(
            index_obj, {'sources': ['https://example.org/partial.yaml'], 'min_update_delta': 86400},
            distribution_file=df, previous_cache=cand_other_mirror, now=now_utc,
        )
    assert any('packages.ubuntu.com/noble/allpackages' in u for u in mirror_http)
    assert r_mirror['keys']['k2']['resolved']['ubuntu']['noble']['apt']['packages']['pkg-b']['description'] == 'Live B'


def test_cli_flags_error_recovery_and_same_file_detection(tmp_path, monkeypatch, capsys):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh = now_utc - datetime.timedelta(minutes=5)
    expired = now_utc - datetime.timedelta(hours=3)
    sha_old, sha_new = 'a' * 40, 'b' * 40

    repos = {
        'my_repo': {
            **_rel_stanza('my_pkg', '1.1.0-1'),
            **_src_stanza('https://example.com/my_repo.git'),
        },
    }
    old_repos = {
        'my_repo': {
            **_rel_stanza('my_pkg', '1.0.0-1'),
            **_src_stanza('https://example.com/my_repo.git'),
        },
    }
    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2, 'repositories': repos,
    }), encoding='utf-8')

    cfg = _extended_no_rosdep_config()
    cfg_path = tmp_path / 'cfg.yaml'
    cfg_path.write_text(yaml.safe_dump(cfg.to_dict()), encoding='utf-8')

    local_cache = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': old_repos},
        config=cfg,
    )
    local_cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('my_pkg', '1.0.0'),
        'README.md': '# old local', 'CHANGELOG.rst': None,
    }
    local_cache.source_repo_resources['my_repo'] = _make_source_repo_cache(
        sha_old, pkg_name='my_pkg', last_update_time=expired
    )

    remote_cache = DistributionCache(
        'rolling',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=cfg,
    )
    remote_cache.release_resources['my_pkg'] = {
        'version': '1.1.0-1', 'package.xml': _pkg_xml('my_pkg', '1.1.0'),
        'README.md': '# fresh remote', 'CHANGELOG.rst': None,
    }
    remote_cache.source_repo_resources['my_repo'] = _make_source_repo_cache(
        sha_new, pkg_name='my_pkg', last_update_time=fresh
    )
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    # 1. --ignore-remote ignores remote cache and fetches from providers
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    rel_calls, src_calls = [], []

    def fake_rel(_d, _r, pkg, fp='package.xml'):
        rel_calls.append((pkg, fp))
        return _pkg_xml(pkg, '1.1.0') if fp == 'package.xml' else '# live'

    def fake_src(repo, **_kw):
        src_calls.append(repo.name)
        return _make_source_repo_cache(sha_new, pkg_name='my_pkg', readme='# live src')

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': '%s\trefs/heads/main' % sha_new}
        rc = build_cache_main([index_path, 'rolling', '--config', str(cfg_path), '--ignore-remote'])
    assert not rc
    assert len(rel_calls) == 3
    assert src_calls == ['my_repo']
    out = capsys.readouterr().out
    assert 'via=remote_cache' not in out

    # 2. Corrupt local cache recovers cleanly from remote cache (0 provider calls!)
    (local_dir / 'rolling-extended-cache.json').unlink(missing_ok=True)
    (local_dir / 'rolling-extended-cache.json.gz').write_bytes(b'corrupt gzip payload')
    rel_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        rc = build_cache_main([index_path, 'rolling', '--config', str(cfg_path)])
    assert not rc
    assert rel_calls == []
    assert src_calls == []
    mock_git.return_value.command.assert_not_called()
    reloaded = json.loads((local_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert reloaded['repositories']['my_repo']['packages']['my_pkg']['release']['README.md'] == '# fresh remote'
    assert reloaded['repositories']['my_repo']['metadata']['ref'] == sha_new

    # 3. Unreachable remote falls back cleanly to fresh local cache (0 provider calls!)
    bad_index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': 'https://example.invalid/rolling-extended-cache.json.gz',
        },
    }, filename='bad-index-v4.yaml')
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache', side_effect=URLError('offline')), \
         patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        rc = build_cache_main([bad_index_path, 'rolling', '--config', str(cfg_path)])
    assert not rc
    assert rel_calls == []
    assert src_calls == []
    mock_git.return_value.command.assert_not_called()

    # 4. Same-file file:// remote URL pointing to the local cache file skips redundant remote load!
    same_file_path = local_dir / 'rolling-extended-cache.json'
    same_file_index = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(same_file_path)),
        },
    }, filename='same-file-index-v4.yaml')
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache') as mock_remote_get, \
         patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        caches_same = generate_distribution_caches(
            same_file_index, dist_names=['rolling'], config=cfg, output_dir=str(local_dir)
        )
    mock_remote_get.assert_not_called()
    assert caches_same['rolling'].source_repo_resources['my_repo'].ref() == sha_new

    # 5. --preclean ignores both local and remote caches
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache') as mock_remote_get, \
         patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        rc = build_cache_main([index_path, 'rolling', '--config', str(cfg_path), '--preclean'])
    assert not rc
    mock_remote_get.assert_not_called()
    assert len(rel_calls) == 3
    assert src_calls == ['my_repo']

    # 6. --ignore-local ignores local file on disk and uses remote cache only
    capsys.readouterr()
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    (local_dir / 'rolling-extended-cache.json').unlink(missing_ok=True)
    rel_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        rc = build_cache_main([index_path, 'rolling', '--config', str(cfg_path), '--ignore-local'])
    assert not rc
    assert rel_calls == []
    assert src_calls == []
    mock_git.return_value.command.assert_not_called()
    out_ignore_local = capsys.readouterr().out
    assert 'via=local_file' not in out_ignore_local
    assert '[rolling] [cache:load] rolling via=remote_cache (ok,' in out_ignore_local


def test_multi_distro_merge_with_neighbor_pool_and_shared_known_refs(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh = now_utc - datetime.timedelta(minutes=5)
    expired = now_utc - datetime.timedelta(hours=3)
    old_sha, new_sha, extra_sha = '1' * 40, '2' * 40, '3' * 40

    repos = {
        'shared_repo': {
            **_rel_stanza('shared_pkg', '1.0.0-1', dist_name='shared'),
            **_src_stanza('https://example.com/shared.git'),
        },
        'neighbor_only_repo': {
            **_rel_stanza('neighbor_pkg', '1.0.0-1', dist_name='shared'),
            **_src_stanza('https://example.com/neighbor_only.git'),
        },
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = _extended_no_rosdep_config()

    for d in ('distro_a', 'distro_b'):
        ddir = tmp_path / d
        ddir.mkdir()
        (ddir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')

    # distro_a: local expired at old_sha; remote expired at new_sha + fresh neighbor_only_repo
    local_a = DistributionCache('distro_a', distribution_file_data=dist_data, config=cfg)
    local_a.release_resources['shared_pkg'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('shared_pkg'), 'README.md': '# shared', 'CHANGELOG.rst': None,
    }
    local_a.source_repo_resources['shared_repo'] = _make_source_repo_cache(
        old_sha, pkg_name='shared_pkg', last_update_time=expired
    )
    _write_extended_cache_gz(local_dir / 'distro_a-extended-cache.json.gz', local_a)

    remote_a = DistributionCache('distro_a', distribution_file_data=dist_data, config=cfg)
    remote_a.release_resources['neighbor_pkg'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('neighbor_pkg'), 'README.md': '# neighbor', 'CHANGELOG.rst': None,
    }
    remote_a.source_repo_resources['shared_repo'] = _make_source_repo_cache(
        new_sha, pkg_name='shared_pkg', last_update_time=expired
    )
    remote_a.source_repo_resources['neighbor_only_repo'] = _make_source_repo_cache(
        extra_sha, pkg_name='neighbor_pkg', last_update_time=fresh
    )
    remote_a_gz = remote_dir / 'distro_a-extended-cache.json.gz'
    _write_extended_cache_gz(remote_a_gz, remote_a)

    # distro_b: local has TTL-fresh STALE old_sha for shared_repo; remote has expired new_sha;
    # neither local_b nor remote_b has neighbor_only_repo (must copy from distro_a via neighbor_pool!)
    local_b = DistributionCache('distro_b', distribution_file_data=dist_data, config=cfg)
    local_b.source_repo_resources['shared_repo'] = _make_source_repo_cache(
        old_sha, pkg_name='shared_pkg', last_update_time=fresh
    )
    _write_extended_cache_gz(local_dir / 'distro_b-extended-cache.json.gz', local_b)

    remote_b = DistributionCache('distro_b', distribution_file_data=dist_data, config=cfg)
    remote_b.source_repo_resources['shared_repo'] = _make_source_repo_cache(
        new_sha, pkg_name='shared_pkg', last_update_time=expired
    )
    remote_b_gz = remote_dir / 'distro_b-extended-cache.json.gz'
    _write_extended_cache_gz(remote_b_gz, remote_b)

    index_path = _write_index(tmp_path, {
        'distro_a': {
            'distribution': ['distro_a/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_a_gz)),
        },
        'distro_b': {
            'distribution': ['distro_b/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_b_gz)),
        },
    })

    ls_remote_calls = []

    def fake_git_cmd(*args, **kwargs):
        ls_remote_calls.append(args)
        if args == ('ls-remote', 'https://example.com/shared.git', 'main'):
            return {'returncode': 0, 'output': '%s\trefs/heads/main' % new_sha}
        raise AssertionError('Unexpected git call: %r' % (args,))

    rel_calls, src_calls = [], []
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda *a: rel_calls.append(a)]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: src_calls.append(a)]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.side_effect = fake_git_cmd
        caches = generate_distribution_caches(
            index_path, dist_names=['distro_a', 'distro_b'], config=cfg, output_dir=str(local_dir)
        )

    assert rel_calls == []
    assert src_calls == []
    # Only ONE ls-remote across both distros (distro_b reused known_remote_refs from distro_a!)
    assert ls_remote_calls == [('ls-remote', 'https://example.com/shared.git', 'main')]
    assert caches['distro_a'].source_repo_resources['shared_repo'].ref() == new_sha
    assert caches['distro_b'].source_repo_resources['shared_repo'].ref() == new_sha
    assert caches['distro_b'].source_repo_resources['neighbor_only_repo'].ref() == extra_sha
    assert caches['distro_b'].release_resources['neighbor_pkg']['README.md'] == '# neighbor'


def test_direct_update_distribution_secondary_config_projection_and_non_mutation():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh = now_utc - datetime.timedelta(minutes=5)
    long_doc = '\n'.join('Line %d' % i for i in range(1, 81))

    repos = {
        'my_repo': {
            **_rel_stanza('my_pkg', '1.0.0-1'),
            **_src_stanza('https://example.com/my_repo.git'),
        },
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}

    subset_cfg = CacheConfig({
        'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 20}},
        'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 20}},
        'source_repo_metadata': {'stars': True},
    })
    superset_cfg = _extended_no_rosdep_config()

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=subset_cfg)
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=superset_cfg)
    remote_cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('my_pkg', '1.0.0'),
        'README.md': long_doc,
        'CHANGELOG.rst': 'should be stripped in local',
    }
    remote_cache.source_repo_resources['my_repo'] = _make_source_repo_cache(
        'a' * 40, pkg_name='my_pkg', readme=long_doc, stars=77, last_update_time=fresh
    )
    remote_snapshot = copy.deepcopy(remote_cache.get_data(version=3))

    local_cache.update_distribution([dist_data], secondary_caches=[remote_cache])

    # Remote cache passed directly by caller must NOT have been mutated
    assert remote_cache.get_data(version=3) == remote_snapshot
    # Local cache received projected + downsized entries matching subset_cfg
    assert 'CHANGELOG.rst' not in local_cache.release_resources['my_pkg']
    assert len(local_cache.release_resources['my_pkg']['README.md'].splitlines()) == 20
    assert local_cache.release_resources['my_pkg']['_truncation'] == {
        'README.md': {'kept_lines': 20, 'total_lines': 80},
    }
    src = local_cache.source_repo_resources['my_repo']
    assert src.stars() == 77
    assert '_description' not in src._data
    assert len(src['my_pkg']['README.md'].splitlines()) == 20
    assert src.get_resource_truncation('my_pkg', 'README.md') == {'kept_lines': 20, 'total_lines': 80}


def test_cache_only_merges_local_and_remote_without_any_upstream_queries(tmp_path, monkeypatch, capsys):
    validator = _load_validator()
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    t_5h = now_utc - datetime.timedelta(hours=5)
    t_3h = now_utc - datetime.timedelta(hours=3)
    t_2h = now_utc - datetime.timedelta(hours=2)
    t_1h = now_utc - datetime.timedelta(hours=1)

    sha_l_old, sha_l_new = '1' * 40, '2' * 40
    sha_r_old, sha_r_new = '3' * 40, '4' * 40
    sha_ok, sha_jazzy = '5' * 40, '6' * 40

    base_repos = {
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
    }
    remote_dist_data = {
        'type': 'distribution',
        'version': 2,
        'release_platforms': {'ubuntu': ['noble'], 'debian': ['bookworm']},
        'repositories': base_repos,
    }
    local_dist_data = copy.deepcopy(remote_dist_data)
    local_dist_data['repositories']['repo_branch_changed']['source']['version'] = 'jazzy'

    cfg = CacheConfig.extended()
    trunc_readme, trunc_meta = truncate_doc_with_metadata('\n'.join('L%d' % i for i in range(60)), 10)

    # Local cache (older overall: latest ts = t_2h, expired!)
    local_cache = DistributionCache('rolling', distribution_file_data=local_dist_data, config=cfg)
    local_cache.release_resources['pkg_merged'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_merged', '1.0.0'),
    }
    local_cache.release_resources['pkg_local_only'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_local_only', '1.0.0'),
        'README.md': '# local only',
        'CHANGELOG.rst': None,
    }
    local_cache.source_repo_resources['repo_local_newer'] = _make_source_repo_cache(
        sha_l_new, pkg_name='p_ln', last_update_time=t_2h
    )
    local_cache.source_repo_resources['repo_remote_newer'] = _make_source_repo_cache(
        sha_l_old, pkg_name='p_rn', last_update_time=t_5h
    )
    local_cache.source_repo_resources['repo_branch_changed'] = _make_source_repo_cache(
        sha_jazzy, pkg_name='p_bc', last_update_time=t_2h
    )
    local_cache.failed_source_repos['repo_fail_vs_ok'] = {
        'url': 'https://github.com/org/fail_vs_ok.git',
        'version': 'rolling',
        'failed_at': t_2h.isoformat(),
        'error': 'transient error',
    }
    local_cache.failed_source_repos['repo_fail_both'] = {
        'url': 'https://github.com/org/fail_both.git',
        'version': 'rolling',
        'failed_at': t_2h.isoformat(),
        'error': 'newer failure in local',
    }
    local_cache.rosdep_resources = {
        'last_update_time': t_3h.isoformat(),
        'sources': ['rosdep/base.yaml'],
        'provider_state': {
            'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_1h.isoformat()},
            'apt:debian:bookworm': {'status': 'ok', 'last_update_time': t_3h.isoformat()},
            'pip': {
                'numpy': {'status': 'ok', 'last_update_time': t_5h.isoformat()},
            },
        },
        'keys': {
            'foo-apt': {
                'raw': {'ubuntu': ['libfoo-dev'], 'debian': ['libfoo-dev']},
                'resolved': {
                    'ubuntu': {'noble': {'apt': {'packages': {'libfoo-dev': {'version': '2.0-local-newer'}}}}},
                    'debian': {'bookworm': {'apt': {'packages': {'libfoo-dev': {'version': '1.5-local-ok'}}}}},
                },
            },
            'python3-numpy': {
                'raw': {'ubuntu': {'pip': {'packages': ['numpy']}}},
                'resolved': {
                    'ubuntu': {'*': {'pip': {'packages': {'numpy': {'version': '1.24.0'}}}}},
                },
            },
        },
    }
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)

    # Remote cache (newer overall: latest ts = t_1h, still expired for min_update_delta=0!)
    remote_cache = DistributionCache('rolling', distribution_file_data=remote_dist_data, config=cfg)
    remote_merged_entry = {
        'version': '1.0.0-1',
        'README.md': trunc_readme,
        'CHANGELOG.rst': '1.0.0\n* remote',
    }
    set_truncation_entry(remote_merged_entry, 'README.md', trunc_meta)
    remote_cache.release_resources['pkg_merged'] = remote_merged_entry
    remote_cache.release_resources['pkg_remote_only'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_remote_only', '1.0.0'),
        'README.md': '# remote only',
        'CHANGELOG.rst': None,
    }
    remote_cache.source_repo_resources['repo_local_newer'] = _make_source_repo_cache(
        sha_r_old, pkg_name='p_ln', last_update_time=t_5h
    )
    remote_cache.source_repo_resources['repo_remote_newer'] = _make_source_repo_cache(
        sha_r_new, pkg_name='p_rn', last_update_time=t_1h
    )
    remote_cache.source_repo_resources['repo_fail_vs_ok'] = _make_source_repo_cache(
        sha_ok, pkg_name='p_ok', last_update_time=t_3h
    )
    remote_cache.failed_source_repos['repo_fail_both'] = {
        'url': 'https://github.com/org/fail_both.git',
        'version': 'rolling',
        'failed_at': t_5h.isoformat(),
        'error': 'older failure in remote',
    }
    remote_cache.rosdep_resources = {
        'last_update_time': t_2h.isoformat(),
        'sources': ['https://raw.githubusercontent.com/ros/rosdistro/master/rosdep/base.yaml'],
        'provider_state': {
            'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_5h.isoformat()},
            'apt:debian:bookworm': {'status': 'error', 'last_update_time': t_1h.isoformat(), 'error': '503'},
            'pip': {
                'numpy': {'status': 'ok', 'last_update_time': t_1h.isoformat()},
            },
        },
        'keys': {
            'foo-apt': {
                'raw': {'ubuntu': ['libfoo-dev'], 'debian': ['libfoo-dev']},
                'resolved': {
                    'ubuntu': {'noble': {'apt': {'packages': {'libfoo-dev': {'version': '1.0-remote-old'}}}}},
                    'debian': {'bookworm': {'apt': {'packages': {'libfoo-dev': {}}}}},
                },
            },
            'python3-numpy': {
                'raw': {'ubuntu': {'pip': {'packages': ['numpy']}}},
                'resolved': {
                    'ubuntu': {'*': {'pip': {'packages': {'numpy': {'version': '2.1.0'}}}}},
                },
            },
        },
    }
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    # Point distribution.yaml at an unreachable URL to prove cache-only never fetches it
    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['https://example.invalid/rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
            'distribution_type': 'ros2',
            'distribution_status': 'rolling',
            'python_version': 3,
        },
    })

    rel_calls, src_calls = [], []

    def fail_rel(*a, **kw):
        rel_calls.append(a)
        raise AssertionError('Unexpected release provider call')

    def fail_src(*a, **kw):
        src_calls.append(a)
        raise AssertionError('Unexpected source provider call')

    with patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('should not fetch distribution.yaml')), \
         patch('rosdistro.Distribution.default_manifest_providers', [fail_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fail_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git, \
         patch('rosdistro.manifest_provider.github.resolve_github_remote_refs', side_effect=AssertionError('should not call GraphQL')), \
         patch('rosdistro.rosdep_cache.build_rosdep_cache', side_effect=AssertionError('should not crawl rosdep')):
        caches = generate_distribution_caches(
            index_path,
            dist_names=['rolling'],
            config='extended',
            min_update_delta=0,
            cache_only=True,
            output_dir=str(local_dir),
        )
        # Also verify _get_cached_distribution returns allow_lazy_load=False
        dist, _ = _get_cached_distribution(get_index(path_to_url(index_path)), 'rolling', cache_dir=str(local_dir), cache_only=True)
        assert not dist._has_lazy_release_providers()
        assert dist.get_release_package_xml('pkg_missing') is None

    assert rel_calls == []
    assert src_calls == []
    mock_git.return_value.command.assert_not_called()

    merged = caches['rolling']
    # Release merge assertions
    assert merged.release_resources['pkg_merged']['package.xml'] == _pkg_xml('pkg_merged', '1.0.0')
    assert merged.release_resources['pkg_merged']['README.md'] == trunc_readme
    assert merged.release_resources['pkg_merged']['_truncation'] == {'README.md': trunc_meta}
    assert merged.release_resources['pkg_merged']['CHANGELOG.rst'] == '1.0.0\n* remote'
    assert merged.release_resources['pkg_local_only']['README.md'] == '# local only'
    assert merged.release_resources['pkg_remote_only']['README.md'] == '# remote only'
    assert 'pkg_missing' not in merged.release_resources

    # Source merge assertions (expired entries kept, newest chosen, branch mismatch rejected)
    assert merged.source_repo_resources['repo_local_newer'].ref() == sha_l_new
    assert merged.source_repo_resources['repo_remote_newer'].ref() == sha_r_new
    assert merged.source_repo_resources['repo_fail_vs_ok'].ref() == sha_ok
    assert 'repo_fail_vs_ok' not in merged.failed_source_repos
    assert merged.failed_source_repos['repo_fail_both']['error'] == 'newer failure in local'
    assert 'repo_missing' not in merged.source_repo_resources
    assert 'repo_branch_changed' not in merged.source_repo_resources

    # Rosdep offline merge assertions (newer suite + newer pip + ok beats newer error)
    assert merged.rosdep_resources['keys']['foo-apt']['resolved']['ubuntu']['noble']['apt']['packages']['libfoo-dev']['version'] == '2.0-local-newer'
    assert merged.rosdep_resources['keys']['foo-apt']['resolved']['debian']['bookworm']['apt']['packages']['libfoo-dev']['version'] == '1.5-local-ok'
    assert merged.rosdep_resources['provider_state']['apt:debian:bookworm']['status'] == 'ok'
    assert merged.rosdep_resources['keys']['python3-numpy']['resolved']['ubuntu']['*']['pip']['packages']['numpy']['version'] == '2.1.0'

    # REP-153 metadata synced from index
    assert merged.distribution_type == 'ros2'
    assert merged.distribution_status == 'rolling'
    assert merged.python_version == 3

    # Schema validation on written extended cache
    ext_json_path = local_dir / 'rolling-extended-cache.json'
    assert ext_json_path.exists()
    assert (local_dir / 'rolling-extended-cache.json.gz').exists()
    assert (local_dir / 'rolling-cache.yaml.gz').exists()
    validator.validate(json.loads(ext_json_path.read_text(encoding='utf-8')))

    out = capsys.readouterr().out
    assert 'Load cache for "rolling" (cache-only)' in out
    assert 'merged cache in cache-only mode' in out


def test_cache_only_single_cache_remote_pull_and_local_only_cli(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
    sha_remote = 'a' * 40
    dist_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                **_rel_stanza('my_pkg', '1.0.0-1'),
                **_src_stanza('https://example.com/my_repo.git'),
            },
        },
    }
    cfg = _extended_no_rosdep_config()
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('my_pkg'),
        'README.md': '# prebuilt remote',
        'CHANGELOG.rst': None,
    }
    remote_cache.source_repo_resources['my_repo'] = _make_source_repo_cache(
        sha_remote, pkg_name='my_pkg', last_update_time=expired
    )
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['https://example.invalid/rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    # 1. Cold remote pull via CLI `--cache-only` WITHOUT `--extended` still writes extended cache files!
    with patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('no dist fetch')), \
         patch('rosdistro.Distribution.default_manifest_providers', [lambda *a: (_ for _ in ()).throw(AssertionError('no rel'))]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: (_ for _ in ()).throw(AssertionError('no src'))]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        rc = build_cache_main([index_path, 'rolling', '--cache-only'])
    assert not rc
    mock_git.return_value.command.assert_not_called()
    assert (local_dir / 'rolling-extended-cache.json').exists()
    assert (local_dir / 'rolling-extended-cache.json.gz').exists()
    assert (local_dir / 'rolling-cache.yaml.gz').exists()
    reloaded = json.loads((local_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert reloaded['repositories']['my_repo']['metadata']['ref'] == sha_remote
    assert reloaded['repositories']['my_repo']['packages']['my_pkg']['release']['README.md'] == '# prebuilt remote'

    # 2. Local-only via CLI `--no-crawl --ignore-remote` keeps expired local data without touching remote
    with patch('rosdistro.distribution_cache_generator.get_distribution_cache', side_effect=AssertionError('no remote fetch')), \
         patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('no dist fetch')), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        rc = build_cache_main([index_path, 'rolling', '--no-crawl', '--ignore-remote'])
    assert not rc
    mock_git.return_value.command.assert_not_called()
    reloaded2 = json.loads((local_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert reloaded2['repositories']['my_repo']['metadata']['ref'] == sha_remote


def test_cache_only_preserves_older_cache_config_without_wiping_source_data(tmp_path, monkeypatch):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
    sha = 'b' * 40
    dist_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': _src_stanza('https://example.com/my_repo.git'),
        },
    }
    # Older remote cache config does NOT have README.md or launch_summaries enabled
    older_cfg = CacheConfig({
        'release_package_resources': {'package.xml': True},
        'source_package_resources': {'package.xml': True},
        'source_repo_metadata': {'stars': True},
        'rosdep': False,
    })
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=older_cfg)
    rc_entry = SourceRepositoryCache.from_ref(sha)
    rc_entry.set_stars(42)
    rc_entry.add('my_pkg', 'my_pkg', _pkg_xml('my_pkg'), 'package.xml')
    rc_entry.set_last_update_time(expired)
    remote_cache.source_repo_resources['my_repo'] = rc_entry
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['https://example.invalid/rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    # Passing config='extended' with cache_only=True must NOT call apply_config() or wipe source_repo_resources!
    with patch('rosdistro.distribution_cache_generator._get_dist_file_data', side_effect=AssertionError('no dist fetch')), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], config='extended', cache_only=True, output_dir=str(local_dir)
        )
    mock_git.return_value.command.assert_not_called()

    cache = caches['rolling']
    assert 'my_repo' in cache.source_repo_resources
    assert cache.source_repo_resources['my_repo'].ref() == sha
    assert cache.source_repo_resources['my_repo'].stars() == 42
    # Config truthfully reflects what was actually crawled in the prebuilt cache
    assert cache.is_source_resource_crawled('package.xml', pkg_name='my_pkg') is True
    assert cache.is_source_resource_crawled('README.md', pkg_name='my_pkg') is False
    dist, _ = _get_cached_distribution(
        get_index(path_to_url(index_path)), 'rolling', cache_dir=str(local_dir), cache_only=True
    )
    with pytest.raises(ResourceNotCrawledError):
        dist.get_source_resource('my_pkg', 'README.md', require_crawled=True)


def test_cache_only_mixed_v2_v3_and_error_handling(tmp_path, monkeypatch, capsys):
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    dist_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'pkg_a': _rel_stanza('pkg_a', '1.0.0-1'),
            'pkg_b': {
                **_rel_stanza('pkg_b', '1.0.0-1'),
                **_src_stanza('https://example.com/pkg_b.git'),
            },
        },
    }
    v2_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.minimal())
    v2_cache.release_resources['pkg_a'] = {'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_a')}

    v3_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=_extended_no_rosdep_config())
    v3_cache.release_resources['pkg_b'] = {
        'version': '1.0.0-1', 'package.xml': _pkg_xml('pkg_b'), 'README.md': '# pkg_b', 'CHANGELOG.rst': None,
    }
    v3_cache.source_repo_resources['pkg_b'] = _make_source_repo_cache(
        'c' * 40, pkg_name='pkg_b', last_update_time=datetime.datetime.now(datetime.timezone.utc)
    )

    # 1. Local v2 + Remote v3 -> merged keeps both pkg_a and pkg_b + source repo
    _write_legacy_cache_gz(local_dir / 'rolling-cache.yaml.gz', v2_cache)
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, v3_cache)

    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['https://example.invalid/rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
        'missing_distro': {
            'distribution': ['https://example.invalid/missing/distribution.yaml'],
        },
    })

    caches = generate_distribution_caches(
        index_path, dist_names=['rolling'], cache_only=True, output_dir=str(local_dir)
    )
    assert caches['rolling'].release_resources['pkg_a']['package.xml'] == _pkg_xml('pkg_a')
    assert caches['rolling'].release_resources['pkg_b']['README.md'] == '# pkg_b'
    assert caches['rolling'].source_repo_resources['pkg_b'].ref() == 'c' * 40

    # 2. Local v3 + Remote v2 -> merged keeps v3 source repo and fills pkg_a from remote v2
    remote_v2_dir = tmp_path / 'remote_v2'
    remote_v2_dir.mkdir()
    remote_v2_gz = remote_v2_dir / 'rolling-cache.yaml.gz'
    _write_legacy_cache_gz(remote_v2_gz, v2_cache)
    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', v3_cache)
    (local_dir / 'rolling-extended-cache.json').unlink(missing_ok=True)
    v2_remote_index = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['https://example.invalid/rolling/distribution.yaml'],
            'distribution_cache': path_to_url(str(remote_v2_gz)),
        },
    }, filename='v2-remote-index.yaml')
    caches_rev = generate_distribution_caches(
        v2_remote_index, dist_names=['rolling'], cache_only=True, output_dir=str(local_dir)
    )
    assert caches_rev['rolling'].release_resources['pkg_a']['package.xml'] == _pkg_xml('pkg_a')
    assert caches_rev['rolling'].source_repo_resources['pkg_b'].ref() == 'c' * 40

    # 3. Contradictory flag combinations fail fast with ValueError / CLI exit 1
    with pytest.raises(ValueError, match='Cannot combine preclean and cache_only'):
        generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, cache_only=True)
    assert build_cache_main([index_path, 'rolling', '--preclean', '--cache-only']) == 1
    assert 'Cannot combine preclean and cache_only' in capsys.readouterr().err

    with pytest.raises(ValueError, match='Cannot combine ignore_local, ignore_remote, and cache_only'):
        generate_distribution_caches(
            index_path, dist_names=['rolling'], ignore_local=True, ignore_remote=True, cache_only=True
        )
    assert build_cache_main([index_path, 'rolling', '--ignore-local', '--ignore-remote', '--cache-only']) == 1

    # 4. Neither local nor remote cache available -> RuntimeError / CLI exit 1, no empty file written,
    #    while valid sibling distro in the same multi-distro run is still written.
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    with pytest.raises(RuntimeError, match='No local or remote cache available for "missing_distro"'):
        generate_distribution_caches(
            index_path, dist_names=['rolling', 'missing_distro'], cache_only=True, output_dir=str(out_dir)
        )
    assert (out_dir / 'rolling-extended-cache.json.gz').exists()
    assert not (out_dir / 'missing_distro-cache.yaml').exists()
    assert not (out_dir / 'missing_distro-extended-cache.json').exists()
    assert build_cache_main([index_path, 'missing_distro', '--cache-only']) == 1
    assert 'No local or remote cache available for "missing_distro"' in capsys.readouterr().err


def test_merge_caches_and_merge_rosdep_offline_non_mutation_and_mirror_isolation():
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    t_old = (now_utc - datetime.timedelta(hours=4)).isoformat()
    t_new = (now_utc - datetime.timedelta(hours=1)).isoformat()

    dist_data = {
        'type': 'distribution',
        'version': 2,
        'release_platforms': {'ubuntu': ['noble']},
        'repositories': {
            'my_repo': _src_stanza('https://example.com/my_repo.git'),
        },
    }
    dist_file = DistributionFile('rolling', dist_data)
    cfg = _extended_no_rosdep_config()

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    local_cache.source_repo_resources['my_repo'] = _make_source_repo_cache(
        'd' * 40, pkg_name='my_pkg', last_update_time=now_utc - datetime.timedelta(hours=4)
    )
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache.source_repo_resources['my_repo'] = _make_source_repo_cache(
        'e' * 40, pkg_name='my_pkg', last_update_time=now_utc - datetime.timedelta(hours=1)
    )

    local_snap = copy.deepcopy(local_cache.get_data(version=3))
    remote_snap = copy.deepcopy(remote_cache.get_data(version=3))

    merged = DistributionCache.merge_caches(local_cache, remote_cache)
    assert merged.source_repo_resources['my_repo'].ref() == 'e' * 40
    assert local_cache.get_data(version=3) == local_snap
    assert remote_cache.get_data(version=3) == remote_snap
    assert DistributionCache.merge_caches(None, None) is None
    assert DistributionCache.merge_caches(local_cache, None) is not local_cache
    assert DistributionCache.merge_caches(None, remote_cache) is not remote_cache

    # merge_rosdep_caches_offline: mirror mismatch isolates apt/pip, limit base backfills extra keys
    primary_rosdep = {
        'last_update_time': t_new,
        'sources': ['rosdep/base.yaml'],
        'provider_state': {
            'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_old},
            'pip': {'numpy': {'status': 'ok', 'last_update_time': t_old}},
        },
        'keys': {
            'k1': {
                'raw': {'ubuntu': ['libk1']},
                'resolved': {
                    'ubuntu': {
                        'noble': {'apt': {'packages': {'libk1': {'version': '1.0-mirror-a'}}}},
                        '*': {'pip': {'packages': {'numpy': {'version': '1.0-pypi-a'}}}},
                    },
                },
            },
        },
    }
    secondary_rosdep = {
        'last_update_time': t_old,
        'sources': ['rosdep/base.yaml'],
        'provider_state': {
            'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_new},
            'pip': {'numpy': {'status': 'ok', 'last_update_time': t_new}},
        },
        'keys': {
            'k1': {
                'raw': {'ubuntu': ['libk1']},
                'resolved': {
                    'ubuntu': {
                        'noble': {'apt': {'packages': {'libk1': {'version': '9.9-mirror-b'}}}},
                        '*': {'pip': {'packages': {'numpy': {'version': '9.9-pypi-b'}}}},
                    },
                },
            },
            'k2_extra': {
                'raw': {'ubuntu': ['libk2']},
                'resolved': {
                    'ubuntu': {'noble': {'apt': {'packages': {'libk2': {'version': '2.0'}}}}},
                },
            },
        },
    }
    merged_rosdep = merge_rosdep_caches_offline(
        primary_rosdep,
        secondary_rosdep,
        distribution_file=dist_file,
        primary_config={
            'limit': 1,
            'ubuntu_base_url': 'http://mirror-a.example/ubuntu',
            'pypi_base_url': 'https://pypi-a.example/pypi',
        },
        secondary_config={
            'limit': None,
            'ubuntu_base_url': 'http://mirror-b.example/ubuntu',
            'pypi_base_url': 'https://pypi-b.example/pypi',
        },
    )
    # Mirror mismatch: k1 must keep mirror-a / pypi-a even though mirror-b / pypi-b had newer timestamps
    assert merged_rosdep['keys']['k1']['resolved']['ubuntu']['noble']['apt']['packages']['libk1']['version'] == '1.0-mirror-a'
    assert merged_rosdep['keys']['k1']['resolved']['ubuntu']['*']['pip']['packages']['numpy']['version'] == '1.0-pypi-a'
    # Base had explicit limit=1 -> extra key k2_extra backfilled from secondary
    assert 'k2_extra' in merged_rosdep['keys']

    # Compatible mirrors DO overlay newer apt and pip enrichment from secondary!
    merged_compat = merge_rosdep_caches_offline(
        primary_rosdep,
        secondary_rosdep,
        distribution_file=dist_file,
        primary_config={'limit': None},
        secondary_config={'limit': None},
    )
    assert merged_compat['keys']['k1']['resolved']['ubuntu']['noble']['apt']['packages']['libk1']['version'] == '9.9-mirror-b'
    assert merged_compat['keys']['k1']['resolved']['ubuntu']['*']['pip']['packages']['numpy']['version'] == '9.9-pypi-b'
    assert 'k2_extra' not in merged_compat['keys']


def test_merge_failed_release_packages_rules(tmp_path, monkeypatch):
    validator = _load_validator()
    local_dir = tmp_path / 'local'
    remote_dir = tmp_path / 'remote'
    local_dir.mkdir()
    remote_dir.mkdir()
    monkeypatch.chdir(local_dir)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh_older = now_utc - datetime.timedelta(minutes=25)
    fresh_newer = now_utc - datetime.timedelta(minutes=5)

    def _rel_stanza(url, pkgs, version='1.0.0-1'):
        return {
            'release': {
                'packages': pkgs,
                'tags': {'release': 'release/rolling/{package}/{version}'},
                'url': url,
                'version': version,
            }
        }

    repos = {
        'repo_remote_ok': _rel_stanza('https://example.com/ok-release.git', ['pkg_remote_ok']),
        'repo_dead_remote': _rel_stanza('https://example.com/dead-release.git', ['pkg_dead_remote', 'pkg_ok_sibling']),
        'repo_failed_both': _rel_stanza('https://example.com/both-release.git', ['pkg_failed_both']),
    }
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': repos}
    cfg = CacheConfig({
        'release_package_resources': {'package.xml': True},
        'source_package_resources': {},
        'source_repo_metadata': {},
        'failure_retry_delta': 3600,
    })

    local_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
    remote_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)

    # 1. Local failed, remote succeeded -> remote wins and failure is cleared.
    local_cache.record_release_package_failure(
        'pkg_remote_ok', 'https://example.com/ok-release.git', '1.0.0-1',
        tag='release/rolling/pkg_remote_ok/1.0.0-1',
        error='transient local error', failed_at=fresh_newer,
    )
    remote_cache.release_resources['pkg_remote_ok'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_remote_ok', '1.0.0'),
    }

    # 2. Multi-package repo: sibling succeeds locally while dead pkg only failed in remote -> inherited.
    local_cache.release_resources['pkg_ok_sibling'] = {
        'version': '1.0.0-1',
        'package.xml': _pkg_xml('pkg_ok_sibling', '1.0.0'),
    }
    remote_cache.record_release_package_failure(
        'pkg_dead_remote', 'https://example.com/dead-release.git', '1.0.0-1',
        tag='release/rolling/pkg_dead_remote/1.0.0-1',
        error='404 Not Found', permanent=True, failed_at=fresh_newer,
    )

    # 3. Failed in both -> keeps newer failed_at.
    local_cache.record_release_package_failure(
        'pkg_failed_both', 'https://example.com/both-release.git', '1.0.0-1',
        tag='release/rolling/pkg_failed_both/1.0.0-1',
        error='older local error', failed_at=fresh_older,
    )
    remote_cache.record_release_package_failure(
        'pkg_failed_both', 'https://example.com/both-release.git', '1.0.0-1',
        tag='release/rolling/pkg_failed_both/1.0.0-1',
        error='newer remote error', failed_at=fresh_newer,
    )

    _write_extended_cache_gz(local_dir / 'rolling-extended-cache.json.gz', local_cache)
    remote_gz = remote_dir / 'rolling-extended-cache.json.gz'
    _write_extended_cache_gz(remote_gz, remote_cache)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data), encoding='utf-8')
    index_path = _write_index(tmp_path, {
        'rolling': {
            'distribution': ['rolling/distribution.yaml'],
            'extended_distribution_cache': path_to_url(str(remote_gz)),
        },
    })

    rel_calls = []

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        rel_calls.append(pkg_name)
        return _pkg_xml(pkg_name, '1.0.0')

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        caches = generate_distribution_caches(
            index_path, dist_names=['rolling'], config=cfg, include_source=False, use_pigz=False,
        )

    merged = caches['rolling']
    # Dead packages were skipped via cached_failure; working packages came from local/remote cache.
    assert rel_calls == []
    assert 'pkg_remote_ok' in merged.release_resources
    assert 'pkg_remote_ok' not in merged.failed_release_packages
    assert 'pkg_ok_sibling' in merged.release_resources
    assert 'pkg_ok_sibling' not in merged.failed_release_packages
    assert 'pkg_dead_remote' in merged.failed_release_packages
    assert merged.failed_release_packages['pkg_dead_remote']['error'] == '404 Not Found'
    assert merged.failed_release_packages['pkg_failed_both']['error'] == 'newer remote error'
    validator.validate(merged.get_data(version=3))

    # Offline merge follows the exact same rules (success beats failure; newest failed_at wins).
    offline_merged = DistributionCache.merge_caches(local_cache, remote_cache)
    assert 'pkg_remote_ok' in offline_merged.release_resources
    assert 'pkg_remote_ok' not in offline_merged.failed_release_packages
    assert 'pkg_ok_sibling' in offline_merged.release_resources
    assert offline_merged.failed_release_packages['pkg_dead_remote']['error'] == '404 Not Found'
    assert offline_merged.failed_release_packages['pkg_failed_both']['error'] == 'newer remote error'
    validator.validate(offline_merged.get_data(version=3))


