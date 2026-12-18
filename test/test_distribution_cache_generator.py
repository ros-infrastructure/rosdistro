import copy
import datetime
import gzip
import json
import logging
import os
import shutil
import subprocess
from unittest.mock import Mock, patch

from jsonschema import ValidationError
import pytest
import yaml

from rosdistro import (
    CacheConfig,
    CachedManifestProvider,
    CachedSourceManifestProvider,
    Distribution,
    DistributionCache,
    compress_gzip,
    decompress_gzip,
    distribution_cache_generator as dcg,
    get_cached_distribution,
    get_index,
    load_cache_data,
    load_cache_yaml,
)
from rosdistro.cli.rosdistro_build_cache import main as build_cache_main, parse_args
from rosdistro.common import format_utc_timestamp, parse_iso_timestamp, path_to_url
from rosdistro.distribution_cache_generator import (
    _find_local_cache_file,
    _project_source_repo_cache,
    generate_distribution_cache,
    generate_distribution_caches,
    write_distribution_cache,
)
from rosdistro.manifest_provider.sanitize import set_truncation_entry, truncate_doc_with_metadata
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.source_repository_cache import SourceRepositoryCache
from rosdistro.source_repository_specification import SourceRepositorySpecification

from .helpers import (
    init_git_repo,
    load_validator,
    make_source_repo_cache,
    pkg_xml,
    validate_cache_data,
    write_index_and_distros,
)


def _sample_dist_file_data():
    return {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                'source': {'type': 'git', 'url': 'https://example.com/my_repo.git', 'version': 'main'},
                'release': {
                    'packages': ['my_pkg'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://example.com/my_repo-release.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }


def _write_multi_distro_index(tmp_path, distros):
    distros_dict = {}
    for dist_name, pkg_name in distros.items():
        distros_dict[dist_name] = {
            f'{pkg_name}_repo': {
                'source': {'type': 'git', 'url': f'https://github.com/org/{pkg_name}.git', 'version': 'main'},
                'release': {
                    'packages': [pkg_name],
                    'tags': {'release': f'release/{dist_name}/{{package}}/{{version}}'},
                    'url': f'https://github.com/org/{pkg_name}-release.git',
                    'version': '1.0.0-1',
                },
            },
        }
    return write_index_and_distros(tmp_path, distros_dict)


def _make_source_cache_for_pkg(pkg_name, sha):
    rc = make_source_repo_cache(
        ref=sha, stars=5, description=f'{pkg_name} repo', tags=['ros2'],
        last_commit_time='2026-04-01T12:00:00Z', contributing='# Contributing', readme='# Root README',
    )
    for res_name, val in (
        ('package.xml', pkg_xml(pkg_name, fmt=2)),
        ('README.md', f'# {pkg_name}'),
        ('CHANGELOG.rst', '1.0.0\n* init'),
        ('launch_files', []), ('msg_files', []), ('srv_files', []), ('action_files', []),
        ('msg_definitions', {}), ('srv_definitions', {}), ('action_definitions', {}),
        ('plugin_definitions', {}), ('launch_summaries', {}),
    ):
        rc.add(pkg_name, pkg_name, val, res_name)
    return rc


def _std_rel_provider(calls=None, version='1.0.0'):
    def _rel(dist_name, _repo, pkg_name, filepath='package.xml'):
        if calls is not None:
            calls.append((dist_name, pkg_name, filepath))
        return pkg_xml(pkg_name, version, fmt=2) if filepath == 'package.xml' else f'# {pkg_name} {filepath}'
    return _rel


def _std_src_provider(calls=None, sha='a' * 40):
    def _src(repo, filepaths=None, metadata=None):
        pkg_name = repo.name[:-len('_repo')] if repo.name.endswith('_repo') else repo.name
        if calls is not None:
            calls.append(pkg_name)
        return _make_source_cache_for_pkg(pkg_name, sha)
    return _src


def _pin_generated_at(ext_json, ext_gz, pinned_ts):
    on_disk = json.loads(ext_json.read_text(encoding='utf-8'))
    on_disk['generated_at'] = pinned_ts
    pinned_bytes = json.dumps(on_disk, separators=(',', ':'), sort_keys=True, ensure_ascii=False).encode('utf-8')
    ext_json.write_bytes(pinned_bytes)
    ext_gz.write_bytes(compress_gzip(pinned_bytes))
    return pinned_bytes


@pytest.mark.parametrize('cached_ver,expected_entry', [
    ('1.0.0-1', {'version': '1.2.3-1'}),
    ('1.2.3-1', {'version': '1.2.3-1', 'package.xml': 'old_xml'}),
])
@patch('rosdistro.distribution_cache_generator._get_cached_distribution')
def test_generate_distribution_cache_version_invalidation_and_match(mock_get_cached, cached_ver, expected_entry):
    mock_dist, mock_cache = Mock(), Mock()
    mock_dist.release_packages = {'test_pkg': Mock(repository_name='test_repo')}
    mock_repo = Mock()
    mock_repo.release_repository.version = '1.2.3-1'
    mock_dist.repositories = {'test_repo': mock_repo}
    mock_dist.get_release_package_xml.return_value = pkg_xml('test_pkg', '1.2.3', fmt=2)
    mock_dist.get_release_resource.return_value = 'dummy'
    mock_cache.release_resources = {'test_pkg': {'version': cached_ver, 'package.xml': 'old_xml'}}
    mock_get_cached.return_value = (mock_dist, mock_cache)

    generate_distribution_cache(Mock(), 'distro_name')
    assert mock_cache.release_resources['test_pkg'] == expected_entry


def test_source_repository_cache_last_update_time():
    rc = SourceRepositoryCache.from_ref('abc1234')
    assert rc.last_update_time() is None and '_last_update_time' not in rc.get_data(version=3)

    rc.add('pkg_a', 'pkg_a', '<package/>', 'package.xml', increment_update_time=False)
    assert rc.last_update_time() is None and '_last_update_time' not in rc.get_data(version=3)

    rc.add('pkg_a', 'pkg_a', '<package/>', 'package.xml', increment_update_time=True)
    assert isinstance(rc.last_update_time(), datetime.datetime)
    assert isinstance(rc.get_data(version=3)['_last_update_time'], str)
    assert '_last_update_time' not in rc.get_package_resources('pkg_a') and list(rc) == ['pkg_a']
    assert SourceRepositoryCache(dict(rc.get_data(version=3))).last_update_time() == rc.last_update_time()


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_update_distribution_ttl_and_hash_validation(mock_git):
    dist_data = _sample_dist_file_data()

    def _make_cache(age):
        c = DistributionCache('rolling', distribution_file_data=dist_data)
        rc = SourceRepositoryCache.from_ref('deadbeef')
        rc.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
        ts = datetime.datetime.now(datetime.timezone.utc) - age
        rc.set_last_update_time(ts)
        c.source_repo_resources['my_repo'] = rc
        return c, ts

    # 1. Recent entry skips git ls-remote and preserves _last_update_time
    c_recent, recent_ts = _make_cache(datetime.timedelta(minutes=10))
    c_recent.update_distribution([dist_data])
    mock_git.return_value.command.assert_not_called()
    assert c_recent.source_repo_resources['my_repo'].last_update_time() == recent_ts

    # 2. Expired entry with matching remote hash refreshes _last_update_time -> subsequent update skips
    c_same, _ = _make_cache(datetime.timedelta(hours=2))
    mock_git.return_value.command.return_value = {'returncode': 0, 'output': 'deadbeef\trefs/heads/main'}
    before = datetime.datetime.now(datetime.timezone.utc)
    c_same.update_distribution([dist_data])
    mock_git.return_value.command.assert_called_once_with('ls-remote', 'https://example.com/my_repo.git', 'main')
    refreshed = c_same.source_repo_resources['my_repo'].last_update_time()
    assert refreshed >= before
    c_same.update_distribution([dist_data])
    mock_git.return_value.command.assert_called_once()
    assert c_same.source_repo_resources['my_repo'].last_update_time() == refreshed

    # 3. Expired entry with different remote hash is dropped
    mock_git.reset_mock()
    c_diff, _ = _make_cache(datetime.timedelta(hours=2))
    mock_git.return_value.command.return_value = {'returncode': 0, 'output': 'cafebabe\trefs/heads/main'}
    c_diff.update_distribution([dist_data])
    mock_git.return_value.command.assert_called_once_with('ls-remote', 'https://example.com/my_repo.git', 'main')
    assert 'my_repo' not in c_diff.source_repo_resources


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_schema_validation_and_json_roundtrip(mock_git):
    dist_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_data)
    cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1', 'package.xml': '<package format="2"><name>my_pkg</name></package>',
        'README.md': '# my_pkg', 'CHANGELOG.rst': 'Changelog',
    }
    rc = make_source_repo_cache(
        ref='deadbeef', stars=42, description='Test repository', tags=['ros2', 'test'],
        last_commit_time='2026-04-01T12:00:00Z', contributing='# Contributing Guide', readme='# Repo Root README',
    )
    for k, v in (
        ('package.xml', '<package format="2"><name>my_pkg</name></package>'),
        ('README.md', '# my_pkg'), ('CHANGELOG.rst', 'Changelog'),
        ('launch_files', ['launch/my_pkg.launch.py']), ('msg_files', ['msg/MyMsg.msg']),
        ('srv_files', ['srv/MySrv.srv']), ('action_files', ['action/MyAction.action']),
    ):
        rc.add('my_pkg', 'src/my_pkg', v, k)
    cache.source_repo_resources['my_repo'] = rc

    tar_rc = SourceRepositoryCache.from_ref(None)
    tar_rc.add('tar_pkg', 'tar_pkg-1.0', '<package format="2"><name>tar_pkg</name></package>', 'package.xml')
    cache.source_repo_resources['tar_repo'] = tar_rc
    cache.record_source_repo_failure('broken_repo', 'https://github.com/example/broken_repo.git', 'humble', error='HTTP Error 404', permanent=True)

    in_memory = cache.get_data(version=3)
    assert 'source_failure' in in_memory['repositories']['broken_repo']
    assert 'failed_source_repos' not in in_memory and 'failed_source_repos' not in cache.get_legacy_data(include_source=True)
    validate_cache_data(in_memory)

    loaded = json.loads(json.dumps(in_memory, allow_nan=False))
    validate_cache_data(loaded)
    reloaded = DistributionCache('rolling', data=loaded)
    assert isinstance(reloaded.source_repo_resources['my_repo'].last_update_time(), datetime.datetime)
    assert 'broken_repo' in reloaded.failed_source_repos
    reloaded.update_distribution([dist_data])
    mock_git.return_value.command.assert_not_called()
    assert 'my_repo' in reloaded.source_repo_resources
    assert 'tar_repo' not in reloaded.source_repo_resources and 'broken_repo' not in reloaded.failed_source_repos


def test_distribution_cache_v2_migration_and_warm_apply_config():
    dist_data = _sample_dist_file_data()
    xml = pkg_xml('my_pkg', fmt=2)
    v2_input = {
        'type': 'cache', 'version': 2, 'name': 'rolling',
        'distribution_file': copy.deepcopy(dist_data),
        'release_package_xmls': {'my_pkg': xml},
        'source_repo_package_xmls': {'my_repo': {'_ref': 'deadbeef', 'my_pkg': ['src/my_pkg', xml]}},
    }
    cache = DistributionCache('rolling', data=v2_input)
    assert 'release_resources' not in v2_input
    assert cache.version == 3 and cache.release_resources['my_pkg'] == {'package.xml': xml, 'version': '1.0.0-1'}
    assert cache.source_repo_resources['my_repo'].get_package_resources('my_pkg') == {'package_path': 'src/my_pkg', 'package.xml': xml}
    validate_cache_data(cache.get_data(version=3))

    # Untruncated README survives max_lines increase; truncated README is dropped
    cache.apply_config(CacheConfig({'release_package_resources': {'README.md': {'max_lines': 15}}}))
    cache.release_resources['my_pkg']['README.md'] = 'short readme'
    cache.apply_config(CacheConfig({'release_package_resources': {'README.md': {'max_lines': 50}}}))
    assert cache.release_resources['my_pkg']['README.md'] == 'short readme'

    cache.release_resources['my_pkg']['README.md'] = '\n'.join(f'line {i}' for i in range(50))
    cache.release_resources['my_pkg']['_truncation'] = {'README.md': {'kept_lines': 50, 'total_lines': 80}}
    cache.apply_config(CacheConfig({'release_package_resources': {'README.md': {'max_lines': 100}}}))
    assert cache.release_resources['my_pkg']['package.xml'] == xml
    assert 'README.md' not in cache.release_resources['my_pkg'] and '_truncation' not in cache.release_resources['my_pkg']


@patch('rosdistro.distribution_cache_generator.generate_distribution_cache')
@patch('rosdistro.distribution_cache_generator.get_index')
def test_cli_build_cache_writes_both_legacy_and_extended_files(mock_get_index, mock_gen_cache, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_file = tmp_path / 'cache_config.yaml'
    config_file.write_text(yaml.safe_dump({
        'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 50}, 'LICENSE': True},
        'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 50}},
        'source_repo_metadata': {'stars': True},
    }))
    xml = pkg_xml('my_pkg', fmt=2)
    cache = DistributionCache('rolling', distribution_file_data=_sample_dist_file_data(), config=CacheConfig.from_file(str(config_file)))
    cache.release_resources['my_pkg'] = {'version': '1.0.0-1', 'package.xml': xml, 'README.md': '# my_pkg', 'LICENSE': None}
    rc = make_source_repo_cache(ref='deadbeef', stars=99)
    rc.add('my_pkg', 'src/my_pkg', xml, 'package.xml')
    cache.source_repo_resources['my_repo'] = rc
    mock_get_index.return_value = Mock(distributions={'rolling': {}})
    mock_gen_cache.return_value = cache

    assert not build_cache_main(['index.yaml', 'rolling'])
    assert (tmp_path / 'rolling-cache.yaml').exists() and (tmp_path / 'rolling-cache.yaml.gz').exists()
    assert not (tmp_path / 'rolling-extended-cache.json').exists() and not (tmp_path / 'rolling-extended-cache.json.gz').exists()

    assert not build_cache_main(['index.yaml', 'rolling', '--config', str(config_file)])
    legacy = yaml.safe_load((tmp_path / 'rolling-cache.yaml').read_text())
    assert legacy['version'] == 2 and legacy['release_package_xmls'] == {'my_pkg': xml} and legacy['source_repo_package_xmls'] == {}

    ext = json.loads((tmp_path / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert ext == json.loads(decompress_gzip((tmp_path / 'rolling-extended-cache.json.gz').read_bytes()).decode('utf-8'))
    validate_cache_data(ext)
    assert ext['config']['release_package_resources']['LICENSE']['enabled'] is True
    assert ext['repositories']['my_repo']['packages']['my_pkg']['release']['LICENSE'] is None


@patch('rosdistro.distribution_cache_generator._get_cached_distribution')
@patch('rosdistro.distribution_cache.Git')
def test_doc_only_repo_crawl_and_update_distribution(mock_git, mock_get_cached):
    mock_dist, mock_cache = Mock(), Mock()
    mock_dist.release_packages = {}
    mock_dist.repositories = {
        'a_src_repo': Mock(source_repository=Mock(), doc_repository=None),
        'b_doc_only_repo': Mock(source_repository=None, doc_repository=Mock()),
        'c_release_only_repo': Mock(source_repository=None, doc_repository=None),
    }
    mock_get_cached.return_value = (mock_dist, mock_cache)

    generate_distribution_cache(Mock(), 'rolling', include_source=True)
    assert sorted(c.args[0] for c in mock_dist.get_source_repo_resources.call_args_list) == ['a_src_repo', 'b_doc_only_repo']

    mock_dist.get_source_repo_resources.reset_mock()
    generate_distribution_cache(Mock(), 'rolling', include_source=True, config={'fallback_src_to_doc': False})
    assert [c.args[0] for c in mock_dist.get_source_repo_resources.call_args_list] == ['a_src_repo']

    # update_distribution on doc-only repo
    doc_dist = {
        'type': 'distribution', 'version': 2,
        'repositories': {'soar_ros': {'doc': {'type': 'git', 'url': 'https://example.com/soar_ros.git', 'version': 'main'}}},
    }
    cache = DistributionCache('rolling', distribution_file_data=doc_dist)
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('soar_ros', '', '<package><name>soar_ros</name></package>', 'package.xml')
    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    rc.set_last_update_time(expired)
    cache.source_repo_resources['soar_ros'] = rc

    mock_git.return_value.command.return_value = {'returncode': 0, 'output': 'deadbeef\trefs/heads/main'}
    cache.update_distribution([doc_dist])
    mock_git.return_value.command.assert_called_once_with('ls-remote', 'https://example.com/soar_ros.git', 'main')
    assert 'soar_ros' in cache.source_repo_resources and cache.source_repo_resources['soar_ros'].last_update_time() > expired

    cache.source_repo_resources['soar_ros'].set_last_update_time(expired)
    mock_git.return_value.command.reset_mock()
    mock_git.return_value.command.return_value = {'returncode': 0, 'output': 'cafebabe\trefs/heads/main'}
    cache.update_distribution([doc_dist])
    assert 'soar_ros' not in cache.source_repo_resources

    cache.source_repo_resources['soar_ros'] = rc
    cache.apply_config({'source_package_resources': {'package.xml': True}, 'fallback_src_to_doc': False})
    assert 'soar_ros' not in cache.source_repo_resources
    cache.source_repo_resources['soar_ros'] = rc
    mock_git.return_value.command.reset_mock()
    cache.update_distribution([doc_dist])
    mock_git.return_value.command.assert_not_called()
    assert 'soar_ros' not in cache.source_repo_resources


def test_generate_distribution_caches_output_dir_ordering_and_restart_reuse(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a', 'distro_b': 'pkg_b', 'distro_c': 'pkg_c'})

    def _fake_gen(_index, dist_name, **_kw):
        return DistributionCache(dist_name, distribution_file_data=yaml.safe_load((tmp_path / dist_name / 'distribution.yaml').read_text()))

    with patch('rosdistro.distribution_cache_generator.generate_distribution_cache', side_effect=_fake_gen):
        assert list(generate_distribution_caches(index_path, dist_names=['distro_a']).keys()) == ['distro_a']
    assert not (tmp_path / 'distro_a-cache.yaml').exists()

    out_dir, events, real_write = tmp_path / 'cache_out', [], dcg.write_distribution_cache
    with patch('rosdistro.distribution_cache_generator.generate_distribution_cache', side_effect=lambda i, d, **kw: (events.append(('generate', d)), _fake_gen(i, d, **kw))[1]), \
            patch('rosdistro.distribution_cache_generator.write_distribution_cache', side_effect=lambda d, c, **kw: (events.append(('write', d)), real_write(d, c, **kw))[1]):
        generate_distribution_caches(index_path, dist_names=['distro_a', 'distro_b', 'distro_c'], config='extended', output_dir=str(out_dir))
    assert events == [('generate', 'distro_a'), ('write', 'distro_a'), ('generate', 'distro_b'), ('write', 'distro_b'), ('generate', 'distro_c'), ('write', 'distro_c')]
    for d in ('distro_a', 'distro_b', 'distro_c'):
        assert (out_dir / f'{d}-cache.yaml').exists() and (out_dir / f'{d}-extended-cache.json').exists() and not (tmp_path / f'{d}-cache.yaml').exists()

    # Restart reuses output_dir files
    out_dir_2, rel_calls, src_calls = tmp_path / 'cache_out_restart', [], []
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider(rel_calls)]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(src_calls)]):
        generate_distribution_caches(index_path, dist_names=['distro_a'], config='extended', output_dir=str(out_dir_2))
    assert len(rel_calls) == 3 and src_calls == ['pkg_a']

    rel_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider(rel_calls)]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(src_calls)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        generate_distribution_caches(index_path, dist_names=['distro_a', 'distro_b'], config='extended', output_dir=str(out_dir_2))
    assert [c[0] for c in rel_calls] == ['distro_b'] * 3 and src_calls == ['pkg_b']
    mock_git.return_value.command.assert_not_called()
    assert (out_dir_2 / 'distro_b-extended-cache.json').exists()


def test_cli_build_cache_incremental_write_crash_recovery_and_strict_error_isolation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a', 'distro_b': 'pkg_b', 'distro_c': 'pkg_c'})

    # 1. Crash during distro_b leaves distro_a intact on disk; restart skips distro_a
    distro_a_seen = {}

    def crash_rel(dist_name, _repo, pkg_name, filepath='package.xml'):
        if dist_name == 'distro_b':
            for ext in ('-cache.yaml', '-cache.yaml.gz', '-extended-cache.json', '-extended-cache.json.gz'):
                distro_a_seen[ext] = (tmp_path / f'distro_a{ext}').exists()
            raise KeyboardInterrupt('simulated crash')
        return pkg_xml(pkg_name, fmt=2) if filepath == 'package.xml' else f'# {pkg_name}'

    with patch('rosdistro.Distribution.default_manifest_providers', [crash_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha='1' * 40)]):
        with pytest.raises(KeyboardInterrupt, match='simulated crash'):
            build_cache_main([index_path, 'distro_a', 'distro_b', '--extended'])

    assert all(distro_a_seen.values()) and not (tmp_path / 'distro_b-extended-cache.json').exists()
    ext_a = json.loads((tmp_path / 'distro_a-extended-cache.json').read_text(encoding='utf-8'))
    validate_cache_data(ext_a)
    assert 'release' in ext_a['repositories']['pkg_a_repo']['packages']['pkg_a']

    rel_calls, src_calls = [], []
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider(rel_calls)]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(src_calls, sha='2' * 40)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        assert not build_cache_main([index_path, 'distro_a', 'distro_b', '--extended'])
    assert [c[0] for c in rel_calls] == ['distro_b'] * 3 and src_calls == ['pkg_b']
    mock_git.return_value.command.assert_not_called()
    validate_cache_data(json.loads((tmp_path / 'distro_b-extended-cache.json').read_text(encoding='utf-8')))

    # 2. --strict error in distro_b still writes distro_a and distro_c and returns rc=1
    err_dir = tmp_path / 'strict_err'
    err_dir.mkdir()
    monkeypatch.chdir(err_dir)

    def fail_b(dist_name, _repo, pkg_name, filepath='package.xml'):
        if dist_name == 'distro_b':
            return None
        return pkg_xml(pkg_name, fmt=2) if filepath == 'package.xml' else f'# {pkg_name}'

    with patch('rosdistro.Distribution.default_manifest_providers', [fail_b]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha='3' * 40)]):
        assert build_cache_main([index_path, 'distro_a', 'distro_b', 'distro_c', '--extended', '--strict']) == 1
    assert (err_dir / 'distro_a-extended-cache.json').exists() and (err_dir / 'distro_c-extended-cache.json').exists()
    assert not (err_dir / 'distro_b-cache.yaml').exists()


def test_cli_build_cache_tolerates_release_errors_and_fails_on_unknown_distro(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    repos = {
        f'repo_{k}': {
            'release': {
                'packages': [f'pkg_{k}'],
                'tags': {'release': 'release/hydro/{package}/{version}'},
                'url': f'https://example.com/repo_{k}-release.git',
                'version': '1.0.0-1',
            },
            **({'source': {'type': 'git', 'url': 'https://example.com/repo_ok.git', 'version': 'main'}} if k == 'ok' else {}),
        }
        for k in ('ok', 'missing', 'invalid', 'mismatch')
    }
    index_path = write_index_and_distros(tmp_path, {'hydro': repos})

    def fake_rel(_dist, _repo, pkg_name, filepath='package.xml'):
        if pkg_name == 'pkg_missing':
            return None
        if pkg_name == 'pkg_invalid' and filepath == 'package.xml':
            return '<package format="2"><name>pkg_invalid</name></package>'
        if pkg_name == 'pkg_mismatch' and filepath == 'package.xml':
            return pkg_xml('pkg_mismatch', '2.0.0', fmt=2)
        return pkg_xml(pkg_name, '1.0.0', fmt=2) if filepath == 'package.xml' else f'# {pkg_name}'

    assert parse_args(['index.yaml']).strict is True
    assert parse_args(['index.yaml', '--strict']).strict is True
    assert parse_args(['index.yaml', '--no-strict']).strict is False

    # Default strict=True fails closed without writing output files
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha='4' * 40)]):
        assert build_cache_main([index_path, 'hydro', '--extended']) == 1
        with pytest.raises(RuntimeError, match='pkg_missing'):
            generate_distribution_caches(index_path, dist_names=['hydro'], preclean=True)
    assert not (tmp_path / 'hydro-cache.yaml').exists() and not (tmp_path / 'hydro-extended-cache.json').exists()

    with caplog.at_level(logging.WARNING, logger='rosdistro'), \
            patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha='4' * 40)]):
        assert not build_cache_main([index_path, 'hydro', '--extended', '--no-strict'])

    ext = json.loads((tmp_path / 'hydro-extended-cache.json').read_text(encoding='utf-8'))
    validate_cache_data(ext)
    assert 'release' in ext['repositories']['repo_ok']['packages']['pkg_ok']
    assert 'release' in ext['repositories']['repo_mismatch']['packages']['pkg_mismatch']
    assert 'pkg_missing' not in ext['repositories']['repo_missing']['packages']
    assert 'pkg_invalid' not in ext['repositories']['repo_invalid']['packages']
    legacy = yaml.safe_load((tmp_path / 'hydro-cache.yaml').read_text())
    assert 'pkg_ok' in legacy['release_package_xmls'] and 'pkg_missing' not in legacy['release_package_xmls']
    assert 'missing package.xml file for package "pkg_missing"' in caplog.text
    assert 'invalid package.xml file for package "pkg_invalid"' in caplog.text
    assert 'different version in package.xml (2.0.0) for package "pkg_mismatch"' in caplog.text

    # Unknown distro still returns exit code 1 while valid distro is written
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha='5' * 40)]):
        assert build_cache_main([index_path, 'hydro', 'nonexistent_distro', '--extended']) == 1
    assert not (tmp_path / 'nonexistent_distro-cache.yaml').exists()


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_refreshes_missing_known_ref_tz_aware_and_zero_delta(mock_git):
    dist_data = _sample_dist_file_data()
    mock_git.return_value.command.return_value = {'returncode': 0, 'output': 'deadbeef\trefs/heads/main'}
    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)
    recent_utc = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)

    # 1. Missing _last_update_time populated via ls-remote -> subsequent update takes ttl_skip
    cache = DistributionCache('rolling', distribution_file_data=dist_data)
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml', increment_update_time=False)
    cache.source_repo_resources['my_repo'] = rc
    before = datetime.datetime.now(datetime.timezone.utc)
    cache.update_distribution([dist_data])
    mock_git.return_value.command.assert_called_once()
    assert cache.source_repo_resources['my_repo'].last_update_time() >= before
    cache.update_distribution([dist_data])
    mock_git.return_value.command.assert_called_once()

    # 2. known_remote_refs refreshes _last_update_time without git; pinned 40-char hash leaves it untouched
    mock_git.reset_mock()
    cache.source_repo_resources['my_repo'].set_last_update_time(expired)
    before2 = datetime.datetime.now(datetime.timezone.utc)
    cache.update_distribution([dist_data], known_remote_refs={('https://example.com/my_repo.git', 'main'): 'deadbeef'})
    mock_git.return_value.command.assert_not_called()
    assert cache.source_repo_resources['my_repo'].last_update_time() >= before2

    pinned_sha = 'a' * 40
    pinned_dist = _sample_dist_file_data()
    pinned_dist['repositories']['my_repo']['source']['version'] = pinned_sha
    c_pin = DistributionCache('rolling', distribution_file_data=pinned_dist)
    rc_pin = SourceRepositoryCache.from_ref(pinned_sha)
    rc_pin.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    rc_pin.set_last_update_time(expired)
    c_pin.source_repo_resources['my_repo'] = rc_pin
    c_pin.update_distribution([pinned_dist])
    mock_git.return_value.command.assert_not_called()
    assert c_pin.source_repo_resources['my_repo'].last_update_time() == expired

    # 3. TZ-aware timestamps for source cache & failure tracking + min_update_delta=0
    cache.source_repo_resources['my_repo'].set_last_update_time(recent_utc)
    cache.update_distribution([dist_data])
    mock_git.return_value.command.assert_not_called()
    assert cache.source_repo_resources['my_repo'].last_update_time() == recent_utc

    cache.source_repo_resources['my_repo'].set_last_update_time(expired)
    before_utc = datetime.datetime.now(datetime.timezone.utc)
    cache.update_distribution([dist_data])
    assert cache.source_repo_resources['my_repo'].last_update_time().tzinfo == datetime.timezone.utc
    assert cache.source_repo_resources['my_repo'].last_update_time() >= before_utc

    cache.record_source_repo_failure('my_repo', 'https://example.com/my_repo.git', 'main', error='tmp', failed_at=recent_utc)
    cache._session_failed_source_repos.clear()
    assert cache.is_source_repo_failed('my_repo', 'https://example.com/my_repo.git', 'main') is True
    assert cache.is_source_repo_failed('my_repo', 'https://example.com/my_repo.git', 'main', now=datetime.datetime.now()) is True
    del cache.source_repo_resources['my_repo']
    cache.record_source_repo_failure('my_repo', 'https://example.com/my_repo.git', 'main', error='old', failed_at=expired)
    cache._session_failed_source_repos.clear()
    cache.update_distribution([dist_data])
    assert 'my_repo' not in cache.failed_source_repos

    mock_git.reset_mock()
    c_zero = DistributionCache('rolling', distribution_file_data=dist_data, config={'min_update_delta': 0})
    rc_fut = SourceRepositoryCache.from_ref('deadbeef')
    rc_fut.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    rc_fut.set_last_update_time(datetime.datetime.now() + datetime.timedelta(minutes=5))
    c_zero.source_repo_resources['my_repo'] = rc_fut
    c_zero.update_distribution([dist_data])
    mock_git.return_value.command.assert_called_once()


def test_cli_build_cache_min_update_delta_override(tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        parse_args(['index.yaml', '--min-update-delta', '-1'])
    with pytest.raises(SystemExit):
        parse_args(['index.yaml', '--failure-retry-delta', '-1'])
    with pytest.raises(SystemExit):
        parse_args(['index.yaml', '--permanent-failure-retry-delta', '-1'])
    parsed_ttls = parse_args([
        'index.yaml', '--failure-retry-delta', '1800', '--permanent-failure-retry-delta', '604800'
    ])
    assert parsed_ttls.failure_retry_delta == 1800
    assert parsed_ttls.permanent_failure_retry_delta == 604800

    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a'})
    head_sha = 'a' * 40
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha=head_sha)]):
        assert not build_cache_main([index_path, 'distro_a', '--extended'])

    ext_path = tmp_path / 'distro_a-extended-cache.json'
    ext_data = json.loads(ext_path.read_text(encoding='utf-8'))
    two_hours_ago = format_utc_timestamp(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2))
    ext_data['repositories']['pkg_a_repo']['metadata']['last_update_time'] = two_hours_ago
    ext_path.write_text(json.dumps(ext_data), encoding='utf-8')
    ls_res = {'returncode': 0, 'output': '%s\trefs/heads/main' % head_sha}

    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha=head_sha)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = ls_res
        assert not build_cache_main([index_path, 'distro_a', '--extended', '--min-update-delta', '86400'])
    mock_git.return_value.command.assert_not_called()
    after_2 = json.loads(ext_path.read_text(encoding='utf-8'))
    validate_cache_data(after_2)
    assert after_2['config']['min_update_delta'] == 86400
    assert after_2['repositories']['pkg_a_repo']['metadata']['last_update_time'] == two_hours_ago

    before_run3 = datetime.datetime.now(datetime.timezone.utc)
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha=head_sha)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = ls_res
        assert not build_cache_main([index_path, 'distro_a', '--extended', '--min-update-delta', '0'])
    mock_git.return_value.command.assert_called_once()
    after_3 = json.loads(ext_path.read_text(encoding='utf-8'))
    assert parse_iso_timestamp(after_3['repositories']['pkg_a_repo']['metadata']['last_update_time']) >= before_run3

    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(sha=head_sha)]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = ls_res
        assert not build_cache_main([index_path, 'distro_a', '--extended'])
    mock_git.return_value.command.assert_not_called()


def test_generate_distribution_caches_local_index_file_uri_and_utf8_cache(tmp_path):
    spaced_dir = tmp_path / 'my rosdistro'
    spaced_dir.mkdir()
    index_path = _write_multi_distro_index(spaced_dir, {'distro_a': 'pkg_a'})

    def fake_rel(_dist, _repo, pkg_name, filepath='package.xml'):
        return pkg_xml(pkg_name, description='UTF-8 author René', fmt=2) if filepath == 'package.xml' else None

    out_dir = tmp_path / 'out'
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        caches = generate_distribution_caches(index_path, dist_names=['distro_a'], preclean=True, output_dir=str(out_dir))
    assert 'René' in caches['distro_a'].release_package_xmls['pkg_a']

    (out_dir / 'distro_a-cache.yaml.gz').unlink()
    reloaded, loaded_path = dcg._load_local_cache_file('distro_a', path=str(out_dir / 'distro_a-cache.yaml'))
    assert loaded_path.endswith('distro_a-cache.yaml') and 'René' in reloaded.release_package_xmls['pkg_a']

    seen_urls = []
    with patch('rosdistro.distribution_cache_generator.get_index', side_effect=lambda u: (seen_urls.append(u), Mock(distributions={}))[1]):
        generate_distribution_caches(index_path, dist_names=[])
    assert seen_urls == [path_to_url(index_path)] and seen_urls[0].startswith('file:///')
    assert 'my%20rosdistro/index-v4.yaml' in seen_urls[0] and '\\' not in seen_urls[0]


def test_interface_definitions_schema_warm_upgrade_and_rejections():
    validator = load_validator()
    dist_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.extended())
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', 'src/my_pkg', '<package format="2"><name>my_pkg</name></package>', 'package.xml')
    rc.add('my_pkg', 'src/my_pkg', ['msg/A.msg', 'msg/Broken.msg'], 'msg_files')
    rc.add('my_pkg', 'src/my_pkg', {'msg/A.msg': 'int32 a', 'msg/Broken.msg': None}, 'msg_definitions')
    rc.add('my_pkg', 'src/my_pkg', {}, 'srv_definitions')
    rc.add('my_pkg', 'src/my_pkg', None, 'action_definitions')
    cache.source_repo_resources['my_repo'] = rc

    valid_data = cache.get_data(version=3)
    validator.validate(valid_data)
    assert cache.get_legacy_data(include_source=True)['source_repo_package_xmls']['my_repo'] == {
        '_ref': 'deadbeef', 'my_pkg': ['src/my_pkg', '<package format="2"><name>my_pkg</name></package>'],
    }
    for field in ('msg_definitions', 'srv_definitions', 'action_definitions'):
        for bad_val in ('not-a-dict', ['msg/A.msg'], 42, {'msg/A.msg': 123}, {'msg/A.msg': ['line']}):
            broken = copy.deepcopy(valid_data)
            broken['repositories']['my_repo']['packages']['my_pkg']['source'][field] = bad_val
            with pytest.raises(ValidationError):
                validator.validate(broken)

    # Warm upgrade from cache without *_definitions invalidates source, keeps release, sanitizes >100 lines, and strips cleanly
    old_data = {
        'type': 'cache', 'version': 3, 'name': 'rolling', 'generated_at': '2026-12-09T12:00:00Z',
        'config': {
            'release_package_resources': {'package.xml': {'enabled': True}},
            'source_package_resources': {'package.xml': {'enabled': True}, 'msg_files': {'enabled': True}},
            'source_repo_metadata': {},
        },
        'repositories': {
            'my_repo': {
                'distribution': dist_data['repositories']['my_repo'],
                'metadata': {'ref': 'deadbeef'},
                'packages': {
                    'my_pkg': {
                        'release': {'version': '1.0.0-1', 'package.xml': pkg_xml('my_pkg', fmt=2)},
                        'source': {'package_path': 'src/my_pkg', 'package.xml': pkg_xml('my_pkg', fmt=2), 'msg_files': ['msg/Big.msg']},
                    },
                },
            },
        },
    }
    warm = DistributionCache('rolling', data=old_data)
    assert warm.is_source_resource_crawled('msg_files', pkg_name='my_pkg') is True
    assert warm.is_source_resource_crawled('msg_definitions', pkg_name='my_pkg') is False
    warm.apply_config(CacheConfig({'source_package_resources': {'package.xml': True, 'msg_files': True, 'msg_definitions': True}}))
    assert 'my_pkg' in warm.release_resources and warm.source_repo_resources == {}

    shared_big_msg = '\n'.join(['# Header  '] + [f'float64 field_{i} {i}.0  ' for i in range(115)]) + '\r\n\r\n'

    def fake_src(_repo, filepaths=None, metadata=None):
        assert 'msg_definitions' in filepaths
        out_rc = SourceRepositoryCache.from_ref('deadbeef')
        for p, fname in (('pkg_one', 'msg/Big.msg'), ('pkg_two', 'msg/Copy.msg')):
            out_rc.add(p, p, pkg_xml(p, fmt=2), 'package.xml')
            out_rc.add(p, p, [fname], 'msg_files')
            out_rc.add(p, p, {fname: str(shared_big_msg)}, 'msg_definitions')
        return out_rc

    fetched = CachedSourceManifestProvider(warm, [fake_src])(warm.distribution_file.repositories['my_repo'].source_repository)
    one_str = fetched.get_package_resources('pkg_one')['msg_definitions']['msg/Big.msg']
    assert len(one_str.splitlines()) == 116 and '\r' not in one_str and 'Truncated content' not in one_str
    assert one_str == fetched.get_package_resources('pkg_two')['msg_definitions']['msg/Copy.msg']

    warm.apply_config(CacheConfig({'source_package_resources': {'package.xml': True, 'msg_files': True, 'msg_definitions': False}}))
    assert 'msg_definitions' not in warm.source_repo_resources['my_repo'].get_package_resources('pkg_one')
    assert warm.source_repo_resources['my_repo'].get_package_resources('pkg_one')['msg_files'] == ['msg/Big.msg']


def test_distribution_metadata_schema_and_refresh_lifecycle(tmp_path):
    validator = load_validator()
    base = DistributionCache('rolling', distribution_file_data=_sample_dist_file_data(), config=CacheConfig.extended()).get_data(version=3)
    assert not any(k in base for k in ('distribution_type', 'distribution_status', 'python_version'))
    validator.validate(base)

    for dt in ('ros1', 'ros2'):
        for ds in ('active', 'end-of-life', 'prerelease', 'rolling'):
            for pv in (2, 3):
                validator.validate(dict(base, distribution_type=dt, distribution_status=ds, python_version=pv))
    for partial in ({'distribution_type': 'ros2'}, {'distribution_status': 'active'}, {'python_version': 3}, {'distribution_type': None, 'distribution_status': None, 'python_version': None}):
        validator.validate(dict(base, **partial))
    for field, bad_val in (
        ('distribution_type', 'ros3'), ('distribution_type', ''), ('distribution_type', 2), ('distribution_type', True),
        ('distribution_status', 'unknown'), ('distribution_status', 'eol'), ('distribution_status', 1),
        ('python_version', '3'), ('python_version', 3.5), ('python_version', True), ('python_version', [3]),
        ('unexpected_top_level_key', 'nope'),
    ):
        with pytest.raises(ValidationError):
            validator.validate(dict(base, **{field: bad_val}))

    # Lifecycle: cold build -> warm status transition -> repopulate stripped -> clear removed keys
    dist_dir = tmp_path / 'jazzy'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2,
        'repositories': {
            'pkg_a_repo': {
                'source': {'type': 'git', 'url': 'https://github.com/org/pkg_a.git', 'version': 'main'},
                'release': {'packages': ['pkg_a'], 'tags': {'release': 'release/jazzy/{package}/{version}'}, 'url': 'https://github.com/org/pkg_a-release.git', 'version': '1.0.0-1'},
            },
        },
    }))
    index_path, out_dir = tmp_path / 'index-v4.yaml', tmp_path / 'out'

    def _write_v4(entry):
        index_path.write_text(yaml.safe_dump({'type': 'index', 'version': 4, 'distributions': {'jazzy': entry}}))

    _write_v4({'distribution': ['jazzy/distribution.yaml'], 'distribution_type': 'ros2', 'distribution_status': 'prerelease', 'python_version': 3})
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider()]):
        caches = generate_distribution_caches(str(index_path), dist_names=['jazzy'], preclean=True, config='extended', output_dir=str(out_dir))
    assert (caches['jazzy'].distribution_type, caches['jazzy'].distribution_status, caches['jazzy'].python_version) == ('ros2', 'prerelease', 3)
    ext = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
    assert ext == json.loads(decompress_gzip((out_dir / 'jazzy-extended-cache.json.gz').read_bytes()).decode('utf-8'))
    validator.validate(ext)
    legacy = yaml.safe_load((out_dir / 'jazzy-cache.yaml').read_text())
    assert not any(k in legacy for k in ('distribution_type', 'distribution_status', 'python_version'))

    for next_status in ('active', 'end-of-life'):
        _write_v4({'distribution': ['jazzy/distribution.yaml'], 'distribution_type': 'ros2', 'distribution_status': next_status, 'python_version': 3})
        rel_calls, src_calls = [], []
        with patch('rosdistro.Distribution.default_manifest_providers', [lambda *a, **kw: rel_calls.append(a)]), \
                patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: src_calls.append(a)]), \
                patch('rosdistro.distribution_cache.Git') as mock_git:
            warm_c = generate_distribution_caches(str(index_path), dist_names=['jazzy'], preclean=False, config='extended', output_dir=str(out_dir))
        assert rel_calls == [] and src_calls == []
        mock_git.return_value.command.assert_not_called()
        assert warm_c['jazzy'].distribution_status == next_status

    # Stripped V3 cache gets repopulated; removed index keys get cleared
    stripped = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
    for k in ('distribution_type', 'distribution_status', 'python_version'):
        stripped.pop(k, None)
    sb = json.dumps(stripped).encode('utf-8')
    (out_dir / 'jazzy-extended-cache.json').write_bytes(sb)
    (out_dir / 'jazzy-extended-cache.json.gz').write_bytes(compress_gzip(sb))
    with patch('rosdistro.distribution_cache.Git'):
        repop = generate_distribution_caches(str(index_path), dist_names=['jazzy'], preclean=False, config='extended', output_dir=str(out_dir))
    assert (repop['jazzy'].distribution_type, repop['jazzy'].distribution_status, repop['jazzy'].python_version) == ('ros2', 'end-of-life', 3)

    _write_v4({'distribution': ['jazzy/distribution.yaml'], 'distribution_type': 'ros2'})
    with patch('rosdistro.distribution_cache.Git'):
        cleared = generate_distribution_caches(str(index_path), dist_names=['jazzy'], preclean=False, config='extended', output_dir=str(out_dir))
    assert (cleared['jazzy'].distribution_type, cleared['jazzy'].distribution_status, cleared['jazzy'].python_version) == ('ros2', None, None)
    cleared_json = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
    validator.validate(cleared_json)
    assert 'distribution_status' not in cleared_json and 'python_version' not in cleared_json


@pytest.mark.parametrize('index_version', [2, 3])
def test_generate_distribution_cache_from_legacy_index_versions(tmp_path, index_version):
    dist_dir = tmp_path / 'indigo'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2,
        'repositories': {
            'pkg_a_repo': {
                'release': {'packages': ['pkg_a'], 'tags': {'release': 'release/indigo/{package}/{version}'}, 'url': 'https://github.com/org/pkg_a-release.git', 'version': '1.0.0-1'},
            },
        },
    }))
    index_path = tmp_path / f'index-v{index_version}.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index', 'version': index_version,
        'distributions': {'indigo': {'distribution': 'indigo/distribution.yaml' if index_version == 2 else ['indigo/distribution.yaml']}},
    }))
    out_dir = tmp_path / f'out_v{index_version}'
    with patch('rosdistro.Distribution.default_manifest_providers', [lambda _d, _r, p, fp='package.xml': pkg_xml(p, fmt=2) if fp == 'package.xml' else None]):
        cache = generate_distribution_caches(str(index_path), dist_names=['indigo'], preclean=True, config='extended', output_dir=str(out_dir))['indigo']
    assert (cache.distribution_type, cache.distribution_status, cache.python_version) == (None, None, None)
    ext = json.loads((out_dir / 'indigo-extended-cache.json').read_text(encoding='utf-8'))
    validate_cache_data(ext)
    assert not any(k in ext for k in ('distribution_type', 'distribution_status', 'python_version'))


def test_neighbor_cache_pool_preserves_distinct_distribution_metadata(tmp_path):
    distro_specs = {
        'humble': {'distribution_type': 'ros2', 'distribution_status': 'active', 'python_version': 3},
        'rolling': {'distribution_type': 'ros2', 'distribution_status': 'rolling', 'python_version': 3},
        'noetic': {'distribution_type': 'ros1', 'distribution_status': 'end-of-life', 'python_version': 3},
        'melodic': {'distribution_type': 'ros1', 'distribution_status': 'end-of-life', 'python_version': 2},
    }
    shared_repos = {
        'shared_repo': {
            'source': {'type': 'git', 'url': 'https://github.com/org/shared_pkg.git', 'version': 'main'},
            'release': {'packages': ['shared_pkg'], 'tags': {'release': 'release/shared/{package}/{version}'}, 'url': 'https://github.com/org/shared_pkg-release.git', 'version': '1.0.0-1'},
        },
    }
    index_path = write_index_and_distros(tmp_path, {d: shared_repos for d in distro_specs}, extra_dist_fields=distro_specs)
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    stale_melodic = DistributionCache(
        'melodic', distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': shared_repos},
        config='extended', distribution_type='ros1', distribution_status='active', python_version=2,
    )
    (out_dir / 'melodic-extended-cache.json').write_text(json.dumps(stale_melodic.get_data(version=3)), encoding='utf-8')

    rel_calls, src_calls = [], []
    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider(rel_calls)]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider(src_calls, sha='c' * 40)]):
        caches = generate_distribution_caches(index_path, dist_names=list(distro_specs), preclean=False, config='extended', output_dir=str(out_dir))

    assert {c[0] for c in rel_calls} == {'humble'} and src_calls == ['shared']
    for dist_name, expected in distro_specs.items():
        c = caches[dist_name]
        assert (c.distribution_type, c.distribution_status, c.python_version) == (expected['distribution_type'], expected['distribution_status'], expected['python_version'])
        written = json.loads((out_dir / f'{dist_name}-extended-cache.json').read_text(encoding='utf-8'))
        validate_cache_data(written)
        for k, v in expected.items():
            assert written[k] == v
        legacy = yaml.safe_load((out_dir / f'{dist_name}-cache.yaml').read_text())
        assert not any(k in legacy for k in expected)


def test_apply_config_truncation_downsize_upsize_and_pruning():
    def _doc_cfg(r_max, c_max):
        r_spec = False if r_max is False else {'enabled': True, 'max_lines': r_max}
        c_spec = False if c_max is False else {'enabled': True, 'max_lines': c_max}
        return CacheConfig({
            'release_package_resources': {'package.xml': True, 'README.md': r_spec, 'CHANGELOG.rst': c_spec},
            'source_package_resources': {'package.xml': True, 'README.md': r_spec, 'CHANGELOG.rst': c_spec},
            'source_repo_metadata': {'readme': r_spec, 'contributing': c_spec},
        })

    dist_data = _sample_dist_file_data()
    doc_185 = '\n'.join(f'Line {i}' for i in range(1, 186))
    doc_40 = '\n'.join(f'Short {i}' for i in range(1, 41))
    xml = pkg_xml('my_pkg', fmt=2)
    t_text, t_meta = truncate_doc_with_metadata(doc_185, 100)

    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=_doc_cfg(100, 100))
    rel_entry = {'version': '1.0.0-1', 'package.xml': xml, 'README.md': t_text, 'CHANGELOG.rst': doc_40}
    set_truncation_entry(rel_entry, 'README.md', t_meta)
    cache.release_resources['my_pkg'] = rel_entry
    rc = make_source_repo_cache(ref='deadbeef', readme=t_text, contributing=doc_40)
    rc.set_metadata_truncation('readme', t_meta)
    rc.add('my_pkg', 'src/my_pkg', xml, 'package.xml')
    rc.add('my_pkg', 'src/my_pkg', t_text, 'README.md')
    rc.set_resource_truncation('my_pkg', 'README.md', t_meta)
    rc.add('my_pkg', 'src/my_pkg', doc_40, 'CHANGELOG.rst')
    cache.source_repo_resources['my_repo'] = rc

    # 1. Downsize 100 -> 50 preserves total_lines=185 in place
    cache.apply_config(_doc_cfg(50, 50))
    expected_50 = [f'Line {i}' for i in range(1, 51)]
    assert cache.release_resources['my_pkg']['README.md'].splitlines() == expected_50
    assert cache.release_resources['my_pkg']['_truncation'] == {'README.md': {'kept_lines': 50, 'total_lines': 185}}
    kept_rc = cache.source_repo_resources['my_repo']
    assert kept_rc.get_metadata('readme').splitlines() == expected_50
    assert kept_rc.get_metadata_truncation('readme') == {'kept_lines': 50, 'total_lines': 185}
    assert kept_rc.get_package_resources('my_pkg')['README.md'].splitlines() == expected_50
    assert kept_rc.get_resource_truncation('my_pkg', 'README.md') == {'kept_lines': 50, 'total_lines': 185}

    # 2. Upsize ONLY untruncated CHANGELOG.rst/contributing keeps everything
    cache.apply_config(_doc_cfg(50, 200))
    assert cache.release_resources['my_pkg']['CHANGELOG.rst'] == doc_40
    assert cache.source_repo_resources['my_repo'].get_metadata('contributing') == doc_40

    # 3. Disabling truncated resource prunes _truncation completely
    cache.apply_config(_doc_cfg(False, 200))
    assert 'README.md' not in cache.release_resources['my_pkg'] and '_truncation' not in cache.release_resources['my_pkg']
    assert '_readme' not in cache.source_repo_resources['my_repo']._data and '_truncation' not in cache.source_repo_resources['my_repo']._data
    assert 'README.md' not in cache.source_repo_resources['my_repo'].get_package_resources('my_pkg') and '_truncation' not in cache.source_repo_resources['my_repo'].get_package_resources('my_pkg')

    # 4. Upsizing truncated source doc to None invalidates source_repo_resources
    cache_up = DistributionCache('rolling', distribution_file_data=dist_data, config=_doc_cfg(100, 100))
    rc_up = make_source_repo_cache(ref='deadbeef', readme=t_text)
    rc_up.set_metadata_truncation('readme', t_meta)
    rc_up.add('my_pkg', 'src/my_pkg', xml, 'package.xml')
    cache_up.source_repo_resources['my_repo'] = rc_up
    cache_up.apply_config(CacheConfig({'source_package_resources': {'package.xml': True}, 'source_repo_metadata': {'readme': {'enabled': True, 'max_lines': None}}}))
    assert cache_up.source_repo_resources == {}


def test_identical_truncated_docs_keep_distinct_total_lines():
    shared = [f'Shared documentation line {i:03d} with padding' for i in range(1, 101)]
    rel_doc = '\n'.join(shared + [f'Rel {i}' for i in range(101, 151)])
    src_doc = '\n'.join(shared + [f'Src {i}' for i in range(101, 201)])
    xml = pkg_xml('my_pkg', fmt=2)
    dist_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig({
        'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 100}},
        'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 100}},
    }))
    rel_repo = ReleaseRepositorySpecification('my_repo', dist_data['repositories']['my_repo']['release'])
    src_spec = SourceRepositorySpecification('my_repo', dist_data['repositories']['my_repo']['source'])

    CachedManifestProvider(cache, [lambda _d, _r, _p, fp='package.xml': {'package.xml': xml, 'README.md': rel_doc}.get(fp)]).fetch_many('rolling', rel_repo, 'my_pkg', ('package.xml', 'README.md'))

    def raw_src(_repo, filepaths=None, metadata=None):
        rc = SourceRepositoryCache.from_ref('deadbeef')
        rc.add('my_pkg', 'src/my_pkg', xml, 'package.xml')
        rc.add('my_pkg', 'src/my_pkg', src_doc, 'README.md')
        return rc

    CachedSourceManifestProvider(cache, [raw_src])(src_spec)
    assert cache.release_resources['my_pkg']['README.md'] is cache.source_repo_resources['my_repo'].get_package_resources('my_pkg')['README.md']
    reloaded = json.loads(json.dumps(cache.get_data(version=3), separators=(',', ':'), sort_keys=True, ensure_ascii=False, allow_nan=False))
    validate_cache_data(reloaded)
    assert reloaded['repositories']['my_repo']['packages']['my_pkg']['release']['truncation']['README.md'] == {'kept_lines': 100, 'total_lines': 150}
    assert reloaded['repositories']['my_repo']['packages']['my_pkg']['source']['truncation']['README.md'] == {'kept_lines': 100, 'total_lines': 200}


def test_format3_schema_package_keys_package_path_and_distribution_specs():
    validator = load_validator()

    def _base_doc():
        return {
            'type': 'cache', 'version': 3, 'name': 'rolling', 'generated_at': '2026-12-09T12:00:00Z', 'config': {},
            'repositories': {'my_repo': {'distribution': {'release': {'url': 'https://example.org/rel.git'}}, 'packages': {}}},
        }

    valid = _base_doc()
    valid['repositories']['my_repo']['metadata'] = {'ref': 'deadbeef', 'custom_meta': {'extra': 1}}
    valid['repositories']['my_repo']['packages'] = {
        'depthai-ros': {'release': {'version': '1.0.0-1', 'package.xml': '<package/>'}, 'source': {'package_path': '', 'package.xml': '<package/>'}},
        'pkg.v2': {'release': {'package.xml': '<package/>'}, 'source': {'package_path': 'pkgs/pkg.v2', 'package.xml': '<package/>'}},
    }
    validator.validate(valid)

    for bad_src in ({'package.xml': '<package/>'}, {'package_path': None, 'package.xml': '<package/>'}, {'package_path': 123, 'package.xml': '<package/>'}):
        broken = copy.deepcopy(valid)
        broken['repositories']['my_repo']['packages']['depthai-ros']['source'] = bad_src
        with pytest.raises(ValidationError):
            validator.validate(broken)

    for bad_key in ('', 'a/b', '-bad', '.bad', '_bad'):
        broken = copy.deepcopy(valid)
        broken['repositories']['my_repo']['packages'] = {bad_key: {'release': {'package.xml': '<package/>'}}}
        with pytest.raises(ValidationError):
            validator.validate(broken)

    missing_ref = copy.deepcopy(valid)
    del missing_ref['repositories']['my_repo']['metadata']['ref']
    with pytest.raises(ValidationError):
        validator.validate(missing_ref)

    for legacy_key in ('distribution_file', 'release_resources', 'source_repo_resources', 'failed_source_repos'):
        with pytest.raises(ValidationError):
            validator.validate(dict(_base_doc(), **{legacy_key: {}}))

    doc = dict(_base_doc(), release_platforms={'ubuntu': ['noble']}, tags=['core'], repositories={
        'full_repo': {
            'distribution': {
                'release': {'type': 'git', 'url': 'https://example.org/rel.git', 'version': '1.0.0-1', 'tags': {'release': 'release/rolling/{package}/{version}'}, 'packages': ['a', 'b'], 'x_spec_ext': True},
                'source': {'type': 'git', 'url': 'https://example.org/src.git', 'version': 'main', 'test_commits': True, 'test_pull_requests': False, 'test_abi': None, 'x_spec_ext': True},
                'doc': {'type': 'git', 'url': 'https://example.org/doc.git', 'version': None, 'blacklist_packages': ['ignored'], 'depends': ['other'], 'x_spec_ext': True},
                'status': 'maintained', 'status_description': 'ok',
                'status_per_package': {'a': {'status': 'developed', 'status_description': None}}, 'x_repo_ext': 'yes',
            },
            'packages': {},
        },
        'null_sections': {'distribution': {'doc': None, 'release': None, 'source': None}},
    })
    validator.validate(doc)

    for bad_dist in (
        {'release': {}}, {'release': {'url': ''}}, {'source': {'url': 'https://example.org/s.git'}},
        {'doc': {'url': 'https://example.org/d.git'}}, {'release': {'type': 'hg', 'url': 'https://example.org/r.git'}},
        {'status': 'unknown'}, {'status_per_package': {'p': {'status': 'bogus'}}},
    ):
        broken = _base_doc()
        broken['repositories']['my_repo']['distribution'] = bad_dist
        with pytest.raises(ValidationError):
            validator.validate(broken)


def test_format3_flat_json_gzip_roundtrip_and_local_discovery(tmp_path):
    dist_data = _sample_dist_file_data()
    dist_data['repositories']['depthai_repo'] = {'source': {'type': 'git', 'url': 'https://example.com/depthai.git', 'version': 'main'}}
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config='extended')
    unicode_note = 'Résumé — robotique 🤖 Café'
    repeated_doc = 'Shared reference block ' + ('x' * 400) + '\n' + unicode_note
    cache.release_resources['my_pkg'] = {'version': '1.0.0-1', 'package.xml': '<package><name>my_pkg</name></package>', 'README.md': repeated_doc}
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('depthai-ros', '', '<package><name>depthai-ros</name></package>', 'package.xml')
    rc.add('depthai-ros', '', repeated_doc, 'README.md')
    cache.source_repo_resources['depthai_repo'] = rc
    cache.rosdep_resources = {
        'last_update_time': '2026-12-01T00:00:00+00:00',
        'sources': ['https://example.org/rosdep/base.yaml'],
        'keys': {'my-dep': {'raw': {8: ['pkg-a'], True: ['pkg-b']}, 'resolved': {'rhel': {'8': {'dnf': {'packages': {'pkg-a': {}}}}}}}},
    }

    write_distribution_cache('rolling', cache, include_source=True, write_extended=True, output_dir=str(tmp_path))
    json_path, gz_path = tmp_path / 'rolling-extended-cache.json', tmp_path / 'rolling-extended-cache.json.gz'
    assert json_path.exists() and gz_path.exists() and (tmp_path / 'rolling-cache.yaml').exists() and (tmp_path / 'rolling-cache.yaml.gz').exists()
    assert not any((tmp_path / n).exists() for n in ('rolling-extended-cache.json.zst', 'rolling-extended-cache.yaml', 'rolling-extended-cache.yaml.gz'))
    assert 'depthai_repo' in load_cache_yaml((tmp_path / 'rolling-cache.yaml').read_text(encoding='utf-8'))['source_repo_package_xmls']

    ext_bytes = json_path.read_bytes()
    ext_text = ext_bytes.decode('utf-8')
    parsed = json.loads(ext_text)
    assert '\n' not in ext_text and unicode_note in ext_text
    assert ext_text == json.dumps(parsed, separators=(',', ':'), sort_keys=True, ensure_ascii=False, allow_nan=False)
    assert parsed['rosdep_resources']['last_update_time'] == '2026-12-01T00:00:00Z'
    assert parsed['rosdep_resources']['keys']['my-dep']['raw'] == {'8': ['pkg-a'], 'true': ['pkg-b']}
    assert 8 in cache.rosdep_resources['keys']['my-dep']['raw']

    def _assert_clean_keys(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert isinstance(k, str) and not k.startswith('_')
                _assert_clean_keys(v)
        elif isinstance(obj, list):
            for item in obj:
                _assert_clean_keys(item)

    _assert_clean_keys(parsed)
    gz_bytes = gz_path.read_bytes()
    assert gz_bytes[:2] == b'\x1f\x8b' and decompress_gzip(gz_bytes) == ext_bytes and gzip.decompress(gz_bytes) == ext_bytes
    if shutil.which('gzip'):
        assert subprocess.run([shutil.which('gzip'), '-d', '-c'], input=gz_bytes, check=True, capture_output=True).stdout == ext_bytes
    validate_cache_data(parsed)

    # Local cache discovery priority
    disc_dir = tmp_path / 'discovery'
    disc_dir.mkdir()
    for ignored in ('demo-extended-cache.yaml', 'demo-extended-cache.yaml.gz', 'demo-extended-cache.json.zst'):
        (disc_dir / ignored).write_bytes(b'ignored')
    assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) is None
    for fname in ('demo-cache.yaml.gz', 'demo-cache.yaml', 'demo-extended-cache.json.gz', 'demo-extended-cache.json'):
        (disc_dir / fname).write_bytes(b'{}')
        assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) == str(disc_dir / fname)


def test_compress_gzip_roundtrip():
    payload = b'{"package":"demo","description":"rosdistro gzip compression test"}\n' * 20
    out = compress_gzip(payload)
    assert out[:2] == b'\x1f\x8b' and decompress_gzip(out) == payload
    assert decompress_gzip(compress_gzip(payload.decode('utf-8'))) == payload


def test_root_doc_filenames_captured_projected_and_pruned(tmp_path):
    rst_repo = init_git_repo(tmp_path / 'rst_repo', {
        'package.xml': pkg_xml('rst_pkg'), 'README.rst': 'Title\n=====\n\nRST body\n', 'CONTRIBUTING.rst': 'Contrib RST\n',
    })
    md_repo = init_git_repo(tmp_path / 'md_repo', {'package.xml': pkg_xml('md_pkg'), 'README.md': '# MD title\n'})
    index_path = write_index_and_distros(tmp_path, {
        'rolling': {
            'rst_repo': {'source': {'type': 'git', 'url': path_to_url(str(rst_repo)), 'version': 'main'}},
            'md_repo': {'source': {'type': 'git', 'url': path_to_url(str(md_repo)), 'version': 'main'}},
        },
    })
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    cache = generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', output_dir=str(out_dir))['rolling']
    rst_rc, md_rc = cache.source_repo_resources['rst_repo'], cache.source_repo_resources['md_repo']
    assert rst_rc.get_metadata('readme_filename') == 'README.rst' and rst_rc.get_metadata('contributing_filename') == 'CONTRIBUTING.rst'
    assert md_rc.get_metadata('readme_filename') == 'README.md' and md_rc.get_metadata('contributing_filename') is None

    dist = get_cached_distribution(get_index(path_to_url(index_path)), 'rolling', cache=cache, allow_lazy_load=False)
    assert dist.get_source_repo_metadata('rst_repo', 'readme_filename', require_crawled=True) == 'README.rst'
    assert dist.get_source_repo_metadata('rst_repo', 'contributing_filename', require_crawled=True) == 'CONTRIBUTING.rst'
    assert dist.get_source_repo_metadata('md_repo', 'contributing_filename', require_crawled=True) is None

    raw_v3 = load_cache_data((out_dir / 'rolling-extended-cache.json.gz').read_bytes(), filename='rolling-extended-cache.json.gz')
    validate_cache_data(raw_v3)

    readme_only = CacheConfig({'source_package_resources': {'package.xml': True}, 'source_repo_metadata': {'readme': True, 'contributing': False}})
    projected = _project_source_repo_cache(rst_rc, cache.config, readme_only)
    assert projected.get_metadata('readme_filename') == 'README.rst' and projected.get_metadata('contributing_filename') is None

    cache_copy = DistributionCache('rolling', data=raw_v3)
    cache_copy.apply_config(readme_only)
    assert cache_copy.source_repo_resources['rst_repo'].get_metadata('readme_filename') == 'README.rst'
    assert cache_copy.source_repo_resources['rst_repo'].get_metadata('contributing_filename') is None
    offline_dist = Distribution(cache_copy.distribution_file, [CachedManifestProvider(cache_copy, None)], [CachedSourceManifestProvider(cache_copy, None)])
    assert offline_dist.get_source_repo_metadata('rst_repo', 'readme_filename', require_crawled=True) == 'README.rst'


def test_generated_at_and_rfc3339_utc_timestamp_normalization(tmp_path):
    cache = DistributionCache('rolling', distribution_file_data=_sample_dist_file_data(), config=CacheConfig.extended(), generated_at='2026-12-01T10:00:00+00:00')
    assert cache.generated_at == '2026-12-01T10:00:00Z'

    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    assert rc.get_data(version=3)['_last_update_time'].endswith('Z') and rc.last_update_time().tzinfo == datetime.timezone.utc
    rc.set_last_update_time('2026-12-09T12:00:00')
    assert rc.get_data(version=3)['_last_update_time'].endswith('Z') and rc.last_update_time().tzinfo == datetime.timezone.utc
    cache.source_repo_resources['my_repo'] = rc
    cache.record_source_repo_failure('broken_repo', 'https://example.com/broken.git', 'main', error='404')
    assert cache.failed_source_repos['broken_repo']['failed_at'].endswith('Z')

    write_distribution_cache('rolling', cache, write_extended=True, output_dir=str(tmp_path))
    assert cache.generated_at != '2026-12-01T10:00:00Z' and cache.generated_at.endswith('Z')
    ext = json.loads((tmp_path / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert ext['generated_at'] == cache.generated_at
    assert ext['repositories']['my_repo']['metadata']['last_update_time'].endswith('Z')
    assert ext['repositories']['broken_repo']['source_failure']['failed_at'].endswith('Z')
    assert DistributionCache('rolling', data=ext).generated_at == cache.generated_at
    assert 'generated_at' not in yaml.safe_load((tmp_path / 'rolling-cache.yaml').read_text(encoding='utf-8'))
    assert format_utc_timestamp('2026-12-09T14:00:00+02:00', strip_microseconds=True) == '2026-12-09T12:00:00Z'


def test_format3_shape_a_colocated_roundtrip_and_edge_cases():
    dist_data = {
        'type': 'distribution', 'version': 2, 'release_platforms': {'ubuntu': ['noble']}, 'tags': ['tier-1'],
        'repositories': {
            'dual_repo': {
                'release': {'packages': ['dual_pkg'], 'tags': {'release': 'release/rolling/{package}/{version}'}, 'url': 'https://example.org/dual-release.git', 'version': '2.1.0-1'},
                'source': {'type': 'git', 'url': 'https://example.org/dual.git', 'version': 'main'},
            },
            'release_only_repo': {
                'release': {'packages': ['rel_only_pkg', 'split_pkg'], 'tags': {'release': 'release/rolling/{package}/{version}'}, 'url': 'https://example.org/rel-only.git', 'version': '1.0.0-1'},
            },
            'source_only_repo': {'source': {'type': 'git', 'url': 'https://example.org/src-only.git', 'version': 'main'}},
            'failed_repo': {'source': {'type': 'git', 'url': 'https://example.org/failed.git', 'version': 'main'}},
        },
    }
    cache = DistributionCache(
        'rolling', distribution_file_data=dist_data, config=CacheConfig.extended(),
        distribution_type='ros2', distribution_status='rolling', python_version=3, generated_at='2026-12-10T18:00:00Z',
    )
    cache.release_resources['dual_pkg'] = {'version': '2.1.0-1', 'package.xml': pkg_xml('dual_pkg', '2.1.0', fmt=2), 'README.md': '# Dual release', '_truncation': {'README.md': {'kept_lines': 1, 'total_lines': 50}}}
    cache.release_resources['rel_only_pkg'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('rel_only_pkg', fmt=2)}
    cache.release_resources['split_pkg'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('split_pkg', fmt=2)}

    dual_rc = make_source_repo_cache(ref='1' * 40, stars=123, readme='Dual root RST', readme_filename='README.rst', contributing='Contrib RST', contributing_filename='CONTRIBUTING.rst')
    dual_rc.set_metadata_truncation('readme', {'kept_lines': 1, 'total_lines': 80})
    dual_rc.add('dual_pkg', 'dual_pkg', pkg_xml('dual_pkg', '2.1.0', fmt=2), 'package.xml')
    dual_rc.add('dual_pkg', 'dual_pkg', '# Dual source', 'README.md')
    dual_rc.set_resource_truncation('dual_pkg', 'README.md', {'kept_lines': 1, 'total_lines': 60})
    cache.source_repo_resources['dual_repo'] = dual_rc

    src_only_rc = SourceRepositoryCache.from_ref('2' * 40)
    src_only_rc.add('src_only_pkg', 'src_only_pkg', pkg_xml('src_only_pkg', fmt=2), 'package.xml')
    src_only_rc.add('split_pkg', 'split_pkg', pkg_xml('split_pkg', fmt=2), 'package.xml')
    cache.source_repo_resources['source_only_repo'] = src_only_rc
    cache.record_source_repo_failure('failed_repo', 'https://example.org/failed.git', 'main', error='HTTP 404', permanent=True)

    exported = cache.get_data(version=3)
    validate_cache_data(exported)
    assert exported['release_platforms'] == {'ubuntu': ['noble']} and exported['tags'] == ['tier-1']
    assert set(exported['repositories']) == {'dual_repo', 'release_only_repo', 'source_only_repo', 'failed_repo'}
    assert 'metadata' not in exported['repositories']['release_only_repo']
    assert 'source' not in exported['repositories']['release_only_repo']['packages']['split_pkg']
    assert 'release' not in exported['repositories']['source_only_repo']['packages']['split_pkg']
    assert exported['repositories']['failed_repo']['source_failure']['permanent'] is True

    reloaded = DistributionCache('rolling', data=json.loads(json.dumps(exported)))
    assert reloaded.get_data(version=3) == exported
    assert reloaded.source_repo_resources['dual_repo'].get_metadata_truncation('readme') == {'kept_lines': 1, 'total_lines': 80}
    assert reloaded.source_repo_resources['dual_repo'].get_resource_truncation('dual_pkg', 'README.md') == {'kept_lines': 1, 'total_lines': 60}
    assert reloaded.release_resources['dual_pkg']['_truncation'] == {'README.md': {'kept_lines': 1, 'total_lines': 50}}
    assert reloaded.failed_source_repos['failed_repo']['error'] == 'HTTP 404'

    dist = Distribution(reloaded.distribution_file, [CachedManifestProvider(reloaded, None)], [CachedSourceManifestProvider(reloaded, None)])
    assert dist.get_source_repo_metadata('dual_repo', 'readme_filename', require_crawled=True) == 'README.rst'
    assert dist.get_source_repo_metadata('dual_repo', 'contributing_filename', require_crawled=True) == 'CONTRIBUTING.rst'
    assert dist.get_release_package_xml('split_pkg') is not None and dist.get_source_package_xml('split_pkg') is not None


def test_write_distribution_cache_and_warm_crawl_generated_at_skip_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    pinned_ts = '2026-01-01T00:00:00Z'

    # 1. Direct write_distribution_cache skip-unchanged & partial restore
    cache = DistributionCache('rolling', distribution_file_data=[_sample_dist_file_data()], config=CacheConfig.extended())
    cache.release_resources['my_pkg'] = {'version': '1.0.0-1', 'package.xml': pkg_xml('my_pkg', fmt=2)}
    dir1 = tmp_path / 'direct'
    dir1.mkdir()
    write_distribution_cache('rolling', cache, write_extended=True, output_dir=str(dir1))
    ext_json, ext_gz, leg_yaml, leg_gz = (dir1 / n for n in ('rolling-extended-cache.json', 'rolling-extended-cache.json.gz', 'rolling-cache.yaml', 'rolling-cache.yaml.gz'))
    pinned_bytes = _pin_generated_at(ext_json, ext_gz, pinned_ts)
    ext_mtime, leg_mtime = ext_gz.stat().st_mtime_ns, leg_gz.stat().st_mtime_ns

    cache_same = DistributionCache('rolling', data=json.loads(pinned_bytes.decode('utf-8')))
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=compress_gzip) as spy_gz:
        write_distribution_cache('rolling', cache_same, write_extended=True, output_dir=str(dir1), refresh_generated_at=False)
    assert spy_gz.call_count == 0 and cache_same.generated_at == pinned_ts
    assert ext_gz.stat().st_mtime_ns == ext_mtime and leg_gz.stat().st_mtime_ns == leg_mtime

    ext_json.unlink()
    leg_yaml.unlink()
    leg_gz.unlink()
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=compress_gzip) as spy_gz:
        write_distribution_cache('rolling', cache_same, write_extended=True, output_dir=str(dir1), refresh_generated_at=False)
    assert spy_gz.call_count == 1 and ext_gz.stat().st_mtime_ns == ext_mtime and leg_gz.exists() and ext_json.exists()

    cache_crawled = DistributionCache('rolling', data=json.loads(pinned_bytes.decode('utf-8')))
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=compress_gzip) as spy_gz:
        write_distribution_cache('rolling', cache_crawled, write_extended=True, output_dir=str(dir1))
    assert spy_gz.call_count == 1 and cache_crawled.generated_at != pinned_ts
    assert json.loads(decompress_gzip(ext_gz.read_bytes()).decode('utf-8'))['generated_at'] == cache_crawled.generated_at

    # 2. End-to-end cache_only preserves generated_at while warm crawl refreshes it
    index_path = write_index_and_distros(tmp_path / 'idx', {'rolling': _sample_dist_file_data()['repositories']})
    out_dir = tmp_path / 'e2e_out'
    out_dir.mkdir()
    cfg = CacheConfig({'release_package_resources': {'package.xml': True}, 'source_package_resources': {'package.xml': True}, 'source_repo_metadata': {}, 'min_update_delta': 3600})

    def fake_src(_repo, filepaths=None, metadata=None):
        rc = SourceRepositoryCache.from_ref('a' * 40)
        rc.add('my_pkg', '', pkg_xml('my_pkg', fmt=2), 'package.xml')
        return rc

    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config=cfg, output_dir=str(out_dir))

    e2e_json, e2e_gz = out_dir / 'rolling-extended-cache.json', out_dir / 'rolling-extended-cache.json.gz'
    _pin_generated_at(e2e_json, e2e_gz, pinned_ts)

    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=compress_gzip) as spy_gz:
        c_only = generate_distribution_caches(index_path, dist_names=['rolling'], cache_only=True, config=cfg, output_dir=str(out_dir))['rolling']
    assert c_only.generated_at == pinned_ts and spy_gz.call_count == 0

    with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=compress_gzip) as spy_gz:
        c_warm = generate_distribution_caches(index_path, dist_names=['rolling'], preclean=False, config=cfg, output_dir=str(out_dir))['rolling']
    assert c_warm.generated_at != pinned_ts and spy_gz.call_count == 1
    assert json.loads(e2e_json.read_text(encoding='utf-8'))['generated_at'] == c_warm.generated_at


def test_build_cache_workflow_defaults():
    workflow_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.github', 'workflows', 'build_cache.yaml')
    raw = open(workflow_path, 'r', encoding='utf-8').read()
    parsed = yaml.safe_load(raw)
    inputs = (parsed.get('on') or parsed.get(True))['workflow_call']['inputs']
    assert inputs['min-update-delta']['default'] == '21600'
    assert inputs['failure-retry-delta']['default'] == ''
    assert inputs['permanent-failure-retry-delta']['default'] == ''
    assert '--failure-retry-delta' in raw
    assert '--permanent-failure-retry-delta' in raw


@patch('rosdistro.distribution_cache.Git')
def test_update_distribution_short_and_uppercase_commit_shas(mock_git):
    sha, expired = 'abcdef0123456789' * 2 + 'abcdef01', datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)
    for ver, expect_kept in ((sha[:7], True), (sha.upper(), True), ('1234567', False)):
        dist = {'type': 'distribution', 'version': 2, 'repositories': {'r': {'source': {'type': 'git', 'url': 'https://example.com/r.git', 'version': ver}}}}
        c, rc = DistributionCache('rolling', distribution_file_data=dist), SourceRepositoryCache.from_ref(sha)
        rc.add('p', '', pkg_xml('p'), 'package.xml')
        rc.set_last_update_time(expired)
        c.source_repo_resources['r'] = rc
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': ''}
        c.update_distribution([dist])
        assert ('r' in c.source_repo_resources) is expect_kept and not c.failed_source_repos and not c._session_failed_source_repos
        if expect_kept:
            mock_git.return_value.command.assert_not_called()


def test_include_source_without_config_symmetric_and_warm_cacheable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    sha = 'a' * 40
    index_path = _write_multi_distro_index(tmp_path, {'rolling': 'pkg_a'})
    out_dir = tmp_path / 'out'
    rel_fps, src_args = [], []

    def fake_rel(_d, _r, pkg, fp='package.xml'):
        rel_fps.append(fp)
        return pkg_xml(pkg, fmt=2)

    def fake_src(repo, filepaths=None, metadata=None):
        src_args.append((list(filepaths or ()), list(metadata or ())))
        rc = SourceRepositoryCache.from_ref(sha)
        rc.add('pkg_a', 'pkg_a', pkg_xml('pkg_a', fmt=2), 'package.xml')
        return rc

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.rosdep_cache.build_rosdep_cache', side_effect=AssertionError('no rosdep')):
        generate_distribution_caches(index_path, dist_names=['rolling'], include_source=True, output_dir=str(out_dir))
    assert rel_fps == ['package.xml'] and src_args == [([], [])]
    assert (out_dir / 'rolling-cache.yaml').exists() and (out_dir / 'rolling-cache.yaml.gz').exists()
    assert not (out_dir / 'rolling-extended-cache.json').exists() and not (out_dir / 'rolling-extended-cache.json.gz').exists()
    assert 'pkg_a_repo' in load_cache_yaml((out_dir / 'rolling-cache.yaml').read_text(encoding='utf-8'))['source_repo_package_xmls']

    rel_fps.clear()
    src_args.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
            patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = {'returncode': 0, 'output': f'{sha}\trefs/heads/main\n'}
        warm = generate_distribution_caches(index_path, dist_names=['rolling'], include_source=True, output_dir=str(out_dir))['rolling']
    assert rel_fps == [] and src_args == [] and warm.source_repo_resources['pkg_a_repo'].ref() == sha


@pytest.mark.parametrize('compression,fname,exc', [
    (None, 'rolling-extended-cache.json', OSError('ENOSPC')),
    ('gzip', 'rolling-extended-cache.json.gz', KeyboardInterrupt('sigint')),
])
def test_write_cache_file_atomic_and_local_fallback(tmp_path, compression, fname, exc):
    target = tmp_path / fname
    original = compress_gzip(b'{"original":true}') if compression else b'{"original":true}'
    target.write_bytes(original)
    real_ntf = dcg.tempfile.NamedTemporaryFile

    def failing_ntf(*args, **kwargs):
        f = real_ntf(*args, **kwargs)
        orig_write = f.write
        def _boom(_data):
            orig_write(b'partial')
            raise exc
        f.write = _boom
        return f

    with patch.object(dcg.tempfile, 'NamedTemporaryFile', side_effect=failing_ntf), pytest.raises(type(exc)):
        dcg._write_cache_file('rolling', fname, str(target), 'test', b'{"new":true}', compression=compression)
    assert target.read_bytes() == original and list(tmp_path.iterdir()) == [target]

    with patch.object(dcg.os, 'replace', side_effect=OSError('replace failed')), pytest.raises(OSError):
        dcg._write_cache_file('rolling', fname, str(target), 'test', b'{"new":true}', compression=compression)
    assert target.read_bytes() == original and list(tmp_path.iterdir()) == [target]

    if compression is None:
        import stat
        if os.name != 'nt':
            fresh = tmp_path / 'fresh-cache.json'
            dcg._write_bytes_atomic(str(fresh), b'{}')
            u = os.umask(0o022)
            os.umask(u)
            assert stat.S_IMODE(fresh.stat().st_mode) == (0o666 & ~u)
            os.chmod(fresh, 0o640)
            dcg._write_bytes_atomic(str(fresh), b'{"v":2}')
            assert stat.S_IMODE(fresh.stat().st_mode) == 0o640
            fresh.unlink()
        index_path = _write_multi_distro_index(tmp_path / 'fb', {'rolling': 'pkg_a'})
        out_dir = tmp_path / 'fb_out'
        with patch('rosdistro.Distribution.default_manifest_providers', [_std_rel_provider()]), \
                patch('rosdistro.Distribution.default_source_manifest_providers', [_std_src_provider()]):
            generate_distribution_caches(index_path, dist_names=['rolling'], preclean=True, config='extended', output_dir=str(out_dir))
        (out_dir / 'rolling-extended-cache.json').write_bytes(b'{corrupt')
        recovered_gz = generate_distribution_caches(index_path, dist_names=['rolling'], cache_only=True, output_dir=str(out_dir))['rolling']
        assert recovered_gz.release_resources['pkg_a']['README.md'] == '# pkg_a README.md'
        (out_dir / 'rolling-extended-cache.json').write_bytes(b'{corrupt')
        (out_dir / 'rolling-extended-cache.json.gz').write_bytes(b'corrupt-gz')
        recovered_yaml = generate_distribution_caches(index_path, dist_names=['rolling'], cache_only=True, output_dir=str(out_dir))['rolling']
        assert 'pkg_a' in recovered_yaml.release_package_xmls
