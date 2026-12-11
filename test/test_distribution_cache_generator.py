import datetime
import gzip
import json
import os
from unittest.mock import Mock, patch

from jsonschema import validate
import pytest
import yaml

from rosdistro import compress_gzip, decompress_gzip
from rosdistro.distribution_cache import DistributionCache
from rosdistro.distribution_cache_generator import (
    generate_distribution_cache,
    generate_distribution_caches,
)
from rosdistro.source_repository_cache import SourceRepositoryCache


SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'src', 'rosdistro', 'rosdistro_cache_3.schema.json'
)


def _load_schema():
    with open(SCHEMA_PATH, 'r') as f:
        return json.load(f)


def _sample_dist_file_data():
    return {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://example.com/my_repo.git',
                    'version': 'main',
                },
                'release': {
                    'packages': ['my_pkg'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://example.com/my_repo-release.git',
                    'version': '1.0.0-1',
                },
            }
        },
    }


@patch('rosdistro.distribution_cache_generator._get_cached_distribution')
def test_generate_distribution_cache_version_invalidation(mock_get_cached_distribution):
    mock_index = Mock()
    mock_dist = Mock()
    mock_cache = Mock()
    
    mock_pkg_name = "test_pkg"
    mock_dist.release_packages = {mock_pkg_name: Mock(repository_name="test_repo")}
    
    mock_repo = Mock()
    mock_repo.release_repository.version = "1.2.3-1"
    mock_dist.repositories = {"test_repo": mock_repo}
    
    mock_dist.get_release_package_xml.return_value = '<package format="2"><name>test_pkg</name><version>1.2.3</version><description>d</description><maintainer email="m@m.com">m</maintainer><license>l</license></package>'
    mock_dist.get_release_resource.return_value = "dummy"
    
    mock_cache.release_resources = {
        mock_pkg_name: {
            'version': '1.0.0-1',
            'package.xml': '<package format="2"><name>test_pkg</name><version>1.0.0</version><description>d</description><maintainer email="m@m.com">m</maintainer><license>l</license></package>'
        }
    }
    
    mock_get_cached_distribution.return_value = (mock_dist, mock_cache)
    
    generate_distribution_cache(mock_index, "distro_name")
    
    # The cache should have been invalidated and the new version added
    assert mock_cache.release_resources[mock_pkg_name] == {'version': '1.2.3-1'}

@patch('rosdistro.distribution_cache_generator._get_cached_distribution')
def test_generate_distribution_cache_version_match(mock_get_cached_distribution):
    mock_index = Mock()
    mock_dist = Mock()
    mock_cache = Mock()
    
    mock_pkg_name = "test_pkg"
    mock_dist.release_packages = {mock_pkg_name: Mock(repository_name="test_repo")}
    
    mock_repo = Mock()
    mock_repo.release_repository.version = "1.2.3-1"
    mock_dist.repositories = {"test_repo": mock_repo}
    
    mock_dist.get_release_package_xml.return_value = '<package format="2"><name>test_pkg</name><version>1.2.3</version><description>d</description><maintainer email="m@m.com">m</maintainer><license>l</license></package>'
    mock_dist.get_release_resource.return_value = "dummy"
    
    mock_cache.release_resources = {
        mock_pkg_name: {
            'version': '1.2.3-1',
            'package.xml': 'old_xml'
        }
    }
    
    mock_get_cached_distribution.return_value = (mock_dist, mock_cache)
    
    generate_distribution_cache(mock_index, "distro_name")
    
    # The cache should NOT have been cleared because versions match
    assert mock_cache.release_resources[mock_pkg_name]['version'] == '1.2.3-1'
    assert mock_cache.release_resources[mock_pkg_name]['package.xml'] == 'old_xml'


def test_source_repository_cache_last_update_time():
    repo_cache = SourceRepositoryCache.from_ref('abc1234')
    assert repo_cache.last_update_time() is None
    assert '_last_update_time' not in repo_cache.get_data()

    # Adding without incrementing update time leaves _last_update_time unset
    repo_cache.add('pkg_a', 'pkg_a', '<package/>', 'package.xml', increment_update_time=False)
    assert repo_cache.last_update_time() is None
    assert '_last_update_time' not in repo_cache.get_data()

    # Adding with increment_update_time=True sets repo-level _last_update_time as ISO string in data
    repo_cache.add('pkg_a', 'pkg_a', '<package/>', 'package.xml', increment_update_time=True)
    assert isinstance(repo_cache.last_update_time(), datetime.datetime)
    assert isinstance(repo_cache.get_data()['_last_update_time'], str)
    assert '_last_update_time' not in repo_cache['pkg_a']
    assert list(repo_cache) == ['pkg_a']

    # Re-initializing from get_data() preserves last_update_time
    reloaded = SourceRepositoryCache(dict(repo_cache.get_data()))
    assert reloaded.last_update_time() == repo_cache.last_update_time()


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_update_distribution_ttl_skip_recent(mock_git):
    dist_file_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)

    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    # Set update time to 10 minutes ago (well within the 1-hour TTL)
    recent_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
    repo_cache.set_last_update_time(recent_time)
    cache.source_repo_resources['my_repo'] = repo_cache

    cache.update_distribution([dist_file_data])

    # git ls-remote should be skipped because entry_age < min_update_delta
    mock_git.return_value.command.assert_not_called()
    assert 'my_repo' in cache.source_repo_resources
    # ttl_skip must not slide _last_update_time forward
    assert cache.source_repo_resources['my_repo'].last_update_time() == recent_time


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_update_distribution_ttl_expired_same_hash(mock_git):
    dist_file_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)

    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    # Set update time to 2 hours ago (expired past the 1-hour TTL)
    expired_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    repo_cache.set_last_update_time(expired_time)
    cache.source_repo_resources['my_repo'] = repo_cache

    mock_git.return_value.command.return_value = {
        'returncode': 0,
        'output': 'deadbeef\trefs/heads/main',
    }

    before = datetime.datetime.now(datetime.timezone.utc)
    cache.update_distribution([dist_file_data])

    mock_git.return_value.command.assert_called_once_with(
        'ls-remote', 'https://example.com/my_repo.git', 'main'
    )
    assert 'my_repo' in cache.source_repo_resources
    # _last_update_time must be refreshed when git ls-remote confirms the ref is unchanged
    refreshed_time = cache.source_repo_resources['my_repo'].last_update_time()
    assert refreshed_time is not None
    assert refreshed_time >= before

    # A subsequent update within min_update_delta should now take ttl_skip (no second ls-remote)
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once()
    assert cache.source_repo_resources['my_repo'].last_update_time() == refreshed_time


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_update_distribution_ttl_expired_different_hash(mock_git):
    dist_file_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)

    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    expired_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    repo_cache.set_last_update_time(expired_time)
    cache.source_repo_resources['my_repo'] = repo_cache

    mock_git.return_value.command.return_value = {
        'returncode': 0,
        'output': 'cafebabe\trefs/heads/main',
    }

    cache.update_distribution([dist_file_data])

    mock_git.return_value.command.assert_called_once_with(
        'ls-remote', 'https://example.com/my_repo.git', 'main'
    )
    # Cache entry should be dropped because remote hash changed
    assert 'my_repo' not in cache.source_repo_resources


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_schema_validation_and_yaml_roundtrip(mock_git):
    schema = _load_schema()
    dist_file_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)

    cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': '<package format="2"><name>my_pkg</name></package>',
        'README.md': '# my_pkg',
        'CHANGELOG.rst': 'Changelog',
    }

    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.set_stars(42)
    repo_cache.set_description('Test repository')
    repo_cache.set_tags(['ros2', 'test'])
    repo_cache.set_last_commit_time('2026-04-01T12:00:00Z')
    repo_cache.set_contributing('# Contributing Guide')
    repo_cache.set_readme('# Repo Root README')
    repo_cache.add('my_pkg', 'src/my_pkg', '<package format="2"><name>my_pkg</name></package>', 'package.xml')
    repo_cache.add('my_pkg', 'src/my_pkg', '# my_pkg', 'README.md')
    repo_cache.add('my_pkg', 'src/my_pkg', 'Changelog', 'CHANGELOG.rst')
    repo_cache.add('my_pkg', 'src/my_pkg', ['launch/my_pkg.launch.py'], 'launch_files')
    repo_cache.add('my_pkg', 'src/my_pkg', ['msg/MyMsg.msg'], 'msg_files')
    repo_cache.add('my_pkg', 'src/my_pkg', ['srv/MySrv.srv'], 'srv_files')
    repo_cache.add('my_pkg', 'src/my_pkg', ['action/MyAction.action'], 'action_files')
    cache.source_repo_resources['my_repo'] = repo_cache

    tar_repo_cache = SourceRepositoryCache.from_ref(None)
    tar_repo_cache.add('tar_pkg', 'tar_pkg-1.0', '<package format="2"><name>tar_pkg</name></package>', 'package.xml')
    cache.source_repo_resources['tar_repo'] = tar_repo_cache
    cache.record_source_repo_failure(
        'broken_repo',
        'https://github.com/example/broken_repo.git',
        'humble',
        error='HTTP Error 404: Not Found',
        permanent=True,
    )

    # Validate in-memory cache.get_data() against schema
    in_memory_data = cache.get_data()
    assert 'source_failure' in in_memory_data['repositories']['broken_repo']
    assert 'failed_source_repos' not in in_memory_data
    assert 'failed_source_repos' not in cache.get_legacy_data(include_source=True)
    validate(instance=in_memory_data, schema=schema)

    # Validate after JSON round-trip
    for dumped in (
        json.dumps(in_memory_data, allow_nan=False),
    ):
        loaded_data = json.loads(dumped)
        validate(instance=loaded_data, schema=schema)

        reloaded_cache = DistributionCache('rolling', data=loaded_data)
        assert isinstance(
            reloaded_cache.source_repo_resources['my_repo'].last_update_time(),
            datetime.datetime,
        )
        assert 'broken_repo' in reloaded_cache.failed_source_repos
        # Updating distribution immediately after reload should skip ls-remote due to TTL
        # and prune obsolete failed_source_repos entries not present in dist_file
        reloaded_cache.update_distribution([dist_file_data])
        mock_git.return_value.command.assert_not_called()
        assert 'my_repo' in reloaded_cache.source_repo_resources
        assert 'tar_repo' not in reloaded_cache.source_repo_resources
        assert 'broken_repo' not in reloaded_cache.failed_source_repos


def test_distribution_cache_v2_migration():
    schema = _load_schema()
    dist_file_data = _sample_dist_file_data()
    v2_data = {
        'type': 'cache',
        'version': 2,
        'name': 'rolling',
        'distribution_file': dist_file_data,
        'release_package_xmls': {
            'my_pkg': '<package><name>my_pkg</name></package>',
        },
        'source_repo_package_xmls': {
            'my_repo': {
                '_ref': 'deadbeef',
                'my_pkg': ['src/my_pkg', '<package><name>my_pkg</name></package>'],
            }
        },
    }

    cache = DistributionCache('rolling', data=v2_data)
    assert cache.version == 3
    assert cache.release_resources['my_pkg']['package.xml'] == '<package><name>my_pkg</name></package>'
    assert cache.source_repo_resources['my_repo']['my_pkg'] == {
        'package_path': 'src/my_pkg',
        'package.xml': '<package><name>my_pkg</name></package>',
    }
    validate(instance=cache.get_data(), schema=schema)


@patch('rosdistro.distribution_cache_generator.generate_distribution_cache')
@patch('rosdistro.distribution_cache_generator.get_index')
def test_cli_build_cache_writes_both_legacy_and_extended_files(
    mock_get_index, mock_gen_cache, tmp_path, monkeypatch
):
    from rosdistro.cli.rosdistro_build_cache import main
    from rosdistro.distribution_cache import CacheConfig

    monkeypatch.chdir(tmp_path)
    schema = _load_schema()
    dist_file_data = _sample_dist_file_data()

    config_file = tmp_path / 'cache_config.yaml'
    config_file.write_text(yaml.safe_dump({
        'release_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 50},
            'LICENSE': True,
        },
        'source_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 50},
        },
        'source_repo_metadata': {
            'stars': True,
        },
    }))

    cache = DistributionCache('rolling', distribution_file_data=dist_file_data, config=CacheConfig.from_file(str(config_file)))
    pkg_xml = '<package format="2"><name>my_pkg</name><version>1.0.0</version><description>d</description><maintainer email="a@b.c">a</maintainer><license>BSD</license></package>'
    cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': pkg_xml,
        'README.md': '# my_pkg',
        'LICENSE': None,
    }
    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.set_stars(99)
    repo_cache.add('my_pkg', 'src/my_pkg', pkg_xml, 'package.xml')
    cache.source_repo_resources['my_repo'] = repo_cache
    mock_get_index.return_value = Mock(distributions={'rolling': {}})
    mock_gen_cache.return_value = cache

    # Without --config or --extended, only the legacy Format 2 cache files are written
    rc_legacy_only = main(['index.yaml', 'rolling'])
    assert not rc_legacy_only
    assert (tmp_path / 'rolling-cache.yaml').exists()
    assert (tmp_path / 'rolling-cache.yaml.gz').exists()
    assert not (tmp_path / 'rolling-extended-cache.json').exists()
    assert not (tmp_path / 'rolling-extended-cache.json.gz').exists()

    # With --config (or --extended), both legacy Format 2 and extended Format 3 cache files are written
    rc = main(['index.yaml', 'rolling', '--config', str(config_file)])
    assert not rc

    assert (tmp_path / 'rolling-cache.yaml').exists()
    assert (tmp_path / 'rolling-cache.yaml.gz').exists()
    assert (tmp_path / 'rolling-extended-cache.json').exists()
    assert (tmp_path / 'rolling-extended-cache.json.gz').exists()

    legacy_loaded = yaml.safe_load((tmp_path / 'rolling-cache.yaml').read_text())
    assert legacy_loaded['version'] == 2
    assert legacy_loaded['release_package_xmls'] == {'my_pkg': pkg_xml}
    assert legacy_loaded['source_repo_package_xmls'] == {}

    ext_loaded = json.loads((tmp_path / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    ext_gz_loaded = json.loads(
        decompress_gzip((tmp_path / 'rolling-extended-cache.json.gz').read_bytes()).decode('utf-8')
    )
    assert ext_loaded == ext_gz_loaded
    assert ext_loaded['version'] == 3
    validate(instance=ext_loaded, schema=schema)
    assert ext_loaded['config']['release_package_resources']['LICENSE']['enabled'] is True
    assert ext_loaded['repositories']['my_repo']['packages']['my_pkg']['release']['LICENSE'] is None


def test_warm_cache_apply_config_upgrades_and_v2_migration_preserves_versions():
    from rosdistro.distribution_cache import CacheConfig

    dist_file_data = _sample_dist_file_data()
    pkg_xml = '<package format="2"><name>my_pkg</name><version>1.0.0</version><description>d</description><maintainer email="a@b.c">a</maintainer><license>BSD</license></package>'

    # 1. Migrating from v2 sets 'version' from distribution_file so warm rebuild does not drop it
    v2_input = {
        'type': 'cache',
        'version': 2,
        'name': 'rolling',
        'distribution_file': copy.deepcopy(dist_file_data) if 'copy' in globals() else dict(dist_file_data),
        'release_package_xmls': {'my_pkg': pkg_xml},
        'source_repo_package_xmls': {},
    }
    cache = DistributionCache('rolling', data=v2_input)
    assert 'release_resources' not in v2_input  # caller input not mutated
    assert cache.release_resources['my_pkg']['version'] == '1.0.0-1'
    assert cache.release_resources['my_pkg']['package.xml'] == pkg_xml

    # 2. Upgrading config to extended keeps package.xml; untruncated README.md survives max_lines increase,
    # while truncated README.md is invalidated when max_lines increases
    cache.apply_config(CacheConfig({'release_package_resources': {'README.md': {'max_lines': 15}}}))
    cache.release_resources['my_pkg']['README.md'] = 'short readme'
    assert cache.release_resources['my_pkg']['package.xml'] == pkg_xml

    # Untruncated 1-line README.md is kept when max_lines increases from 15 to 50
    cache.apply_config(CacheConfig({'release_package_resources': {'README.md': {'max_lines': 50}}}))
    assert cache.release_resources['my_pkg']['package.xml'] == pkg_xml
    assert cache.release_resources['my_pkg']['README.md'] == 'short readme'

    # Truncated README.md (recorded in _truncation) IS dropped when max_lines increases
    cache.release_resources['my_pkg']['README.md'] = '\n'.join(f'line {i}' for i in range(50))
    cache.release_resources['my_pkg']['_truncation'] = {
        'README.md': {'kept_lines': 50, 'total_lines': 80},
    }
    cache.apply_config(CacheConfig({'release_package_resources': {'README.md': {'max_lines': 100}}}))
    assert cache.release_resources['my_pkg']['package.xml'] == pkg_xml
    assert 'README.md' not in cache.release_resources['my_pkg']
    assert '_truncation' not in cache.release_resources['my_pkg']


@patch('rosdistro.distribution_cache_generator._get_cached_distribution')
def test_generate_distribution_cache_crawls_doc_only_repo(mock_get_cached_distribution):
    mock_index = Mock()
    mock_dist = Mock()
    mock_cache = Mock()
    mock_dist.release_packages = {}

    src_repo = Mock()
    src_repo.source_repository = Mock()
    src_repo.doc_repository = None

    doc_only_repo = Mock()
    doc_only_repo.source_repository = None
    doc_only_repo.doc_repository = Mock()

    release_only_repo = Mock()
    release_only_repo.source_repository = None
    release_only_repo.doc_repository = None

    mock_dist.repositories = {
        'a_src_repo': src_repo,
        'b_doc_only_repo': doc_only_repo,
        'c_release_only_repo': release_only_repo,
    }
    mock_get_cached_distribution.return_value = (mock_dist, mock_cache)

    generate_distribution_cache(mock_index, 'rolling', include_source=True)

    crawled_repos = [call.args[0] for call in mock_dist.get_source_repo_resources.call_args_list]
    assert sorted(crawled_repos) == ['a_src_repo', 'b_doc_only_repo']

    # When fallback_src_to_doc=False, only repositories with a 'source' entry are crawled
    mock_dist.get_source_repo_resources.reset_mock()
    generate_distribution_cache(
        mock_index, 'rolling', include_source=True, config={'fallback_src_to_doc': False}
    )
    crawled_repos_no_fallback = [call.args[0] for call in mock_dist.get_source_repo_resources.call_args_list]
    assert crawled_repos_no_fallback == ['a_src_repo']



@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_update_distribution_doc_only_repo(mock_git):
    dist_file_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'soar_ros': {
                'doc': {
                    'type': 'git',
                    'url': 'https://example.com/soar_ros.git',
                    'version': 'main',
                },
            },
        },
    }
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)

    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('soar_ros', '', '<package><name>soar_ros</name></package>', 'package.xml')
    expired_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    repo_cache.set_last_update_time(expired_time)
    cache.source_repo_resources['soar_ros'] = repo_cache

    # 1. Matching remote commit hash on doc_repository keeps the cache entry and refreshes TTL
    mock_git.return_value.command.return_value = {
        'returncode': 0,
        'output': 'deadbeef\trefs/heads/main',
    }
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once_with(
        'ls-remote', 'https://example.com/soar_ros.git', 'main'
    )
    assert 'soar_ros' in cache.source_repo_resources
    assert 'soar_ros' in cache.distribution_file.source_packages
    assert cache.source_repo_resources['soar_ros'].last_update_time() > expired_time

    # 2. Different remote commit hash on doc_repository invalidates the cache entry once TTL expires again
    cache.source_repo_resources['soar_ros'].set_last_update_time(expired_time)
    mock_git.return_value.command.reset_mock()
    mock_git.return_value.command.return_value = {
        'returncode': 0,
        'output': 'cafebabe\trefs/heads/main',
    }
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once_with(
        'ls-remote', 'https://example.com/soar_ros.git', 'main'
    )
    assert 'soar_ros' not in cache.source_repo_resources

    # 3. Disabling fallback_src_to_doc drops doc-only entries on apply_config and update_distribution
    cache.source_repo_resources['soar_ros'] = repo_cache
    cache.apply_config({'source_package_resources': {'package.xml': True}, 'fallback_src_to_doc': False})
    assert 'soar_ros' not in cache.source_repo_resources

    cache.source_repo_resources['soar_ros'] = repo_cache
    mock_git.return_value.command.reset_mock()
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_not_called()
    assert 'soar_ros' not in cache.source_repo_resources


def _make_pkg_xml(name, version='1.0.0'):
    return (
        f'<?xml version="1.0"?>'
        f'<package format="2">'
        f'<name>{name}</name>'
        f'<version>{version}</version>'
        f'<description>{name} description</description>'
        f'<maintainer email="dev@example.com">Dev</maintainer>'
        f'<license>BSD</license>'
        f'</package>'
    )


def _write_multi_distro_index(tmp_path, distros):
    index_data = {
        'type': 'index',
        'version': 4,
        'distributions': {},
    }
    for dist_name, pkg_name in distros.items():
        dist_dir = tmp_path / dist_name
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
            'type': 'distribution',
            'version': 2,
            'repositories': {
                f'{pkg_name}_repo': {
                    'source': {
                        'type': 'git',
                        'url': f'https://github.com/org/{pkg_name}.git',
                        'version': 'main',
                    },
                    'release': {
                        'packages': [pkg_name],
                        'tags': {'release': f'release/{dist_name}/{{package}}/{{version}}'},
                        'url': f'https://github.com/org/{pkg_name}-release.git',
                        'version': '1.0.0-1',
                    },
                },
            },
        }))
        index_data['distributions'][dist_name] = {
            'distribution': [f'{dist_name}/distribution.yaml'],
            'distribution_status': 'active',
            'distribution_type': 'ros2',
            'python_version': 3,
        }
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump(index_data))
    return str(index_path)


def _make_source_cache_for_pkg(pkg_name, sha):
    rc = SourceRepositoryCache.from_ref(sha)
    rc.set_stars(5)
    rc.set_description(f'{pkg_name} repo')
    rc.set_tags(['ros2'])
    rc.set_last_commit_time('2026-04-01T12:00:00Z')
    rc.set_contributing('# Contributing')
    rc.set_readme('# Root README')
    rc.add(pkg_name, pkg_name, _make_pkg_xml(pkg_name), 'package.xml')
    rc.add(pkg_name, pkg_name, f'# {pkg_name}', 'README.md')
    rc.add(pkg_name, pkg_name, '1.0.0\n* init', 'CHANGELOG.rst')
    rc.add(pkg_name, pkg_name, [], 'launch_files')
    rc.add(pkg_name, pkg_name, [], 'msg_files')
    rc.add(pkg_name, pkg_name, [], 'srv_files')
    rc.add(pkg_name, pkg_name, [], 'action_files')
    rc.add(pkg_name, pkg_name, {}, 'msg_definitions')
    rc.add(pkg_name, pkg_name, {}, 'srv_definitions')
    rc.add(pkg_name, pkg_name, {}, 'action_definitions')
    rc.add(pkg_name, pkg_name, {}, 'plugin_definitions')
    rc.add(pkg_name, pkg_name, {}, 'launch_summaries')
    return rc


def test_generate_distribution_caches_writes_to_output_dir_per_distro_and_reuses_on_restart(tmp_path, monkeypatch):
    from rosdistro import distribution_cache_generator as dcg

    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(
        tmp_path, {'distro_a': 'pkg_a', 'distro_b': 'pkg_b', 'distro_c': 'pkg_c'}
    )

    # 1. Default output_dir=None does not write any files to disk
    def fake_gen_only(index, dist_name, **kwargs):
        dist_data = yaml.safe_load((tmp_path / dist_name / 'distribution.yaml').read_text())
        return DistributionCache(dist_name, distribution_file_data=dist_data)

    with patch('rosdistro.distribution_cache_generator.generate_distribution_cache', side_effect=fake_gen_only):
        caches = generate_distribution_caches(index_path, dist_names=['distro_a'])
    assert list(caches.keys()) == ['distro_a']
    assert not (tmp_path / 'distro_a-cache.yaml').exists()

    # 2. Explicit output_dir writes each distro before moving to the next
    out_dir = tmp_path / 'cache_out'
    events = []
    real_write = dcg.write_distribution_cache

    def fake_gen_with_order(index, dist_name, **kwargs):
        events.append(('generate', dist_name))
        dist_data = yaml.safe_load((tmp_path / dist_name / 'distribution.yaml').read_text())
        return DistributionCache(dist_name, distribution_file_data=dist_data)

    def tracking_write(dist_name, cache, **kwargs):
        events.append(('write', dist_name))
        return real_write(dist_name, cache, **kwargs)

    with patch('rosdistro.distribution_cache_generator.generate_distribution_cache', side_effect=fake_gen_with_order), \
         patch('rosdistro.distribution_cache_generator.write_distribution_cache', side_effect=tracking_write):
        caches = generate_distribution_caches(
            index_path,
            dist_names=['distro_a', 'distro_b', 'distro_c'],
            config='extended',
            output_dir=str(out_dir),
        )

    assert list(caches.keys()) == ['distro_a', 'distro_b', 'distro_c']
    assert events == [
        ('generate', 'distro_a'),
        ('write', 'distro_a'),
        ('generate', 'distro_b'),
        ('write', 'distro_b'),
        ('generate', 'distro_c'),
        ('write', 'distro_c'),
    ]
    for dist_name in ('distro_a', 'distro_b', 'distro_c'):
        assert (out_dir / f'{dist_name}-cache.yaml').exists()
        assert (out_dir / f'{dist_name}-extended-cache.json').exists()
        assert not (tmp_path / f'{dist_name}-cache.yaml').exists()

    # 3. Restarting with the same custom output_dir reuses cached files from output_dir
    out_dir_2 = tmp_path / 'cache_out_restart'
    rel_calls = []
    src_calls = []

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        rel_calls.append((dist_name, pkg_name, filepath))
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_src(repo, filepaths=None, metadata=None):
        pkg_name = repo.name[:-len('_repo')]
        src_calls.append(pkg_name)
        return _make_source_cache_for_pkg(pkg_name, 'a' * 40)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        generate_distribution_caches(
            index_path, dist_names=['distro_a'], config='extended', output_dir=str(out_dir_2)
        )
    assert len(rel_calls) == 3
    assert src_calls == ['pkg_a']

    rel_calls.clear()
    src_calls.clear()
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        generate_distribution_caches(
            index_path, dist_names=['distro_a', 'distro_b'], config='extended', output_dir=str(out_dir_2)
        )
    assert [c[0] for c in rel_calls] == ['distro_b', 'distro_b', 'distro_b']
    assert src_calls == ['pkg_b']
    mock_git.return_value.command.assert_not_called()
    assert (out_dir_2 / 'distro_b-extended-cache.json').exists()


def test_cli_build_cache_writes_each_distro_before_starting_next(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main
    from rosdistro import distribution_cache_generator as dcg

    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a', 'distro_b': 'pkg_b'})
    distro_a_files_seen_when_b_started = {}
    written_calls = []
    real_write = dcg.write_distribution_cache

    def tracking_write(dist_name, cache, **kwargs):
        written_calls.append(dist_name)
        return real_write(dist_name, cache, **kwargs)

    def fake_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if dist_name == 'distro_b' and not distro_a_files_seen_when_b_started:
            for fname in (
                'distro_a-cache.yaml',
                'distro_a-cache.yaml.gz',
                'distro_a-extended-cache.json',
                'distro_a-extended-cache.json.gz',
            ):
                p = tmp_path / fname
                distro_a_files_seen_when_b_started[fname] = p.exists()
            # Verify the already-written files are complete and readable before distro_b finishes
            loaded = json.loads((tmp_path / 'distro_a-extended-cache.json').read_text(encoding='utf-8'))
            assert loaded['name'] == 'distro_a'
            assert 'release' in loaded['repositories']['pkg_a_repo']['packages']['pkg_a']
            with gzip.open(tmp_path / 'distro_a-cache.yaml.gz', 'rb') as gz:
                gz_loaded = yaml.safe_load(gz.read())
            assert gz_loaded['name'] == 'distro_a'
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_source_mp(repo, filepaths=None, metadata=None):
        pkg_name = repo.name[:-len('_repo')]
        return _make_source_cache_for_pkg(pkg_name, 'a' * 40 if pkg_name == 'pkg_a' else 'b' * 40)

    with patch('rosdistro.distribution_cache_generator.write_distribution_cache', side_effect=tracking_write), \
         patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]):
        rc = main([index_path, 'distro_a', 'distro_b', '--extended'])

    assert not rc
    assert distro_a_files_seen_when_b_started == {
        'distro_a-cache.yaml': True,
        'distro_a-cache.yaml.gz': True,
        'distro_a-extended-cache.json': True,
        'distro_a-extended-cache.json.gz': True,
    }
    assert written_calls == ['distro_a', 'distro_b']


def test_cli_build_cache_preserves_completed_distro_on_crash_and_reuses_on_restart(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main

    monkeypatch.chdir(tmp_path)
    schema = _load_schema()
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a', 'distro_b': 'pkg_b'})

    # Run 1 (cold start): distro_a completes, then process crashes while indexing distro_b
    run1_rel_calls = []
    run1_src_calls = []

    def run1_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        run1_rel_calls.append((dist_name, pkg_name, filepath))
        if dist_name == 'distro_b':
            raise KeyboardInterrupt('simulated crash during distro_b')
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def run1_source_mp(repo, filepaths=None, metadata=None):
        pkg_name = repo.name[:-len('_repo')]
        run1_src_calls.append(pkg_name)
        return _make_source_cache_for_pkg(pkg_name, '1' * 40)

    with patch('rosdistro.Distribution.default_manifest_providers', [run1_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [run1_source_mp]):
        with pytest.raises(KeyboardInterrupt, match='simulated crash during distro_b'):
            main([index_path, 'distro_a', 'distro_b', '--extended'])

    # distro_a must already be persisted to disk; distro_b must not exist
    for fname in (
        'distro_a-cache.yaml',
        'distro_a-cache.yaml.gz',
        'distro_a-extended-cache.json',
        'distro_a-extended-cache.json.gz',
    ):
        assert (tmp_path / fname).exists()
    for fname in (
        'distro_b-cache.yaml',
        'distro_b-cache.yaml.gz',
        'distro_b-extended-cache.json',
        'distro_b-extended-cache.json.gz',
    ):
        assert not (tmp_path / fname).exists()

    ext_a = json.loads((tmp_path / 'distro_a-extended-cache.json').read_text(encoding='utf-8'))
    validate(instance=ext_a, schema=schema)
    assert 'release' in ext_a['repositories']['pkg_a_repo']['packages']['pkg_a']
    assert 'source' in ext_a['repositories']['pkg_a_repo']['packages']['pkg_a']
    assert 'metadata' in ext_a['repositories']['pkg_a_repo']

    # Run 2 (restart with same command): distro_a is reused from cache with ZERO remote fetches,
    # and distro_b now completes and is written out.
    run2_rel_calls = []
    run2_src_calls = []

    def run2_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        run2_rel_calls.append((dist_name, pkg_name, filepath))
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def run2_source_mp(repo, filepaths=None, metadata=None):
        pkg_name = repo.name[:-len('_repo')]
        run2_src_calls.append(pkg_name)
        return _make_source_cache_for_pkg(pkg_name, '2' * 40)

    with patch('rosdistro.Distribution.default_manifest_providers', [run2_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [run2_source_mp]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        rc = main([index_path, 'distro_a', 'distro_b', '--extended'])

    assert not rc
    # distro_a was loaded from the locally cached files written in Run 1 -> zero network calls!
    assert [c[0] for c in run2_rel_calls] == ['distro_b', 'distro_b', 'distro_b']
    assert run2_src_calls == ['pkg_b']
    mock_git.return_value.command.assert_not_called()

    ext_b = json.loads((tmp_path / 'distro_b-extended-cache.json').read_text(encoding='utf-8'))
    validate(instance=ext_b, schema=schema)
    assert 'release' in ext_b['repositories']['pkg_b_repo']['packages']['pkg_b']
    assert 'source' in ext_b['repositories']['pkg_b_repo']['packages']['pkg_b']
    assert 'metadata' in ext_b['repositories']['pkg_b_repo']


def test_cli_build_cache_writes_completed_distros_when_another_distro_errors(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main

    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(
        tmp_path, {'distro_a': 'pkg_a', 'distro_b': 'pkg_b', 'distro_c': 'pkg_c'}
    )

    def fake_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if dist_name == 'distro_b':
            # Missing package.xml triggers RuntimeError for distro_b in --strict mode
            return None
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_source_mp(repo, filepaths=None, metadata=None):
        pkg_name = repo.name[:-len('_repo')]
        return _make_source_cache_for_pkg(pkg_name, '3' * 40)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]):
        rc = main([index_path, 'distro_a', 'distro_b', 'distro_c', '--extended', '--strict'])

    assert rc == 1
    for ok_dist in ('distro_a', 'distro_c'):
        assert (tmp_path / f'{ok_dist}-cache.yaml').exists()
        assert (tmp_path / f'{ok_dist}-cache.yaml.gz').exists()
        assert (tmp_path / f'{ok_dist}-extended-cache.json').exists()
        assert (tmp_path / f'{ok_dist}-extended-cache.json.gz').exists()
    assert not (tmp_path / 'distro_b-cache.yaml').exists()
    assert not (tmp_path / 'distro_b-extended-cache.json').exists()


def test_cli_build_cache_tolerates_release_package_errors_by_default(tmp_path, monkeypatch, caplog):
    import logging
    from rosdistro.cli.rosdistro_build_cache import main

    monkeypatch.chdir(tmp_path)
    schema = _load_schema()
    dist_dir = tmp_path / 'hydro'
    dist_dir.mkdir(parents=True, exist_ok=True)
    dist_yaml = dist_dir / 'distribution.yaml'
    dist_yaml.write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'repo_ok': {
                'release': {
                    'packages': ['pkg_ok'],
                    'tags': {'release': 'release/hydro/{package}/{version}'},
                    'url': 'https://example.com/repo_ok-release.git',
                    'version': '1.0.0-1',
                },
                'source': {
                    'type': 'git',
                    'url': 'https://example.com/repo_ok.git',
                    'version': 'main',
                },
            },
            'repo_missing': {
                'release': {
                    'packages': ['pkg_missing'],
                    'tags': {'release': 'release/hydro/{package}/{version}'},
                    'url': 'https://example.com/repo_missing-release.git',
                    'version': '1.0.0-1',
                },
            },
            'repo_invalid': {
                'release': {
                    'packages': ['pkg_invalid'],
                    'tags': {'release': 'release/hydro/{package}/{version}'},
                    'url': 'https://example.com/repo_invalid-release.git',
                    'version': '1.0.0-1',
                },
            },
            'repo_mismatch': {
                'release': {
                    'packages': ['pkg_mismatch'],
                    'tags': {'release': 'release/hydro/{package}/{version}'},
                    'url': 'https://example.com/repo_mismatch-release.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }))
    index_path = tmp_path / 'index.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {
            'hydro': {'distribution': ['hydro/distribution.yaml']},
        },
    }))

    def fake_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if pkg_name == 'pkg_missing':
            return None
        if pkg_name == 'pkg_invalid' and filepath == 'package.xml':
            return '<package format="2"><name>pkg_invalid</name></package>'
        if pkg_name == 'pkg_mismatch' and filepath == 'package.xml':
            return _make_pkg_xml('pkg_mismatch', version='2.0.0')
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name, version='1.0.0')
        return f'# {pkg_name} {filepath}'

    def fake_source_mp(repo, filepaths=None, metadata=None):
        return _make_source_cache_for_pkg('pkg_ok', '4' * 40)

    with caplog.at_level(logging.WARNING, logger='rosdistro'), \
         patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]):
        rc = main([str(index_path), 'hydro', '--extended'])

    # Default mode logs release package errors as non-fatal, writes the cache, and exits 0
    assert not rc
    for fname in (
        'hydro-cache.yaml',
        'hydro-cache.yaml.gz',
        'hydro-extended-cache.json',
        'hydro-extended-cache.json.gz',
    ):
        assert (tmp_path / fname).exists()

    ext = json.loads((tmp_path / 'hydro-extended-cache.json').read_text(encoding='utf-8'))
    validate(instance=ext, schema=schema)
    assert 'release' in ext['repositories']['repo_ok']['packages']['pkg_ok']
    assert 'release' in ext['repositories']['repo_mismatch']['packages']['pkg_mismatch']
    # Failed missing/invalid packages should not leave broken or empty version-only stubs
    assert 'pkg_missing' not in ext['repositories']['repo_missing']['packages']
    assert 'pkg_invalid' not in ext['repositories']['repo_invalid']['packages']
    assert 'metadata' in ext['repositories']['repo_ok']
    assert 'source' in ext['repositories']['repo_ok']['packages']['pkg_ok']

    legacy = yaml.safe_load((tmp_path / 'hydro-cache.yaml').read_text())
    assert 'pkg_ok' in legacy['release_package_xmls']
    assert 'pkg_missing' not in legacy['release_package_xmls']
    assert 'pkg_invalid' not in legacy['release_package_xmls']

    log_text = caplog.text
    assert 'missing package.xml file for package "pkg_missing"' in log_text
    assert 'invalid package.xml file for package "pkg_invalid"' in log_text
    assert 'different version in package.xml (2.0.0) for package "pkg_mismatch"' in log_text


def test_cli_build_cache_fatal_distro_error_still_fails_in_default_mode(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main

    monkeypatch.chdir(tmp_path)
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a'})

    def fake_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_source_mp(repo, filepaths=None, metadata=None):
        return _make_source_cache_for_pkg('pkg_a', '5' * 40)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]):
        rc = main([index_path, 'distro_a', 'nonexistent_distro', '--extended'])

    # Unbuildable distro (unknown distribution) still returns exit code 1, while distro_a is written
    assert rc == 1
    assert (tmp_path / 'distro_a-cache.yaml').exists()
    assert (tmp_path / 'distro_a-extended-cache.json').exists()
    assert not (tmp_path / 'nonexistent_distro-cache.yaml').exists()


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_refreshes_missing_known_ref_and_preserves_pinned(mock_git):
    dist_file_data = _sample_dist_file_data()
    mock_git.return_value.command.return_value = {
        'returncode': 0,
        'output': 'deadbeef\trefs/heads/main',
    }

    # 1. Missing _last_update_time (e.g. migrated from Format 2) gets populated after ls-remote
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)
    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add(
        'my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml',
        increment_update_time=False,
    )
    assert repo_cache.last_update_time() is None
    cache.source_repo_resources['my_repo'] = repo_cache

    before = datetime.datetime.now(datetime.timezone.utc)
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once()
    assert cache.source_repo_resources['my_repo'].last_update_time() >= before

    # Subsequent update now takes ttl_skip
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once()

    # 2. Verification via known_remote_refs also refreshes _last_update_time
    mock_git.reset_mock()
    cache2 = DistributionCache('rolling', distribution_file_data=dist_file_data)
    repo_cache2 = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache2.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)
    repo_cache2.set_last_update_time(expired)
    cache2.source_repo_resources['my_repo'] = repo_cache2

    known_refs = {('https://example.com/my_repo.git', 'main'): 'deadbeef'}
    before2 = datetime.datetime.now(datetime.timezone.utc)
    cache2.update_distribution([dist_file_data], known_remote_refs=known_refs)
    mock_git.return_value.command.assert_not_called()
    assert cache2.source_repo_resources['my_repo'].last_update_time() >= before2

    # 3. Pinned 40-char commit hash does not touch _last_update_time
    pinned_sha = 'a' * 40
    pinned_dist = _sample_dist_file_data()
    pinned_dist['repositories']['my_repo']['source']['version'] = pinned_sha
    cache3 = DistributionCache('rolling', distribution_file_data=pinned_dist)
    repo_cache3 = SourceRepositoryCache.from_ref(pinned_sha)
    repo_cache3.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    repo_cache3.set_last_update_time(expired)
    cache3.source_repo_resources['my_repo'] = repo_cache3

    cache3.update_distribution([pinned_dist])
    mock_git.return_value.command.assert_not_called()
    assert cache3.source_repo_resources['my_repo'].last_update_time() == expired


@patch('rosdistro.distribution_cache.Git')
def test_distribution_cache_tz_aware_timestamps_and_zero_min_update_delta(mock_git):
    dist_file_data = _sample_dist_file_data()
    mock_git.return_value.command.return_value = {
        'returncode': 0,
        'output': 'deadbeef\trefs/heads/main',
    }

    # 1. Fresh timezone-aware UTC timestamp takes ttl_skip without raising TypeError
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data)
    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    recent_utc = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
    repo_cache.set_last_update_time(recent_utc)
    cache.source_repo_resources['my_repo'] = repo_cache

    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_not_called()
    assert cache.source_repo_resources['my_repo'].last_update_time() == recent_utc

    # 2. Expired timezone-aware UTC timestamp runs ls-remote and preserves tzinfo on refresh
    expired_utc = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    cache.source_repo_resources['my_repo'].set_last_update_time(expired_utc)
    before_utc = datetime.datetime.now(datetime.timezone.utc)
    cache.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once()
    refreshed_utc = cache.source_repo_resources['my_repo'].last_update_time()
    assert refreshed_utc.tzinfo == datetime.timezone.utc
    assert refreshed_utc >= before_utc

    # 3. Timezone-aware failed_at timestamps work with is_source_repo_failed and pruning
    cache.record_source_repo_failure(
        'my_repo',
        'https://example.com/my_repo.git',
        'main',
        error='temporary error',
        failed_at=recent_utc,
    )
    cache._session_failed_source_repos.clear()
    assert cache.is_source_repo_failed('my_repo', 'https://example.com/my_repo.git', 'main') is True
    assert cache.is_source_repo_failed(
        'my_repo', 'https://example.com/my_repo.git', 'main', now=datetime.datetime.now()
    ) is True
    del cache.source_repo_resources['my_repo']
    cache.record_source_repo_failure(
        'my_repo',
        'https://example.com/my_repo.git',
        'main',
        error='old error',
        failed_at=expired_utc,
    )
    cache._session_failed_source_repos.clear()
    cache.update_distribution([dist_file_data])
    assert 'my_repo' not in cache.failed_source_repos

    # 4. min_update_delta=0 forces ls-remote even when timestamp is fresh or slightly in the future
    mock_git.reset_mock()
    cache_zero = DistributionCache(
        'rolling', distribution_file_data=dist_file_data, config={'min_update_delta': 0}
    )
    future_repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    future_repo_cache.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    future_repo_cache.set_last_update_time(datetime.datetime.now() + datetime.timedelta(minutes=5))
    cache_zero.source_repo_resources['my_repo'] = future_repo_cache
    cache_zero.update_distribution([dist_file_data])
    mock_git.return_value.command.assert_called_once()


def test_cli_build_cache_min_update_delta_override(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main, parse_args

    # Negative values are rejected by argparse
    with pytest.raises(SystemExit):
        parse_args(['index.yaml', '--min-update-delta', '-1'])

    monkeypatch.chdir(tmp_path)
    schema = _load_schema()
    index_path = _write_multi_distro_index(tmp_path, {'distro_a': 'pkg_a'})
    head_sha = 'a' * 40

    def fake_release_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_source_mp(repo, filepaths=None, metadata=None):
        return _make_source_cache_for_pkg('pkg_a', head_sha)

    # Run 1: populate extended cache on disk
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]):
        rc = main([index_path, 'distro_a', '--extended'])
    assert not rc

    # Backdate metadata.last_update_time by 2 hours in the on-disk extended cache
    from rosdistro.common import format_utc_timestamp, parse_iso_timestamp
    ext_path = tmp_path / 'distro_a-extended-cache.json'
    ext_data = json.loads(ext_path.read_text(encoding='utf-8'))
    two_hours_ago = format_utc_timestamp(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2))
    ext_data['repositories']['pkg_a_repo']['metadata']['last_update_time'] = two_hours_ago
    ext_path.write_text(json.dumps(ext_data), encoding='utf-8')

    ls_remote_result = {'returncode': 0, 'output': '%s\trefs/heads/main' % head_sha}

    # Run 2: --min-update-delta 86400 treats 2-hour-old entry as fresh -> skips ls-remote
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = ls_remote_result
        rc = main([index_path, 'distro_a', '--extended', '--min-update-delta', '86400'])
    assert not rc
    mock_git.return_value.command.assert_not_called()
    reloaded_after_2 = json.loads(ext_path.read_text(encoding='utf-8'))
    validate(instance=reloaded_after_2, schema=schema)
    assert reloaded_after_2['config']['min_update_delta'] == 86400
    assert reloaded_after_2['repositories']['pkg_a_repo']['metadata']['last_update_time'] == two_hours_ago

    # Run 3: --min-update-delta 0 forces ls-remote and refreshes metadata.last_update_time on disk
    before_run3 = datetime.datetime.now(datetime.timezone.utc)
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = ls_remote_result
        rc = main([index_path, 'distro_a', '--extended', '--min-update-delta', '0'])
    assert not rc
    mock_git.return_value.command.assert_called_once()
    reloaded_after_3 = json.loads(ext_path.read_text(encoding='utf-8'))
    assert reloaded_after_3['config']['min_update_delta'] == 0
    refreshed_ts = parse_iso_timestamp(
        reloaded_after_3['repositories']['pkg_a_repo']['metadata']['last_update_time']
    )
    assert refreshed_ts >= before_run3

    # Run 4: immediate hot rerun with default TTL (3600s) skips ls-remote because Run 3 refreshed timestamp
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_release_mp]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_source_mp]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        mock_git.return_value.command.return_value = ls_remote_result
        rc = main([index_path, 'distro_a', '--extended'])
    assert not rc
    mock_git.return_value.command.assert_not_called()


def test_generate_distribution_caches_converts_local_index_to_file_uri_and_loads_utf8_cache(tmp_path):
    from rosdistro import distribution_cache_generator as dcg
    from rosdistro.common import path_to_url

    # 1. Local index inside a directory with spaces works end-to-end
    spaced_dir = tmp_path / 'my rosdistro'
    spaced_dir.mkdir()
    index_path = _write_multi_distro_index(spaced_dir, {'distro_a': 'pkg_a'})

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            return (
                '<?xml version="1.0"?><package format="2">'
                f'<name>{pkg_name}</name><version>1.0.0</version>'
                '<description>UTF-8 author René</description>'
                '<maintainer email="dev@example.com">René</maintainer>'
                '<license>BSD</license></package>'
            )
        return None

    out_dir = tmp_path / 'out'
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        caches = generate_distribution_caches(
            index_path, dist_names=['distro_a'], preclean=True, output_dir=str(out_dir)
        )
    assert 'René' in caches['distro_a'].release_package_xmls['pkg_a']

    # Uncompressed local cache file with UTF-8 content reloads cleanly via _load_local_cache_file
    (out_dir / 'distro_a-cache.yaml.gz').unlink()
    reloaded, loaded_path = dcg._load_local_cache_file('distro_a', path=str(out_dir / 'distro_a-cache.yaml'))
    assert loaded_path.endswith('distro_a-cache.yaml')
    assert 'René' in reloaded.release_package_xmls['pkg_a']

    # 2. Local index path is converted to a percent-encoded RFC 8089 file:/// URI before get_index
    seen_urls = []

    class _FakeIndex:
        distributions = {}

    def fake_get_index(url):
        seen_urls.append(url)
        return _FakeIndex()

    with patch('rosdistro.distribution_cache_generator.get_index', side_effect=fake_get_index):
        generate_distribution_caches(index_path, dist_names=[])

    assert seen_urls == [path_to_url(index_path)]
    assert seen_urls[0].startswith('file:///')
    assert 'my%20rosdistro/index-v4.yaml' in seen_urls[0]
    assert '\\' not in seen_urls[0]


def test_interface_definitions_schema_draft202012_and_rejections():
    import copy

    from jsonschema import Draft202012Validator, ValidationError
    from rosdistro.distribution_cache import CacheConfig

    schema = _load_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    dist_file_data = _sample_dist_file_data()
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data, config=CacheConfig.extended())
    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('my_pkg', 'src/my_pkg', '<package format="2"><name>my_pkg</name></package>', 'package.xml')
    repo_cache.add('my_pkg', 'src/my_pkg', ['msg/A.msg', 'msg/Broken.msg'], 'msg_files')
    repo_cache.add('my_pkg', 'src/my_pkg', {'msg/A.msg': 'int32 a', 'msg/Broken.msg': None}, 'msg_definitions')
    repo_cache.add('my_pkg', 'src/my_pkg', {}, 'srv_definitions')
    repo_cache.add('my_pkg', 'src/my_pkg', None, 'action_definitions')
    cache.source_repo_resources['my_repo'] = repo_cache

    valid_data = cache.get_data(version=3)
    validator.validate(valid_data)

    # V2 export stays completely free of V3 fields
    v2_data = cache.get_legacy_data(include_source=True)
    assert v2_data['source_repo_package_xmls']['my_repo'] == {
        '_ref': 'deadbeef',
        'my_pkg': ['src/my_pkg', '<package format="2"><name>my_pkg</name></package>'],
    }

    for field in ('msg_definitions', 'srv_definitions', 'action_definitions'):
        for bad_value in ('not-a-dict', ['msg/A.msg'], 42, {'msg/A.msg': 123}, {'msg/A.msg': ['line']}):
            broken = copy.deepcopy(valid_data)
            broken['repositories']['my_repo']['packages']['my_pkg']['source'][field] = bad_value
            with pytest.raises(ValidationError):
                validator.validate(broken)


def test_warm_cache_upgrade_and_yaml_aliasing_for_interface_definitions():
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.manifest_provider.cache import CachedSourceManifestProvider

    dist_file_data = _sample_dist_file_data()
    # Simulate an older V3 warm cache built before *_definitions existed
    old_data = {
        'type': 'cache',
        'version': 3,
        'name': 'rolling',
        'generated_at': '2026-12-09T12:00:00Z',
        'config': {
            'release_package_resources': {'package.xml': {'enabled': True}},
            'source_package_resources': {
                'package.xml': {'enabled': True},
                'msg_files': {'enabled': True},
            },
            'source_repo_metadata': {},
        },
        'repositories': {
            'my_repo': {
                'distribution': dist_file_data['repositories']['my_repo'],
                'metadata': {'ref': 'deadbeef'},
                'packages': {
                    'my_pkg': {
                        'release': {'version': '1.0.0-1', 'package.xml': _make_pkg_xml('my_pkg')},
                        'source': {
                            'package_path': 'src/my_pkg',
                            'package.xml': _make_pkg_xml('my_pkg'),
                            'msg_files': ['msg/Big.msg'],
                        },
                    },
                },
            },
        },
    }
    cache = DistributionCache('rolling', data=old_data)
    assert cache.is_source_resource_crawled('msg_files', pkg_name='my_pkg') is True
    assert cache.is_source_resource_crawled('msg_definitions', pkg_name='my_pkg') is False

    # Enabling msg_definitions invalidates source_repo_resources while preserving release_resources
    cache.apply_config(CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'msg_files': True,
            'msg_definitions': True,
        },
    }))
    assert 'my_pkg' in cache.release_resources
    assert cache.source_repo_resources == {}
    assert cache.is_source_resource_crawled('msg_definitions', pkg_name='my_pkg') is False

    # Re-fetching populates sanitized, untruncated (>100 lines) definitions
    shared_big_msg = '\n'.join(
        ['# Header comment with units [m]  '] + [f'float64 field_{i} {i}.0  ' for i in range(115)]
    ) + '\r\n\r\n'

    def fake_source_provider(repo, filepaths=None, metadata=None):
        assert 'msg_definitions' in filepaths
        rc = SourceRepositoryCache.from_ref('deadbeef')
        rc.add('pkg_one', 'pkg_one', _make_pkg_xml('pkg_one'), 'package.xml')
        rc.add('pkg_one', 'pkg_one', ['msg/Big.msg'], 'msg_files')
        rc.add('pkg_one', 'pkg_one', {'msg/Big.msg': str(shared_big_msg)}, 'msg_definitions')
        rc.add('pkg_two', 'pkg_two', _make_pkg_xml('pkg_two'), 'package.xml')
        rc.add('pkg_two', 'pkg_two', ['msg/Copy.msg'], 'msg_files')
        rc.add('pkg_two', 'pkg_two', {'msg/Copy.msg': '' + shared_big_msg}, 'msg_definitions')
        return rc

    src_repo = cache.distribution_file.repositories['my_repo'].source_repository
    cached_mp = CachedSourceManifestProvider(cache, [fake_source_provider])
    fetched = cached_mp(src_repo)
    assert fetched is not None
    one_str = fetched.msg_definitions('pkg_one')['msg/Big.msg']
    two_str = fetched.msg_definitions('pkg_two')['msg/Copy.msg']
    assert len(one_str.splitlines()) == 116
    assert 'Truncated content' not in one_str
    assert '\r' not in one_str
    assert not any(line.endswith(' ') for line in one_str.splitlines())
    assert one_str == two_str

    dumped_json = json.dumps(cache.get_data(version=3), separators=(',', ':'), sort_keys=True, ensure_ascii=False, allow_nan=False)
    reloaded = json.loads(dumped_json)
    assert reloaded['repositories']['my_repo']['packages']['pkg_one']['source']['msg_definitions']['msg/Big.msg'] == one_str
    assert reloaded['repositories']['my_repo']['packages']['pkg_two']['source']['msg_definitions']['msg/Copy.msg'] == one_str

    # Disabling msg_definitions strips it cleanly without dropping the repo cache
    cache.apply_config(CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'msg_files': True,
            'msg_definitions': False,
        },
    }))
    assert 'my_repo' in cache.source_repo_resources
    assert 'msg_definitions' not in cache.source_repo_resources['my_repo']['pkg_one']
    assert cache.source_repo_resources['my_repo'].msg_files('pkg_one') == ['msg/Big.msg']


def test_distribution_metadata_schema_draft202012_and_rejections():
    import copy

    from jsonschema import Draft202012Validator, ValidationError
    from rosdistro.distribution_cache import CacheConfig

    schema = _load_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    base = DistributionCache(
        'rolling', distribution_file_data=_sample_dist_file_data(), config=CacheConfig.extended()
    ).get_data(version=3)

    # 1. All three omitted (backward compatibility with older V3 caches)
    for key in ('distribution_type', 'distribution_status', 'python_version'):
        assert key not in base
    validator.validate(base)

    # 2. All valid combinations populated
    for dist_type in ('ros1', 'ros2'):
        for dist_status in ('active', 'end-of-life', 'prerelease', 'rolling'):
            for py_ver in (2, 3):
                populated = copy.deepcopy(base)
                populated['distribution_type'] = dist_type
                populated['distribution_status'] = dist_status
                populated['python_version'] = py_ver
                validator.validate(populated)

    # 3. Partially populated
    for partial_fields in (
        {'distribution_type': 'ros2'},
        {'distribution_status': 'active'},
        {'python_version': 3},
        {'distribution_type': 'ros2', 'python_version': 3},
    ):
        partial = copy.deepcopy(base)
        partial.update(partial_fields)
        validator.validate(partial)

    # 4. Explicit null values
    with_nulls = copy.deepcopy(base)
    with_nulls['distribution_type'] = None
    with_nulls['distribution_status'] = None
    with_nulls['python_version'] = None
    validator.validate(with_nulls)

    # 5. Invalid values rejected
    invalid_cases = [
        ('distribution_type', 'ros3'),
        ('distribution_type', ''),
        ('distribution_type', 2),
        ('distribution_type', True),
        ('distribution_status', 'unknown'),
        ('distribution_status', 'eol'),
        ('distribution_status', 1),
        ('python_version', '3'),
        ('python_version', 3.5),
        ('python_version', True),
        ('python_version', [3]),
        ('unexpected_top_level_key', 'nope'),
    ]
    for field, bad_value in invalid_cases:
        broken = copy.deepcopy(base)
        broken[field] = bad_value
        with pytest.raises(ValidationError):
            validator.validate(broken)


def test_generate_distribution_cache_populates_and_refreshes_metadata(tmp_path):
    from jsonschema import Draft202012Validator

    schema = _load_schema()
    validator = Draft202012Validator(schema)

    dist_dir = tmp_path / 'jazzy'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'pkg_a_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://github.com/org/pkg_a.git',
                    'version': 'main',
                },
                'release': {
                    'packages': ['pkg_a'],
                    'tags': {'release': 'release/jazzy/{package}/{version}'},
                    'url': 'https://github.com/org/pkg_a-release.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }))

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_src(repo, filepaths=None, metadata=None):
        return _make_source_cache_for_pkg('pkg_a', 'a' * 40)

    index_path = tmp_path / 'index-v4.yaml'
    out_dir = tmp_path / 'out'

    def _write_v4_index(dist_entry):
        index_path.write_text(yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {'jazzy': dist_entry},
        }))

    # 1. Cold build from v4 index with prerelease status
    _write_v4_index({
        'distribution': ['jazzy/distribution.yaml'],
        'distribution_type': 'ros2',
        'distribution_status': 'prerelease',
        'python_version': 3,
    })
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        caches = generate_distribution_caches(
            str(index_path), dist_names=['jazzy'], preclean=True,
            config='extended', output_dir=str(out_dir),
        )

    assert caches['jazzy'].distribution_type == 'ros2'
    assert caches['jazzy'].distribution_status == 'prerelease'
    assert caches['jazzy'].python_version == 3

    ext_data = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
    ext_gz_data = json.loads(
        decompress_gzip((out_dir / 'jazzy-extended-cache.json.gz').read_bytes()).decode('utf-8')
    )
    assert ext_data == ext_gz_data
    validator.validate(ext_data)
    assert ext_data['distribution_type'] == 'ros2'
    assert ext_data['distribution_status'] == 'prerelease'
    assert ext_data['python_version'] == 3

    legacy_data = yaml.safe_load((out_dir / 'jazzy-cache.yaml').read_text())
    with gzip.open(out_dir / 'jazzy-cache.yaml.gz', 'rb') as f:
        legacy_gz_data = yaml.safe_load(f.read())
    for v2 in (legacy_data, legacy_gz_data):
        for key in ('distribution_type', 'distribution_status', 'python_version'):
            assert key not in v2

    # 2. Warm-cache transitions: prerelease -> active -> end-of-life (with zero remote fetches)
    for next_status in ('active', 'end-of-life'):
        _write_v4_index({
            'distribution': ['jazzy/distribution.yaml'],
            'distribution_type': 'ros2',
            'distribution_status': next_status,
            'python_version': 3,
        })
        rel_calls = []
        src_calls = []
        with patch('rosdistro.Distribution.default_manifest_providers', [lambda *a, **kw: rel_calls.append(a)]), \
             patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: src_calls.append(a)]), \
             patch('rosdistro.distribution_cache.Git') as mock_git:
            warm_caches = generate_distribution_caches(
                str(index_path), dist_names=['jazzy'], preclean=False,
                config='extended', output_dir=str(out_dir),
            )
        assert rel_calls == []
        assert src_calls == []
        mock_git.return_value.command.assert_not_called()
        assert warm_caches['jazzy'].distribution_status == next_status
        refreshed = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
        refreshed_gz = json.loads(
            decompress_gzip((out_dir / 'jazzy-extended-cache.json.gz').read_bytes()).decode('utf-8')
        )
        assert refreshed == refreshed_gz
        validator.validate(refreshed)
        assert refreshed['distribution_status'] == next_status

    # 3. Older warm V3 cache lacking metadata gets populated from index-v4.yaml
    stripped = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
    for key in ('distribution_type', 'distribution_status', 'python_version'):
        stripped.pop(key, None)
    stripped_bytes = json.dumps(stripped).encode('utf-8')
    (out_dir / 'jazzy-extended-cache.json').write_bytes(stripped_bytes)
    (out_dir / 'jazzy-extended-cache.json.gz').write_bytes(compress_gzip(stripped_bytes))

    with patch('rosdistro.distribution_cache.Git'):
        repopulated = generate_distribution_caches(
            str(index_path), dist_names=['jazzy'], preclean=False,
            config='extended', output_dir=str(out_dir),
        )
    assert repopulated['jazzy'].distribution_type == 'ros2'
    assert repopulated['jazzy'].distribution_status == 'end-of-life'
    assert repopulated['jazzy'].python_version == 3

    # 4. Removing a metadata key from index-v4.yaml clears the stale field from the warm cache
    _write_v4_index({
        'distribution': ['jazzy/distribution.yaml'],
        'distribution_type': 'ros2',
    })
    with patch('rosdistro.distribution_cache.Git'):
        cleared = generate_distribution_caches(
            str(index_path), dist_names=['jazzy'], preclean=False,
            config='extended', output_dir=str(out_dir),
        )
    assert cleared['jazzy'].distribution_type == 'ros2'
    assert cleared['jazzy'].distribution_status is None
    assert cleared['jazzy'].python_version is None
    cleared_json = json.loads((out_dir / 'jazzy-extended-cache.json').read_text(encoding='utf-8'))
    validator.validate(cleared_json)
    assert cleared_json['distribution_type'] == 'ros2'
    assert 'distribution_status' not in cleared_json
    assert 'python_version' not in cleared_json


@pytest.mark.parametrize('index_version', [2, 3])
def test_generate_distribution_cache_from_legacy_index_versions(tmp_path, index_version):
    from jsonschema import Draft202012Validator

    schema = _load_schema()
    validator = Draft202012Validator(schema)

    dist_dir = tmp_path / 'indigo'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'pkg_a_repo': {
                'release': {
                    'packages': ['pkg_a'],
                    'tags': {'release': 'release/indigo/{package}/{version}'},
                    'url': 'https://github.com/org/pkg_a-release.git',
                    'version': '1.0.0-1',
                },
            },
        },
    }))

    dist_entry = (
        'indigo/distribution.yaml' if index_version == 2 else ['indigo/distribution.yaml']
    )
    index_path = tmp_path / f'index-v{index_version}.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': index_version,
        'distributions': {
            'indigo': {'distribution': dist_entry},
        },
    }))

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return None

    out_dir = tmp_path / f'out_v{index_version}'
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]):
        caches = generate_distribution_caches(
            str(index_path), dist_names=['indigo'], preclean=True,
            config='extended', output_dir=str(out_dir),
        )

    cache = caches['indigo']
    assert cache.distribution_type is None
    assert cache.distribution_status is None
    assert cache.python_version is None
    ext_data = json.loads((out_dir / 'indigo-extended-cache.json').read_text(encoding='utf-8'))
    validator.validate(ext_data)
    for key in ('distribution_type', 'distribution_status', 'python_version'):
        assert key not in ext_data


def test_neighbor_cache_pool_preserves_distinct_distribution_metadata(tmp_path):
    from jsonschema import Draft202012Validator

    schema = _load_schema()
    validator = Draft202012Validator(schema)

    distro_specs = {
        'humble': {'distribution_type': 'ros2', 'distribution_status': 'active', 'python_version': 3},
        'rolling': {'distribution_type': 'ros2', 'distribution_status': 'rolling', 'python_version': 3},
        'noetic': {'distribution_type': 'ros1', 'distribution_status': 'end-of-life', 'python_version': 3},
        'melodic': {'distribution_type': 'ros1', 'distribution_status': 'end-of-life', 'python_version': 2},
    }
    shared_repos = {
        'shared_repo': {
            'source': {
                'type': 'git',
                'url': 'https://github.com/org/shared_pkg.git',
                'version': 'main',
            },
            'release': {
                'packages': ['shared_pkg'],
                'tags': {'release': 'release/shared/{package}/{version}'},
                'url': 'https://github.com/org/shared_pkg-release.git',
                'version': '1.0.0-1',
            },
        },
    }

    index_data = {'type': 'index', 'version': 4, 'distributions': {}}
    for dist_name, meta in distro_specs.items():
        dist_dir = tmp_path / dist_name
        dist_dir.mkdir()
        (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
            'type': 'distribution',
            'version': 2,
            'repositories': shared_repos,
        }))
        index_data['distributions'][dist_name] = {
            'distribution': [f'{dist_name}/distribution.yaml'],
            **meta,
        }
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump(index_data))

    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    # Seed a stale local cache for melodic so _NeighborCachePool lazily preloads and hands it over
    stale_melodic = DistributionCache(
        'melodic',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': shared_repos},
        config='extended',
        distribution_type='ros1',
        distribution_status='active',
        python_version=2,
    )
    (out_dir / 'melodic-extended-cache.json').write_text(
        json.dumps(stale_melodic.get_data(version=3)), encoding='utf-8'
    )

    rel_calls = []
    src_calls = []

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        rel_calls.append((dist_name, pkg_name, filepath))
        if filepath == 'package.xml':
            return _make_pkg_xml(pkg_name)
        return f'# {pkg_name} {filepath}'

    def fake_src(repo, filepaths=None, metadata=None):
        src_calls.append(repo.name)
        return _make_source_cache_for_pkg('shared_pkg', 'c' * 40)

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        caches = generate_distribution_caches(
            str(index_path),
            dist_names=['humble', 'rolling', 'noetic', 'melodic'],
            preclean=False,
            config='extended',
            output_dir=str(out_dir),
        )

    # Neighbor pool actually reused humble's release and source entries for the other distros
    assert {c[0] for c in rel_calls} == {'humble'}
    assert src_calls == ['shared_repo']

    for dist_name, expected in distro_specs.items():
        cache = caches[dist_name]
        assert cache.distribution_type == expected['distribution_type']
        assert cache.distribution_status == expected['distribution_status']
        assert cache.python_version == expected['python_version']
        written = json.loads((out_dir / f'{dist_name}-extended-cache.json').read_text(encoding='utf-8'))
        validator.validate(written)
        assert written['distribution_type'] == expected['distribution_type']
        assert written['distribution_status'] == expected['distribution_status']
        assert written['python_version'] == expected['python_version']
        legacy = yaml.safe_load((out_dir / f'{dist_name}-cache.yaml').read_text())
        for key in ('distribution_type', 'distribution_status', 'python_version'):
            assert key not in legacy


def test_apply_config_truncation_downsize_upsize_provenance_and_pruning():
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.manifest_provider.sanitize import set_truncation_entry, truncate_doc_with_metadata

    dist_file_data = _sample_dist_file_data()
    doc_185 = '\n'.join(f'Line {i}' for i in range(1, 186))
    doc_40 = '\n'.join(f'Short {i}' for i in range(1, 41))
    pkg_xml = '<package format="2"><name>my_pkg</name><version>1.0.0</version><description>d</description><maintainer email="a@b.c">a</maintainer><license>BSD</license></package>'

    base_cfg = CacheConfig({
        'release_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 100},
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 100},
        },
        'source_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 100},
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 100},
        },
        'source_repo_metadata': {
            'readme': {'enabled': True, 'max_lines': 100},
            'contributing': {'enabled': True, 'max_lines': 100},
        },
    })
    cache = DistributionCache('rolling', distribution_file_data=dist_file_data, config=base_cfg)

    t_text, t_meta = truncate_doc_with_metadata(doc_185, 100)
    rel_entry = {
        'version': '1.0.0-1',
        'package.xml': pkg_xml,
        'README.md': t_text,
        'CHANGELOG.rst': doc_40,
    }
    set_truncation_entry(rel_entry, 'README.md', t_meta)
    cache.release_resources['my_pkg'] = rel_entry

    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.set_readme(t_text)
    rc.set_metadata_truncation('readme', t_meta)
    rc.set_contributing(doc_40)
    rc.add('my_pkg', 'src/my_pkg', pkg_xml, 'package.xml')
    rc.add('my_pkg', 'src/my_pkg', t_text, 'README.md')
    rc.set_resource_truncation('my_pkg', 'README.md', t_meta)
    rc.add('my_pkg', 'src/my_pkg', doc_40, 'CHANGELOG.rst')
    cache.source_repo_resources['my_repo'] = rc

    # 1. Downsizing max_lines (100 -> 50) re-truncates in place preserving total_lines=185 and keeps repo
    down_cfg = CacheConfig({
        'release_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 50},
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 50},
        },
        'source_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 50},
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 50},
        },
        'source_repo_metadata': {
            'readme': {'enabled': True, 'max_lines': 50},
            'contributing': {'enabled': True, 'max_lines': 50},
        },
    })
    cache.apply_config(down_cfg)
    assert cache.release_resources['my_pkg']['README.md'].splitlines() == [f'Line {i}' for i in range(1, 51)]
    assert cache.release_resources['my_pkg']['_truncation'] == {'README.md': {'kept_lines': 50, 'total_lines': 185}}
    assert cache.release_resources['my_pkg']['CHANGELOG.rst'] == doc_40
    assert 'my_repo' in cache.source_repo_resources
    kept_rc = cache.source_repo_resources['my_repo']
    assert kept_rc.readme().splitlines() == [f'Line {i}' for i in range(1, 51)]
    assert kept_rc.get_metadata_truncation('readme') == {'kept_lines': 50, 'total_lines': 185}
    assert kept_rc['my_pkg']['README.md'].splitlines() == [f'Line {i}' for i in range(1, 51)]
    assert kept_rc.get_resource_truncation('my_pkg', 'README.md') == {'kept_lines': 50, 'total_lines': 185}
    assert kept_rc['my_pkg']['CHANGELOG.rst'] == doc_40
    assert kept_rc.contributing() == doc_40

    # 2. Upsizing ONLY untruncated CHANGELOG.rst/contributing (50 -> 200) keeps everything without invalidation
    up_untrunc_cfg = CacheConfig({
        'release_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 50},
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 200},
        },
        'source_package_resources': {
            'package.xml': True,
            'README.md': {'enabled': True, 'max_lines': 50},
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 200},
        },
        'source_repo_metadata': {
            'readme': {'enabled': True, 'max_lines': 50},
            'contributing': {'enabled': True, 'max_lines': 200},
        },
    })
    cache.apply_config(up_untrunc_cfg)
    assert cache.release_resources['my_pkg']['CHANGELOG.rst'] == doc_40
    assert 'my_repo' in cache.source_repo_resources
    assert cache.source_repo_resources['my_repo'].contributing() == doc_40
    assert cache.source_repo_resources['my_repo']['my_pkg']['CHANGELOG.rst'] == doc_40

    # 3. Disabling a truncated resource/metadata prunes its key from _truncation and removes empty _truncation
    disable_cfg = CacheConfig({
        'release_package_resources': {
            'package.xml': True,
            'README.md': False,
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 200},
        },
        'source_package_resources': {
            'package.xml': True,
            'README.md': False,
            'CHANGELOG.rst': {'enabled': True, 'max_lines': 200},
        },
        'source_repo_metadata': {
            'readme': False,
            'contributing': {'enabled': True, 'max_lines': 200},
        },
    })
    cache.apply_config(disable_cfg)
    assert 'README.md' not in cache.release_resources['my_pkg']
    assert '_truncation' not in cache.release_resources['my_pkg']
    assert 'my_repo' in cache.source_repo_resources
    assert '_readme' not in cache.source_repo_resources['my_repo']._data
    assert '_truncation' not in cache.source_repo_resources['my_repo']._data
    assert 'README.md' not in cache.source_repo_resources['my_repo']['my_pkg']
    assert '_truncation' not in cache.source_repo_resources['my_repo']['my_pkg']

    # 4. Upsizing a truncated source doc (README.md or repo readme) to None invalidates source_repo_resources
    cache_up = DistributionCache('rolling', distribution_file_data=dist_file_data, config=base_cfg)
    rc_up = SourceRepositoryCache.from_ref('deadbeef')
    rc_up.set_readme(t_text)
    rc_up.set_metadata_truncation('readme', t_meta)
    rc_up.add('my_pkg', 'src/my_pkg', pkg_xml, 'package.xml')
    cache_up.source_repo_resources['my_repo'] = rc_up
    cache_up.apply_config(CacheConfig({
        'source_package_resources': {'package.xml': True},
        'source_repo_metadata': {'readme': {'enabled': True, 'max_lines': None}},
    }))
    assert cache_up.source_repo_resources == {}

    # 5. V3 cache without 'config' (inferred config, no provenance) invalidates string docs on upsize
    no_cfg_v3 = {
        'type': 'cache',
        'version': 3,
        'name': 'rolling',
        'generated_at': '2026-12-09T12:00:00Z',
        'repositories': {
            'my_repo': {
                'distribution': dist_file_data['repositories']['my_repo'],
                'metadata': {'ref': 'deadbeef'},
                'packages': {
                    'my_pkg': {
                        'release': {'version': '1.0.0-1', 'package.xml': pkg_xml, 'README.md': doc_40},
                        'source': {'package_path': 'src/my_pkg', 'package.xml': pkg_xml, 'README.md': doc_40},
                    },
                },
            },
        },
    }
    inferred_cache = DistributionCache('rolling', data=no_cfg_v3)
    inferred_cache.apply_config(CacheConfig({
        'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 200}},
        'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 200}},
    }))
    assert 'README.md' not in inferred_cache.release_resources['my_pkg']
    assert inferred_cache.source_repo_resources == {}


def test_yaml_aliasing_identical_truncated_docs_with_different_total_lines():
    from jsonschema import Draft202012Validator
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider
    from rosdistro.release_repository_specification import ReleaseRepositorySpecification
    from rosdistro.source_repository_specification import SourceRepositorySpecification

    shared_prefix = [f'Shared documentation line {i:03d} with enough text for alias threshold' for i in range(1, 101)]
    rel_doc = '\n'.join(shared_prefix + [f'Release extra {i}' for i in range(101, 151)])  # 150 lines
    src_doc = '\n'.join(shared_prefix + [f'Source extra {i}' for i in range(101, 201)])   # 200 lines

    pkg_xml = '<package format="2"><name>my_pkg</name><version>1.0.0</version><description>d</description><maintainer email="a@b.c">a</maintainer><license>BSD</license></package>'
    dist_file_data = _sample_dist_file_data()
    cache = DistributionCache(
        'rolling',
        distribution_file_data=dist_file_data,
        config=CacheConfig({
            'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 100}},
            'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 100}},
        }),
    )

    rel_repo = ReleaseRepositorySpecification('my_repo', dist_file_data['repositories']['my_repo']['release'])
    src_repo = SourceRepositorySpecification('my_repo', dist_file_data['repositories']['my_repo']['source'])

    rel_mp = CachedManifestProvider(
        cache,
        [lambda d, r, p, fp='package.xml': {'package.xml': pkg_xml, 'README.md': rel_doc}.get(fp)],
    )
    rel_mp.fetch_many('rolling', rel_repo, 'my_pkg', ('package.xml', 'README.md'))

    def raw_src_mp(repo, filepaths=None, metadata=None):
        rc = SourceRepositoryCache.from_ref('deadbeef')
        rc.add('my_pkg', 'src/my_pkg', pkg_xml, 'package.xml')
        rc.add('my_pkg', 'src/my_pkg', src_doc, 'README.md')
        return rc

    CachedSourceManifestProvider(cache, [raw_src_mp])(src_repo)

    rel_str = cache.release_resources['my_pkg']['README.md']
    src_str = cache.source_repo_resources['my_repo']['my_pkg']['README.md']
    assert rel_str is src_str
    assert cache.release_resources['my_pkg']['_truncation'] == {
        'README.md': {'kept_lines': 100, 'total_lines': 150},
    }
    assert cache.source_repo_resources['my_repo'].get_resource_truncation('my_pkg', 'README.md') == {
        'kept_lines': 100, 'total_lines': 200,
    }

    dumped = json.dumps(cache.get_data(version=3), separators=(',', ':'), sort_keys=True, ensure_ascii=False, allow_nan=False)
    reloaded = json.loads(dumped)
    Draft202012Validator(_load_schema()).validate(reloaded)
    assert reloaded['repositories']['my_repo']['packages']['my_pkg']['release']['truncation']['README.md'] == {'kept_lines': 100, 'total_lines': 150}
    assert reloaded['repositories']['my_repo']['packages']['my_pkg']['source']['truncation']['README.md'] == {'kept_lines': 100, 'total_lines': 200}


def test_format3_schema_package_keys_package_path_and_distribution_file():
    import copy
    from jsonschema import Draft202012Validator, ValidationError

    schema = _load_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    def _base_doc():
        return {
            'type': 'cache',
            'version': 3,
            'name': 'rolling',
            'generated_at': '2026-12-09T12:00:00Z',
            'config': {},
            'repositories': {
                'my_repo': {
                    'distribution': {
                        'release': {'url': 'https://example.org/rel.git'},
                    },
                    'packages': {},
                },
            },
        }

    # Canonical package keys & required package_path split between release & source
    valid = _base_doc()
    valid['repositories']['my_repo']['metadata'] = {
        'ref': 'deadbeef',
        'custom_meta': {'extra': 1},
    }
    valid['repositories']['my_repo']['packages'] = {
        'depthai-ros': {
            'release': {'version': '1.0.0-1', 'package.xml': '<package/>'},
            'source': {'package_path': '', 'package.xml': '<package/>'},
        },
        'pkg.v2': {
            'release': {'package.xml': '<package/>'},
            'source': {'package_path': 'pkgs/pkg.v2', 'package.xml': '<package/>'},
        },
    }
    validator.validate(valid)

    for bad_src_pkg in (
        {'package.xml': '<package/>'},
        {'package_path': None, 'package.xml': '<package/>'},
        {'package_path': 123, 'package.xml': '<package/>'},
    ):
        broken = copy.deepcopy(valid)
        broken['repositories']['my_repo']['packages']['depthai-ros']['source'] = bad_src_pkg
        with pytest.raises(ValidationError):
            validator.validate(broken)

    for bad_key in ('', 'a/b', '-bad', '.bad', '_bad'):
        broken_pkg = copy.deepcopy(valid)
        broken_pkg['repositories']['my_repo']['packages'] = {
            bad_key: {'release': {'package.xml': '<package/>'}},
        }
        with pytest.raises(ValidationError):
            validator.validate(broken_pkg)

    # metadata.ref is required when metadata is present
    missing_ref = copy.deepcopy(valid)
    del missing_ref['repositories']['my_repo']['metadata']['ref']
    with pytest.raises(ValidationError):
        validator.validate(missing_ref)

    # Old non-colocated top-level keys are rejected by additionalProperties: false
    for legacy_key in ('distribution_file', 'release_resources', 'source_repo_resources', 'failed_source_repos'):
        broken_top = _base_doc()
        broken_top[legacy_key] = {}
        with pytest.raises(ValidationError):
            validator.validate(broken_top)

    # Per-repo distribution specs + top-level release_platforms & tags
    doc = _base_doc()
    doc['release_platforms'] = {'ubuntu': ['noble']}
    doc['tags'] = ['core']
    doc['repositories'] = {
        'full_repo': {
            'distribution': {
                'release': {
                    'type': 'git',
                    'url': 'https://example.org/rel.git',
                    'version': '1.0.0-1',
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'packages': ['a', 'b'],
                    'x_spec_ext': True,
                },
                'source': {
                    'type': 'git',
                    'url': 'https://example.org/src.git',
                    'version': 'main',
                    'test_commits': True,
                    'test_pull_requests': False,
                    'test_abi': None,
                    'x_spec_ext': True,
                },
                'doc': {
                    'type': 'git',
                    'url': 'https://example.org/doc.git',
                    'version': None,
                    'blacklist_packages': ['ignored'],
                    'depends': ['other'],
                    'x_spec_ext': True,
                },
                'status': 'maintained',
                'status_description': 'ok',
                'status_per_package': {
                    'a': {'status': 'developed', 'status_description': None},
                },
                'x_repo_ext': 'yes',
            },
            'packages': {},
        },
        'null_sections': {
            'distribution': {'doc': None, 'release': None, 'source': None},
        },
    }
    validator.validate(doc)

    invalid_repo_dists = [
        {'release': {}},
        {'release': {'url': ''}},
        {'source': {'url': 'https://example.org/s.git'}},
        {'doc': {'url': 'https://example.org/d.git'}},
        {'release': {'type': 'hg', 'url': 'https://example.org/r.git'}},
        {'status': 'unknown'},
        {'status_per_package': {'p': {'status': 'bogus'}}},
    ]
    for bad_repo_dist in invalid_repo_dists:
        broken = _base_doc()
        broken['repositories']['my_repo']['distribution'] = bad_repo_dist
        with pytest.raises(ValidationError):
            validator.validate(broken)


def test_format3_flat_json_and_gzip_roundtrip_and_local_discovery(tmp_path):
    import shutil
    import subprocess
    from jsonschema import Draft202012Validator
    from rosdistro import load_cache_yaml
    from rosdistro.distribution_cache import PIGZ_COMPRESSION_LEVEL
    from rosdistro.distribution_cache_generator import _find_local_cache_file, write_distribution_cache

    dist_data = _sample_dist_file_data()
    dist_data['repositories']['depthai_repo'] = {
        'source': {'type': 'git', 'url': 'https://example.com/depthai.git', 'version': 'main'},
    }
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config='extended')
    unicode_note = 'Résumé — robotique 🤖 Café'
    repeated_doc = 'Shared reference block ' + ('x' * 400) + '\n' + unicode_note
    cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': '<package><name>my_pkg</name></package>',
        'README.md': repeated_doc,
    }
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('depthai-ros', '', '<package><name>depthai-ros</name></package>', 'package.xml')
    rc.add('depthai-ros', '', repeated_doc, 'README.md')
    cache.source_repo_resources['depthai_repo'] = rc
    cache.rosdep_resources = {
        'last_update_time': '2026-12-01T00:00:00+00:00',
        'sources': ['https://example.org/rosdep/base.yaml'],
        'keys': {
            'my-dep': {
                'raw': {8: ['pkg-a'], True: ['pkg-b']},
                'resolved': {'rhel': {'8': {'dnf': {'packages': {'pkg-a': {}}}}}},
            },
        },
    }

    write_distribution_cache('rolling', cache, include_source=True, write_extended=True, output_dir=str(tmp_path))

    json_path = tmp_path / 'rolling-extended-cache.json'
    gz_path = tmp_path / 'rolling-extended-cache.json.gz'
    assert json_path.exists()
    assert gz_path.exists()
    assert not (tmp_path / 'rolling-extended-cache.json.zst').exists()
    assert not (tmp_path / 'rolling-extended-cache.yaml').exists()
    assert not (tmp_path / 'rolling-extended-cache.yaml.gz').exists()
    assert (tmp_path / 'rolling-cache.yaml').exists()
    assert (tmp_path / 'rolling-cache.yaml.gz').exists()

    legacy = load_cache_yaml((tmp_path / 'rolling-cache.yaml').read_text(encoding='utf-8'))
    assert legacy['version'] == 2
    assert 'depthai_repo' in legacy['source_repo_package_xmls']

    ext_json_bytes = json_path.read_bytes()
    ext_text = ext_json_bytes.decode('utf-8')
    parsed = json.loads(ext_text)
    assert '\n' not in ext_text
    assert ext_text == json.dumps(parsed, separators=(',', ':'), sort_keys=True, ensure_ascii=False, allow_nan=False)
    assert unicode_note in ext_text
    assert 'repositories' in parsed
    for old_key in ('distribution_file', 'release_resources', 'source_repo_resources', 'failed_source_repos'):
        assert old_key not in parsed
    assert parsed['rosdep_resources']['last_update_time'] == '2026-12-01T00:00:00Z'
    assert '_last_update_time' not in parsed['rosdep_resources']
    assert parsed['rosdep_resources']['keys']['my-dep']['raw'] == {'8': ['pkg-a'], 'true': ['pkg-b']}
    assert 8 in cache.rosdep_resources['keys']['my-dep']['raw']

    def _assert_clean_str_keys(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert isinstance(k, str)
                assert not k.startswith('_'), f'Unexpected underscore-prefixed Format 3 key: {k!r}'
                _assert_clean_str_keys(v)
        elif isinstance(obj, list):
            for item in obj:
                _assert_clean_str_keys(item)

    _assert_clean_str_keys(parsed)

    assert PIGZ_COMPRESSION_LEVEL == 11
    gz_bytes = gz_path.read_bytes()
    assert gz_bytes[:2] == b'\x1f\x8b'
    assert decompress_gzip(gz_bytes) == ext_json_bytes
    assert gzip.decompress(gz_bytes) == ext_json_bytes
    gzip_cli = shutil.which('gzip')
    if gzip_cli:
        cli_out = subprocess.run([gzip_cli, '-d', '-c'], input=gz_bytes, check=True, capture_output=True).stdout
        assert cli_out == ext_json_bytes

    Draft202012Validator(_load_schema()).validate(parsed)

    disc_dir = tmp_path / 'discovery'
    disc_dir.mkdir()
    (disc_dir / 'demo-extended-cache.yaml').write_text('ignored', encoding='utf-8')
    (disc_dir / 'demo-extended-cache.yaml.gz').write_bytes(b'ignored')
    (disc_dir / 'demo-extended-cache.json.zst').write_bytes(b'ignored')
    assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) is None

    (disc_dir / 'demo-cache.yaml.gz').write_bytes(b'legacy_gz')
    assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) == str(disc_dir / 'demo-cache.yaml.gz')
    (disc_dir / 'demo-cache.yaml').write_text('legacy_yaml', encoding='utf-8')
    assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) == str(disc_dir / 'demo-cache.yaml')
    (disc_dir / 'demo-extended-cache.json.gz').write_bytes(b'ext_gz')
    assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) == str(disc_dir / 'demo-extended-cache.json.gz')
    (disc_dir / 'demo-extended-cache.json').write_text('{}', encoding='utf-8')
    assert _find_local_cache_file('demo', cache_dir=str(disc_dir)) == str(disc_dir / 'demo-extended-cache.json')


def test_compress_gzip_pigz_and_stdlib_fallback(monkeypatch):
    import subprocess
    from unittest.mock import Mock

    payload = (b'{"package":"demo","description":"rosdistro gzip compression test"}\n') * 20

    # 1. Explicit stdlib fallback (use_pigz=False) never invokes pigz
    with patch('rosdistro.distribution_cache.subprocess.run') as mock_run:
        out = compress_gzip(payload, use_pigz=False)
        mock_run.assert_not_called()
        assert decompress_gzip(out) == payload

    # 2. ROSDISTRO_USE_PIGZ=0 disables pigz by default
    monkeypatch.setenv('ROSDISTRO_USE_PIGZ', '0')
    with patch('rosdistro.distribution_cache.subprocess.run') as mock_run:
        out = compress_gzip(payload)
        mock_run.assert_not_called()
        assert decompress_gzip(out) == payload
    monkeypatch.delenv('ROSDISTRO_USE_PIGZ', raising=False)

    # 3. Missing pigz binary falls back cleanly to stdlib gzip
    with patch('rosdistro.distribution_cache.shutil.which', return_value=None), \
            patch('rosdistro.distribution_cache.subprocess.run') as mock_run:
        out = compress_gzip(payload)
        mock_run.assert_not_called()
        assert decompress_gzip(out) == payload

    # 4. Failing pigz invocation (non-zero exit or OSError) falls back cleanly to stdlib gzip
    with patch('rosdistro.distribution_cache.shutil.which', return_value='/usr/bin/pigz'), \
            patch('rosdistro.distribution_cache.subprocess.run', return_value=Mock(returncode=1, stdout=b'', stderr=b'bad flag')):
        out = compress_gzip(payload)
        assert decompress_gzip(out) == payload

    with patch('rosdistro.distribution_cache.shutil.which', return_value='/usr/bin/pigz'), \
            patch('rosdistro.distribution_cache.subprocess.run', side_effect=OSError('boom')):
        out = compress_gzip(payload)
        assert decompress_gzip(out) == payload

    # 5. When pigz is present, invokes pigz -11 -n -c and produces valid gzip output
    expected_gz = gzip.compress(payload, compresslevel=9)
    with patch('rosdistro.distribution_cache.shutil.which', return_value='/usr/bin/pigz'), \
            patch('rosdistro.distribution_cache.subprocess.run', return_value=Mock(returncode=0, stdout=expected_gz, stderr=b'')) as mock_run:
        out = compress_gzip(payload)
        assert out == expected_gz
        mock_run.assert_called_once_with(
            ['/usr/bin/pigz', '-11', '-n', '-c'],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    # 6. If real pigz is installed on this host, verify live pigz -11 round-trip
    import shutil
    if shutil.which('pigz'):
        live_out = compress_gzip(payload, use_pigz=True)
        assert live_out[:2] == b'\x1f\x8b'
        assert gzip.decompress(live_out) == payload


def test_root_doc_filenames_captured_projected_and_pruned(tmp_path):
    import subprocess
    from jsonschema import Draft202012Validator
    from rosdistro import (
        CacheConfig,
        Distribution,
        DistributionCache,
        get_cached_distribution,
        get_index,
        load_cache_data,
    )
    from rosdistro.common import path_to_url
    from rosdistro.distribution_cache_generator import (
        _project_source_repo_cache,
        generate_distribution_caches,
    )
    from rosdistro.manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider

    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )

    def _make_git_repo(repo_dir, pkg_name, readme_name, readme_body, contrib_name=None, contrib_body=None):
        repo_dir.mkdir(parents=True)
        (repo_dir / 'package.xml').write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3">\n'
            f'  <name>{pkg_name}</name>\n'
            '  <version>1.0.0</version>\n'
            '  <description>desc</description>\n'
            '  <maintainer email="dev@example.com">Dev</maintainer>\n'
            '  <license>BSD</license>\n'
            '</package>\n',
            encoding='utf-8',
        )
        if readme_name:
            (repo_dir / readme_name).write_text(readme_body, encoding='utf-8')
        if contrib_name:
            (repo_dir / contrib_name).write_text(contrib_body, encoding='utf-8')
        subprocess.run(['git', 'init', '-b', 'main'], cwd=repo_dir, check=True, env=git_env)
        subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)

    rst_repo = tmp_path / 'rst_repo'
    _make_git_repo(rst_repo, 'rst_pkg', 'README.rst', 'Title\n=====\n\nRST body\n', 'CONTRIBUTING.rst', 'Contrib RST\n')
    md_repo = tmp_path / 'md_repo'
    _make_git_repo(md_repo, 'md_pkg', 'README.md', '# MD title\n')

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'rst_repo': {'source': {'type': 'git', 'url': path_to_url(str(rst_repo)), 'version': 'main'}},
            'md_repo': {'source': {'type': 'git', 'url': path_to_url(str(md_repo)), 'version': 'main'}},
        },
    }), encoding='utf-8')
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {'rolling': {'distribution': ['rolling/distribution.yaml']}},
    }), encoding='utf-8')

    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    caches = generate_distribution_caches(
        str(index_path), dist_names=['rolling'], preclean=True, config='extended', output_dir=str(out_dir),
    )
    cache = caches['rolling']
    rst_rc = cache.source_repo_resources['rst_repo']
    md_rc = cache.source_repo_resources['md_repo']

    assert rst_rc.readme_filename() == 'README.rst'
    assert rst_rc.contributing_filename() == 'CONTRIBUTING.rst'
    assert rst_rc.get_metadata('readme_filename') == 'README.rst'
    assert rst_rc.get_metadata('contributing_filename') == 'CONTRIBUTING.rst'
    assert md_rc.readme_filename() == 'README.md'
    assert md_rc.contributing_filename() is None

    # Distribution API + require_crawled=True works for *_filename companion keys
    dist = get_cached_distribution(
        get_index(path_to_url(str(index_path))), 'rolling', cache=cache, allow_lazy_load=False
    )
    assert dist.get_source_repo_metadata('rst_repo', 'readme_filename', require_crawled=True) == 'README.rst'
    assert dist.get_source_repo_metadata('rst_repo', 'contributing_filename', require_crawled=True) == 'CONTRIBUTING.rst'
    assert dist.get_source_repo_metadata('md_repo', 'readme_filename', require_crawled=True) == 'README.md'
    assert dist.get_source_repo_metadata('md_repo', 'contributing_filename', require_crawled=True) is None

    # Validate serialized Format 3 JSON + Format 2 isolation
    raw_v3 = load_cache_data(
        (out_dir / 'rolling-extended-cache.json.gz').read_bytes(),
        filename='rolling-extended-cache.json.gz',
    )
    Draft202012Validator(_load_schema()).validate(raw_v3)
    inferred_cfg = CacheConfig.from_cache_data({k: v for k, v in raw_v3.items() if k != 'config'})
    assert 'readme_filename' not in inferred_cfg['source_repo_metadata']
    assert 'contributing_filename' not in inferred_cfg['source_repo_metadata']

    # Projection preserves *_filename when parent doc metadata is enabled, omits when disabled
    readme_only_cfg = CacheConfig({
        'source_package_resources': {'package.xml': True},
        'source_repo_metadata': {'readme': True, 'contributing': False},
    })
    projected = _project_source_repo_cache(rst_rc, cache.config, readme_only_cfg)
    assert projected.readme_filename() == 'README.rst'
    assert projected.contributing_filename() is None

    # apply_config prunes *_filename when parent doc metadata is disabled
    cache_copy = DistributionCache('rolling', data=raw_v3)
    cache_copy.apply_config(readme_only_cfg)
    assert cache_copy.source_repo_resources['rst_repo'].readme_filename() == 'README.rst'
    assert cache_copy.source_repo_resources['rst_repo'].contributing_filename() is None
    offline_dist = Distribution(
        cache_copy.distribution_file,
        [CachedManifestProvider(cache_copy, None)],
        [CachedSourceManifestProvider(cache_copy, None)],
    )
    assert offline_dist.get_source_repo_metadata('rst_repo', 'readme_filename', require_crawled=True) == 'README.rst'


def test_generated_at_and_rfc3339_utc_timestamp_normalization(tmp_path):
    from rosdistro.common import format_utc_timestamp, parse_iso_timestamp
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.distribution_cache_generator import write_distribution_cache

    dist_data = _sample_dist_file_data()
    cache = DistributionCache(
        'rolling',
        distribution_file_data=dist_data,
        config=CacheConfig.extended(),
        generated_at='2026-12-01T10:00:00+00:00',
    )
    assert cache.generated_at == '2026-12-01T10:00:00Z'

    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', '', '<package><name>my_pkg</name></package>', 'package.xml')
    assert rc.get_data(version=3)['_last_update_time'].endswith('Z')
    assert rc.last_update_time().tzinfo == datetime.timezone.utc

    # Naive timestamp inputs normalize to RFC-3339 UTC Z
    rc.set_last_update_time('2026-12-09T12:00:00')
    assert rc.get_data(version=3)['_last_update_time'].endswith('Z')
    assert rc.last_update_time().tzinfo == datetime.timezone.utc
    cache.source_repo_resources['my_repo'] = rc

    cache.record_source_repo_failure('broken_repo', 'https://example.com/broken.git', 'main', error='404')
    assert cache.failed_source_repos['broken_repo']['failed_at'].endswith('Z')

    # Writing Format 3 refreshes generated_at; legacy Format 2 omits it
    write_distribution_cache('rolling', cache, write_extended=True, output_dir=str(tmp_path))
    assert cache.generated_at != '2026-12-01T10:00:00Z'
    assert cache.generated_at.endswith('Z')
    assert parse_iso_timestamp(cache.generated_at).tzinfo == datetime.timezone.utc

    ext = json.loads((tmp_path / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert ext['generated_at'] == cache.generated_at
    assert ext['repositories']['my_repo']['metadata']['last_update_time'].endswith('Z')
    assert ext['repositories']['broken_repo']['source_failure']['failed_at'].endswith('Z')

    reloaded = DistributionCache('rolling', data=ext)
    assert reloaded.generated_at == cache.generated_at

    legacy = yaml.safe_load((tmp_path / 'rolling-cache.yaml').read_text(encoding='utf-8'))
    assert 'generated_at' not in legacy
    assert format_utc_timestamp('2026-12-09T14:00:00+02:00', strip_microseconds=True) == '2026-12-09T12:00:00Z'


def test_format3_shape_a_colocated_roundtrip_and_edge_cases():
    from jsonschema import Draft202012Validator
    from rosdistro import Distribution
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider

    dist_data = {
        'type': 'distribution',
        'version': 2,
        'release_platforms': {'ubuntu': ['noble']},
        'tags': ['tier-1'],
        'repositories': {
            'dual_repo': {
                'release': {
                    'packages': ['dual_pkg'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://example.org/dual-release.git',
                    'version': '2.1.0-1',
                },
                'source': {
                    'type': 'git',
                    'url': 'https://example.org/dual.git',
                    'version': 'main',
                },
            },
            'release_only_repo': {
                'release': {
                    'packages': ['rel_only_pkg', 'split_pkg'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://example.org/rel-only.git',
                    'version': '1.0.0-1',
                },
            },
            'source_only_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://example.org/src-only.git',
                    'version': 'main',
                },
            },
            'failed_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://example.org/failed.git',
                    'version': 'main',
                },
            },
        },
    }

    cache = DistributionCache(
        'rolling',
        distribution_file_data=dist_data,
        config=CacheConfig.extended(),
        distribution_type='ros2',
        distribution_status='rolling',
        python_version=3,
        generated_at='2026-12-10T18:00:00Z',
    )
    cache.release_resources['dual_pkg'] = {
        'version': '2.1.0-1',
        'package.xml': _make_pkg_xml('dual_pkg', '2.1.0'),
        'README.md': '# Dual release README',
        '_truncation': {'README.md': {'kept_lines': 1, 'total_lines': 50}},
    }
    cache.release_resources['rel_only_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': _make_pkg_xml('rel_only_pkg', '1.0.0'),
    }
    cache.release_resources['split_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': _make_pkg_xml('split_pkg', '1.0.0'),
    }

    dual_rc = SourceRepositoryCache.from_ref('1' * 40)
    dual_rc.set_stars(123)
    dual_rc.set_readme('Dual root RST')
    dual_rc.set_readme_filename('README.rst')
    dual_rc.set_contributing('Contrib RST')
    dual_rc.set_contributing_filename('CONTRIBUTING.rst')
    dual_rc.set_metadata_truncation('readme', {'kept_lines': 1, 'total_lines': 80})
    dual_rc.add('dual_pkg', 'dual_pkg', _make_pkg_xml('dual_pkg', '2.1.0'), 'package.xml')
    dual_rc.add('dual_pkg', 'dual_pkg', '# Dual source README', 'README.md')
    dual_rc.set_resource_truncation('dual_pkg', 'README.md', {'kept_lines': 1, 'total_lines': 60})
    cache.source_repo_resources['dual_repo'] = dual_rc

    # Cross-repo split: split_pkg is released by release_only_repo, source crawled in source_only_repo
    src_only_rc = SourceRepositoryCache.from_ref('2' * 40)
    src_only_rc.add('src_only_pkg', 'src_only_pkg', _make_pkg_xml('src_only_pkg'), 'package.xml')
    src_only_rc.add('split_pkg', 'split_pkg', _make_pkg_xml('split_pkg'), 'package.xml')
    cache.source_repo_resources['source_only_repo'] = src_only_rc

    cache.record_source_repo_failure(
        'failed_repo',
        'https://example.org/failed.git',
        'main',
        error='HTTP 404',
        permanent=True,
    )

    exported = cache.get_data(version=3)
    Draft202012Validator(_load_schema()).validate(exported)

    # Top-level Shape A fields and clean structure
    assert exported['release_platforms'] == {'ubuntu': ['noble']}
    assert exported['tags'] == ['tier-1']
    assert set(exported['repositories'].keys()) == {
        'dual_repo', 'release_only_repo', 'source_only_repo', 'failed_repo',
    }

    dual_entry = exported['repositories']['dual_repo']
    assert dual_entry['metadata']['ref'] == '1' * 40
    assert dual_entry['metadata']['readme_filename'] == 'README.rst'
    assert dual_entry['metadata']['contributing_filename'] == 'CONTRIBUTING.rst'
    assert dual_entry['metadata']['truncation'] == {'readme': {'kept_lines': 1, 'total_lines': 80}}
    assert dual_entry['packages']['dual_pkg']['release']['truncation'] == {
        'README.md': {'kept_lines': 1, 'total_lines': 50},
    }
    assert dual_entry['packages']['dual_pkg']['source']['truncation'] == {
        'README.md': {'kept_lines': 1, 'total_lines': 60},
    }

    # Release-only repo has no metadata, has release packages
    rel_only_entry = exported['repositories']['release_only_repo']
    assert 'metadata' not in rel_only_entry
    assert set(rel_only_entry['packages'].keys()) == {'rel_only_pkg', 'split_pkg'}
    assert 'source' not in rel_only_entry['packages']['split_pkg']

    # Source-only repo has source packages including split_pkg
    src_only_entry = exported['repositories']['source_only_repo']
    assert 'release' not in src_only_entry['packages']['split_pkg']
    assert 'source' in src_only_entry['packages']['split_pkg']
    assert 'source' in src_only_entry['packages']['src_only_pkg']

    # Failed repo colocates source_failure under repositories[repo]
    failed_entry = exported['repositories']['failed_repo']
    assert failed_entry['source_failure']['permanent'] is True
    assert failed_entry['source_failure']['failed_at'].endswith('Z')

    # Full JSON round-trip preserves DistributionCache and Distribution APIs
    reloaded = DistributionCache('rolling', data=json.loads(json.dumps(exported)))
    # Re-exporting after reload produces an identical Shape A payload
    assert reloaded.get_data(version=3) == exported
    assert reloaded.distribution_file.release_platforms == {'ubuntu': ['noble']}
    assert reloaded.distribution_file.tags == ['tier-1']
    assert reloaded.source_repo_resources['dual_repo'].get_metadata_truncation('readme') == {
        'kept_lines': 1, 'total_lines': 80,
    }
    assert reloaded.source_repo_resources['dual_repo'].get_resource_truncation('dual_pkg', 'README.md') == {
        'kept_lines': 1, 'total_lines': 60,
    }
    assert reloaded.release_resources['dual_pkg']['_truncation'] == {
        'README.md': {'kept_lines': 1, 'total_lines': 50},
    }
    assert reloaded.failed_source_repos['failed_repo']['error'] == 'HTTP 404'
    assert 'split_pkg' in reloaded.release_resources
    assert 'split_pkg' in reloaded.source_repo_resources['source_only_repo']

    dist = Distribution(
        reloaded.distribution_file,
        [CachedManifestProvider(reloaded, None)],
        [CachedSourceManifestProvider(reloaded, None)],
    )
    assert dist.get_source_repo_metadata('dual_repo', 'readme_filename', require_crawled=True) == 'README.rst'
    assert dist.get_source_repo_metadata('dual_repo', 'contributing_filename', require_crawled=True) == 'CONTRIBUTING.rst'
    assert dist.get_release_package_xml('split_pkg') is not None
    assert dist.get_source_package_xml('split_pkg') is not None


def test_pigz_level_config_and_cli_flags(monkeypatch, tmp_path):
    import subprocess
    from unittest.mock import Mock
    from rosdistro.cli.rosdistro_build_cache import main as build_cache_main
    from rosdistro.cli.rosdistro_build_cache import parse_args as build_cache_parse_args
    from rosdistro.distribution_cache import _resolve_pigz_level

    payload = b'{"package":"demo"}\n' * 10
    expected_gz = gzip.compress(payload, compresslevel=6)

    # _resolve_pigz_level defaults to 11, validates explicit args, and falls back on invalid env vars.
    monkeypatch.delenv('ROSDISTRO_PIGZ_LEVEL', raising=False)
    assert _resolve_pigz_level() == 11
    assert _resolve_pigz_level(6) == 6
    with pytest.raises(ValueError):
        _resolve_pigz_level(0)
    with pytest.raises(ValueError):
        _resolve_pigz_level(99)
    monkeypatch.setenv('ROSDISTRO_PIGZ_LEVEL', '9')
    assert _resolve_pigz_level() == 9
    assert _resolve_pigz_level(5) == 5
    monkeypatch.setenv('ROSDISTRO_PIGZ_LEVEL', 'not-an-int')
    assert _resolve_pigz_level() == 11
    monkeypatch.setenv('ROSDISTRO_PIGZ_LEVEL', '12')
    assert _resolve_pigz_level() == 11
    monkeypatch.delenv('ROSDISTRO_PIGZ_LEVEL', raising=False)

    # compress_gzip passes custom pigz_level to pigz CLI.
    with patch('rosdistro.distribution_cache.shutil.which', return_value='/usr/bin/pigz'), \
            patch('rosdistro.distribution_cache.subprocess.run', return_value=Mock(returncode=0, stdout=expected_gz, stderr=b'')) as mock_run:
        out = compress_gzip(payload, pigz_level=6)
        assert out == expected_gz
        mock_run.assert_called_once_with(
            ['/usr/bin/pigz', '-6', '-n', '-c'],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    # CLI flags default to use_pigz=None (enabled by default unless env overrides) and pigz_level=None.
    args_default = build_cache_parse_args(['index.yaml', 'rolling'])
    assert args_default.use_pigz is None
    assert args_default.pigz_level is None

    assert build_cache_parse_args(['index.yaml', 'rolling', '--no-pigz']).use_pigz is False
    assert build_cache_parse_args(['index.yaml', 'rolling', '--pigz']).use_pigz is True
    assert build_cache_parse_args(['index.yaml', 'rolling', '--pigz-level', '9']).pigz_level == 9

    with pytest.raises(SystemExit):
        build_cache_parse_args(['index.yaml', 'rolling', '--pigz', '--no-pigz'])
    with pytest.raises(SystemExit):
        build_cache_parse_args(['index.yaml', 'rolling', '--pigz-level', '0'])
    with pytest.raises(SystemExit):
        build_cache_parse_args(['index.yaml', 'rolling', '--pigz-level', '12'])

    index_path = str(tmp_path / 'index.yaml')
    with patch('rosdistro.cli.rosdistro_build_cache.generate_distribution_caches') as mock_gen:
        rc = build_cache_main([index_path, 'rolling', '--no-pigz', '--pigz-level', '7'])
    assert not rc
    assert mock_gen.call_args.kwargs['use_pigz'] is False
    assert mock_gen.call_args.kwargs['pigz_level'] == 7


def test_write_distribution_cache_generated_at_and_skip_unchanged(tmp_path):
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.distribution_cache import compress_gzip as real_compress_gzip
    from rosdistro.distribution_cache_generator import write_distribution_cache

    dist_data = _sample_dist_file_data()
    cache = DistributionCache(
        'rolling',
        distribution_file_data=[dist_data],
        config=CacheConfig.extended(),
    )
    cache.release_resources['my_pkg'] = {
        'version': '1.0.0-1',
        'package.xml': _make_pkg_xml('my_pkg', '1.0.0'),
    }

    # 1. Initial write creates all 4 files (json, json.gz, yaml, yaml.gz).
    write_distribution_cache('rolling', cache, write_extended=True, output_dir=str(tmp_path))
    ext_json = tmp_path / 'rolling-extended-cache.json'
    ext_gz = tmp_path / 'rolling-extended-cache.json.gz'
    leg_yaml = tmp_path / 'rolling-cache.yaml'
    leg_gz = tmp_path / 'rolling-cache.yaml.gz'
    assert ext_json.exists() and ext_gz.exists() and leg_yaml.exists() and leg_gz.exists()

    # Pin an older generated_at on disk so any refresh is guaranteed to differ.
    pinned_ts = '2026-01-01T00:00:00Z'
    on_disk = json.loads(ext_json.read_text(encoding='utf-8'))
    on_disk['generated_at'] = pinned_ts
    pinned_bytes = json.dumps(on_disk, separators=(',', ':'), sort_keys=True, ensure_ascii=False).encode('utf-8')
    ext_json.write_bytes(pinned_bytes)
    ext_gz.write_bytes(real_compress_gzip(pinned_bytes, use_pigz=False))

    ext_gz_mtime = ext_gz.stat().st_mtime_ns
    leg_gz_mtime = leg_gz.stat().st_mtime_ns

    # 2. Non-crawl write (refresh_generated_at=False) preserves generated_at and skips compress_gzip.
    cache_same = DistributionCache('rolling', data=json.loads(pinned_bytes.decode('utf-8')))
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=real_compress_gzip) as spy_gz:
        write_distribution_cache(
            'rolling', cache_same, write_extended=True, output_dir=str(tmp_path),
            refresh_generated_at=False,
        )
    assert spy_gz.call_count == 0
    assert cache_same.generated_at == pinned_ts
    assert ext_gz.stat().st_mtime_ns == ext_gz_mtime
    assert leg_gz.stat().st_mtime_ns == leg_gz_mtime

    # 3. Non-crawl partial restore (e.g. only *-extended-cache.json.gz present):
    #    extended .json.gz is still skipped, while missing legacy .yaml.gz IS written.
    ext_json.unlink()
    leg_yaml.unlink()
    leg_gz.unlink()
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=real_compress_gzip) as spy_gz:
        write_distribution_cache(
            'rolling', cache_same, write_extended=True, output_dir=str(tmp_path),
            use_pigz=False, pigz_level=6, refresh_generated_at=False,
        )
    assert spy_gz.call_count == 1
    assert spy_gz.call_args.kwargs['use_pigz'] is False
    assert spy_gz.call_args.kwargs['pigz_level'] == 6
    assert cache_same.generated_at == pinned_ts
    assert ext_gz.stat().st_mtime_ns == ext_gz_mtime
    assert leg_gz.exists() and ext_json.exists()

    # 4. Crawled write (refresh_generated_at=True, default) always refreshes generated_at and
    #    recompresses Format 3 .json.gz, while still skipping unchanged Format 2 .yaml.gz.
    cache_crawled = DistributionCache('rolling', data=json.loads(pinned_bytes.decode('utf-8')))
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=real_compress_gzip) as spy_gz:
        write_distribution_cache(
            'rolling', cache_crawled, write_extended=True, output_dir=str(tmp_path),
            use_pigz=False,
        )
    assert spy_gz.call_count == 1  # extended .json.gz updated; legacy .yaml.gz unchanged & skipped
    assert cache_crawled.generated_at != pinned_ts
    reloaded = json.loads(decompress_gzip(ext_gz.read_bytes()).decode('utf-8'))
    assert reloaded['generated_at'] == cache_crawled.generated_at


def test_warm_crawl_updates_generated_at_while_cache_only_preserves_it(tmp_path, monkeypatch):
    from rosdistro.distribution_cache import CacheConfig
    from rosdistro.distribution_cache import compress_gzip as real_compress_gzip
    from rosdistro.distribution_cache_generator import generate_distribution_caches

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                'release': {
                    'packages': ['my_pkg'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://example.org/my_repo-release.git',
                    'version': '1.0.0-1',
                },
                'source': {
                    'type': 'git',
                    'url': 'https://example.org/my_repo.git',
                    'version': 'main',
                },
            }
        },
    }))
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {'rolling': {'distribution': ['rolling/distribution.yaml']}},
    }))
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    cfg = CacheConfig({
        'release_package_resources': {'package.xml': True},
        'source_package_resources': {'package.xml': True},
        'source_repo_metadata': {},
        'min_update_delta': 3600,
    })

    def fake_rel_mp(dist_name, repo, pkg_name, filepath='package.xml'):
        return _make_pkg_xml(pkg_name, '1.0.0')

    def fake_src_mp(repo, filepaths=None, metadata=None):
        rc = SourceRepositoryCache.from_ref('a' * 40)
        rc.add('my_pkg', '', _make_pkg_xml('my_pkg', '1.0.0'), 'package.xml')
        return rc

    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel_mp]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src_mp]):
        generate_distribution_caches(
            str(index_path), dist_names=['rolling'], preclean=True, config=cfg,
            output_dir=str(out_dir), use_pigz=False,
        )

    # Pin an older generated_at on disk so any crawl refresh is guaranteed to differ.
    pinned_ts = '2026-01-01T00:00:00Z'
    ext_json = out_dir / 'rolling-extended-cache.json'
    ext_gz = out_dir / 'rolling-extended-cache.json.gz'
    on_disk = json.loads(ext_json.read_text(encoding='utf-8'))
    on_disk['generated_at'] = pinned_ts
    pinned_bytes = json.dumps(on_disk, separators=(',', ':'), sort_keys=True, ensure_ascii=False).encode('utf-8')
    ext_json.write_bytes(pinned_bytes)
    ext_gz.write_bytes(real_compress_gzip(pinned_bytes, use_pigz=False))

    # 1. --cache-only / --no-crawl does NOT crawl -> preserves generated_at and skips recompression.
    with patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=real_compress_gzip) as spy_gz:
        caches_no_crawl = generate_distribution_caches(
            str(index_path), dist_names=['rolling'], cache_only=True, config=cfg,
            output_dir=str(out_dir), use_pigz=False,
        )
    assert caches_no_crawl['rolling'].generated_at == pinned_ts
    assert spy_gz.call_count == 0
    assert json.loads(ext_json.read_text(encoding='utf-8'))['generated_at'] == pinned_ts

    # 2. Warm crawl where release is cached and source is skipped due to recency (min_update_delta):
    #    generated_at MUST update (Format 3 rewritten), while unchanged legacy Format 2 .yaml.gz is skipped.
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel_mp]), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src_mp]), \
            patch('rosdistro.distribution_cache_generator.compress_gzip', wraps=real_compress_gzip) as spy_gz:
        caches_warm = generate_distribution_caches(
            str(index_path), dist_names=['rolling'], preclean=False, config=cfg,
            output_dir=str(out_dir), use_pigz=False,
        )
    assert caches_warm['rolling'].generated_at != pinned_ts
    assert json.loads(ext_json.read_text(encoding='utf-8'))['generated_at'] == caches_warm['rolling'].generated_at
    assert spy_gz.call_count == 1  # Format 3 .json.gz refreshed; Format 2 .yaml.gz unchanged & skipped


def test_build_cache_workflow_defaults():
    workflow_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        '.github', 'workflows', 'build_cache.yaml',
    )
    raw = open(workflow_path, 'r', encoding='utf-8').read()
    parsed = yaml.safe_load(raw)
    on_block = parsed.get('on') or parsed.get(True)
    inputs = on_block['workflow_call']['inputs']
    assert inputs['min-update-delta']['default'] == '21600'
    assert inputs['use-pigz']['type'] == 'boolean'
    assert inputs['use-pigz']['default'] is True
    assert inputs['pigz-level']['default'] == ''
    assert '--no-pigz' in raw
    assert '--pigz-level' in raw










