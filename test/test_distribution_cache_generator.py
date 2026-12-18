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

