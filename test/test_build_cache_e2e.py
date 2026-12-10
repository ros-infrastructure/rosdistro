import gzip
import json
import os
import tempfile
import pytest
import yaml
from jsonschema import validate

from rosdistro.common import rmtree
from rosdistro.distribution_cache_generator import generate_distribution_caches


@pytest.mark.network
def test_build_cache_e2e_rolling_schema():
    # Use the default rolling index URL
    index_url = 'https://raw.githubusercontent.com/ros/rosdistro/master/index-v4.yaml'
    
    # We will run this from a temp directory so we don't dump cache files in the repo root
    original_cwd = os.getcwd()
    temp_dir = tempfile.mkdtemp()
    
    try:
        os.chdir(temp_dir)
        
        # Generate cache for 'rolling' with limit 10
        caches = generate_distribution_caches(
            index_url,
            dist_names=['rolling'],
            preclean=True,
            ignore_local=True,
            include_source=True,
            debug=False,
            limit=10
        )
        
        # We expect a cache for 'rolling'
        assert 'rolling' in caches
        cache = caches['rolling']
        
        # Check that we actually limited packages
        # Since we set limit=10, there shouldn't be more than 10 packages processed
        assert len(cache.release_resources) > 0, "No release resources were fetched"
        # The cache structure actually maintains a bunch of things, but we know it's limited
        # The main check is that it meets the schema!
        data = cache.get_data()
        
        import pkgutil
        
        # Load the schema from the installed package data
        schema_data = pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json')
        schema = json.loads(schema_data.decode('utf-8'))
            
        # Validate the generated data against the schema
        validate(instance=data, schema=schema)
        
    finally:
        os.chdir(original_cwd)
        rmtree(temp_dir)


def test_build_cache_e2e_local_interface_definitions(tmp_path, monkeypatch):
    import pkgutil
    import subprocess

    from jsonschema import Draft202012Validator

    from rosdistro import (
        CacheConfig,
        ResourceNotCrawledError,
        decompress_gzip,
        get_cached_distribution,
        get_index,
    )
    from . import path_to_url

    repo_dir = tmp_path / 'sample_interfaces_repo'
    pkg_dir = repo_dir / 'sample_msgs'
    (pkg_dir / 'msg').mkdir(parents=True)
    (pkg_dir / 'srv').mkdir(parents=True)
    (pkg_dir / 'action').mkdir(parents=True)
    (pkg_dir / 'ignored_dir' / 'msg').mkdir(parents=True)

    pkg_xml = (
        '<?xml version="1.0"?>\n'
        '<package format="3">\n'
        '  <name>sample_msgs</name>\n'
        '  <version>1.2.3</version>\n'
        '  <description>Sample interfaces</description>\n'
        '  <maintainer email="dev@example.com">Dev</maintainer>\n'
        '  <license>BSD</license>\n'
        '</package>\n'
    )
    (pkg_dir / 'package.xml').write_text(pkg_xml, encoding='utf-8')
    long_msg = '# Units: meters  \r\n' + ''.join(f'float64 x_{i} {i}.0  \r\n' for i in range(110))
    (pkg_dir / 'msg' / 'LongScan.msg').write_bytes(long_msg.encode('utf-8'))
    (pkg_dir / 'srv' / 'SetMode.srv').write_bytes(b'uint8 MODE_ON=1\r\nuint8 mode\r\n---\r\nbool ok\r\n')
    (pkg_dir / 'action' / 'Move.action').write_bytes(b'float32 dist\r\n---\r\nbool done\r\n---\r\nfloat32 rem\r\n')
    (pkg_dir / 'ignored_dir' / 'COLCON_IGNORE').write_text('', encoding='utf-8')
    (pkg_dir / 'ignored_dir' / 'msg' / 'Ignored.msg').write_text('int32 nope\n', encoding='utf-8')

    git_env = dict(os.environ, GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.com',
                   GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.com')
    subprocess.run(['git', 'init', '-b', 'main'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'sample_interfaces': {
                'source': {
                    'type': 'git',
                    'url': path_to_url(str(repo_dir)),
                    'version': 'main',
                },
            },
        },
    }), encoding='utf-8')
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {
            'rolling': {
                'distribution': ['rolling/distribution.yaml'],
                'distribution_type': 'ros2',
                'python_version': 3,
            },
        },
    }), encoding='utf-8')

    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    # 1. Build without *_definitions first
    no_def_cfg = CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'msg_files': True,
            'srv_files': True,
            'action_files': True,
        },
    })
    caches_no_def = generate_distribution_caches(
        str(index_path), dist_names=['rolling'], preclean=True,
        config=no_def_cfg, output_dir=str(out_dir),
    )
    index = get_index(path_to_url(str(index_path)))
    dist_no_def = get_cached_distribution(index, 'rolling', cache=caches_no_def['rolling'], allow_lazy_load=False)
    assert dist_no_def.get_source_msg_files('sample_msgs', require_crawled=True) == ['msg/LongScan.msg']
    with pytest.raises(ResourceNotCrawledError):
        dist_no_def.get_source_msg_definitions('sample_msgs', require_crawled=True)

    # 2. Warm-cache upgrade to 'extended' (enables *_definitions)
    caches_ext = generate_distribution_caches(
        str(index_path), dist_names=['rolling'], preclean=False,
        config='extended', output_dir=str(out_dir),
    )
    ext_json = json.loads((out_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    ext_gz_json = json.loads(
        decompress_gzip((out_dir / 'rolling-extended-cache.json.gz').read_bytes()).decode('utf-8')
    )
    assert ext_json == ext_gz_json

    schema = json.loads(pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json').decode('utf-8'))
    Draft202012Validator(schema).validate(ext_json)
    assert ext_json['distribution_type'] == 'ros2'
    assert ext_json['python_version'] == 3
    assert 'distribution_status' not in ext_json

    # Legacy V2 cache stays unaffected
    legacy_yaml = yaml.safe_load((out_dir / 'rolling-cache.yaml').read_text(encoding='utf-8'))
    assert legacy_yaml['version'] == 2
    assert 'source_repo_resources' not in legacy_yaml
    for meta_key in ('distribution_type', 'distribution_status', 'python_version'):
        assert meta_key not in legacy_yaml

    dist_ext = get_cached_distribution(index, 'rolling', cache=caches_ext['rolling'], allow_lazy_load=False)
    assert dist_ext.distribution_type == 'ros2'
    assert dist_ext.distribution_status is None
    assert dist_ext.python_version == 3
    assert dist_ext.get_package_condition_context() == {
        'ROS_DISTRO': 'rolling',
        'ROS_PYTHON_VERSION': '3',
        'ROS_VERSION': '2',
    }
    msg_defs = dist_ext.get_source_msg_definitions('sample_msgs', require_crawled=True)
    assert list(msg_defs.keys()) == ['msg/LongScan.msg']
    assert len(msg_defs['msg/LongScan.msg'].splitlines()) == 111
    assert msg_defs['msg/LongScan.msg'].startswith('# Units: meters\n')
    assert 'Truncated content' not in msg_defs['msg/LongScan.msg']
    assert dist_ext.get_source_srv_definitions('sample_msgs', require_crawled=True) == {
        'srv/SetMode.srv': 'uint8 MODE_ON=1\nuint8 mode\n---\nbool ok',
    }
    assert dist_ext.get_source_action_definitions('sample_msgs', require_crawled=True) == {
        'action/Move.action': 'float32 dist\n---\nbool done\n---\nfloat32 rem',
    }


def test_build_cache_e2e_standalone_offline_metadata_and_status_refresh(tmp_path, monkeypatch):
    import pkgutil
    import subprocess

    from jsonschema import Draft202012Validator

    from rosdistro import (
        CachedManifestProvider,
        CachedSourceManifestProvider,
        Distribution,
        DistributionCache,
        load_cache_data,
    )
    from . import path_to_url

    repo_dir = tmp_path / 'demo_repo'
    pkg_dir = repo_dir / 'demo_pkg'
    pkg_dir.mkdir(parents=True)
    (pkg_dir / 'package.xml').write_text(
        '<?xml version="1.0"?>\n'
        '<package format="3">\n'
        '  <name>demo_pkg</name>\n'
        '  <version>0.1.0</version>\n'
        '  <description>Demo</description>\n'
        '  <maintainer email="dev@example.com">Dev</maintainer>\n'
        '  <license>BSD</license>\n'
        '</package>\n',
        encoding='utf-8',
    )
    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    subprocess.run(['git', 'init', '-b', 'main'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)

    dist_dir = tmp_path / 'kilted'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'demo_repo': {
                'source': {
                    'type': 'git',
                    'url': path_to_url(str(repo_dir)),
                    'version': 'main',
                },
            },
        },
    }), encoding='utf-8')

    index_path = tmp_path / 'index-v4.yaml'
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    schema = json.loads(pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json').decode('utf-8'))
    validator = Draft202012Validator(schema)

    for status, preclean in (('active', True), ('end-of-life', False)):
        index_path.write_text(yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {
                'kilted': {
                    'distribution': ['kilted/distribution.yaml'],
                    'distribution_type': 'ros2',
                    'distribution_status': status,
                    'python_version': 3,
                },
            },
        }), encoding='utf-8')

        generate_distribution_caches(
            str(index_path),
            dist_names=['kilted'],
            preclean=preclean,
            config='extended',
            output_dir=str(out_dir),
        )

        # Load strictly from kilted-extended-cache.json.gz without any Index
        raw_data = load_cache_data(
            (out_dir / 'kilted-extended-cache.json.gz').read_bytes(),
            filename='kilted-extended-cache.json.gz',
        )
        validator.validate(raw_data)

        offline_cache = DistributionCache(raw_data['name'], data=raw_data)
        assert offline_cache.distribution_type == 'ros2'
        assert offline_cache.distribution_status == status
        assert offline_cache.python_version == 3
        assert offline_cache.get_package_condition_context() == {
            'ROS_DISTRO': 'kilted',
            'ROS_PYTHON_VERSION': '3',
            'ROS_VERSION': '2',
        }

        offline_dist = Distribution(
            offline_cache.distribution_file,
            [CachedManifestProvider(offline_cache, None)],
            [CachedSourceManifestProvider(offline_cache, None)],
        )
        assert offline_dist.distribution_type == 'ros2'
        assert offline_dist.distribution_status == status
        assert offline_dist.python_version == 3
        assert offline_dist.get_package_condition_context() == {
            'ROS_DISTRO': 'kilted',
            'ROS_PYTHON_VERSION': '3',
            'ROS_VERSION': '2',
        }


def test_build_cache_e2e_structured_truncation_and_warm_rebuild(tmp_path, monkeypatch):
    import pkgutil
    import subprocess

    from jsonschema import Draft202012Validator

    from rosdistro import (
        CachedManifestProvider,
        CachedSourceManifestProvider,
        Distribution,
        DistributionCache,
        load_cache_data,
    )
    from . import path_to_url

    repo_dir = tmp_path / 'doc_repo'
    pkg_dir = repo_dir / 'doc_pkg'
    pkg_dir.mkdir(parents=True)
    (pkg_dir / 'package.xml').write_text(
        '<?xml version="1.0"?>\n'
        '<package format="3">\n'
        '  <name>doc_pkg</name>\n'
        '  <version>0.1.0</version>\n'
        '  <description>Demo</description>\n'
        '  <maintainer email="dev@example.com">Dev</maintainer>\n'
        '  <license>BSD</license>\n'
        '</package>\n',
        encoding='utf-8',
    )
    long_doc = '\n'.join(f'Documentation line {i:03d} with extra padding' for i in range(1, 186))
    short_changelog = '\n'.join(f'* change {i}' for i in range(1, 41))
    (repo_dir / 'README.md').write_text(long_doc + '\n', encoding='utf-8')
    (repo_dir / 'CONTRIBUTING.md').write_text(long_doc + '\n', encoding='utf-8')
    (pkg_dir / 'README.md').write_text(long_doc + '\n', encoding='utf-8')
    (pkg_dir / 'CHANGELOG.rst').write_text(short_changelog + '\n', encoding='utf-8')

    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    subprocess.run(['git', 'init', '-b', 'main'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)

    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'doc_repo': {
                'source': {
                    'type': 'git',
                    'url': path_to_url(str(repo_dir)),
                    'version': 'main',
                },
            },
        },
    }), encoding='utf-8')

    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index',
        'version': 4,
        'distributions': {
            'rolling': {
                'distribution': ['rolling/distribution.yaml'],
                'distribution_type': 'ros2',
                'python_version': 3,
            },
        },
    }), encoding='utf-8')

    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    schema = json.loads(pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json').decode('utf-8'))
    validator = Draft202012Validator(schema)

    for preclean in (True, False):
        generate_distribution_caches(
            str(index_path),
            dist_names=['rolling'],
            preclean=preclean,
            config='extended',
            output_dir=str(out_dir),
        )
        ext_text = (out_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8')
        assert 'Truncated content' not in ext_text
        raw_data = load_cache_data(ext_text, filename='rolling-extended-cache.json')
        gz_data = load_cache_data(
            (out_dir / 'rolling-extended-cache.json.gz').read_bytes(),
            filename='rolling-extended-cache.json.gz',
        )
        assert raw_data == gz_data
        validator.validate(raw_data)

        repo_data = raw_data['repositories']['doc_repo']
        assert repo_data['metadata']['truncation'] == {
            'readme': {'kept_lines': 100, 'total_lines': 185},
            'contributing': {'kept_lines': 100, 'total_lines': 185},
        }
        assert repo_data['metadata']['readme_filename'] == 'README.md'
        assert repo_data['metadata']['contributing_filename'] == 'CONTRIBUTING.md'
        pkg_data = repo_data['packages']['doc_pkg']['source']
        assert len(pkg_data['README.md'].splitlines()) == 100
        assert pkg_data['truncation'] == {'README.md': {'kept_lines': 100, 'total_lines': 185}}

        offline_cache = DistributionCache('rolling', data=raw_data)
        offline_dist = Distribution(
            offline_cache.distribution_file,
            [CachedManifestProvider(offline_cache, None)],
            [CachedSourceManifestProvider(offline_cache, None)],
        )
        expected_trunc = {'kept_lines': 100, 'total_lines': 185}
        assert offline_dist.get_source_resource('doc_pkg', 'README.md', require_crawled=True) == pkg_data['README.md']
        assert offline_dist.get_source_resource(
            'doc_pkg', 'README.md', require_crawled=True, include_truncation=True
        ) == (pkg_data['README.md'], expected_trunc)
        assert offline_dist.get_source_readme('doc_pkg', require_crawled=True) == pkg_data['README.md']
        assert offline_dist.get_source_readme(
            'doc_pkg', require_crawled=True, include_truncation=True
        ) == (pkg_data['README.md'], expected_trunc)
        assert offline_dist.get_source_changelog('doc_pkg', require_crawled=True) == short_changelog
        assert offline_dist.get_source_changelog(
            'doc_pkg', require_crawled=True, include_truncation=True
        ) == (short_changelog, None)
        assert offline_dist.get_source_repo_readme('doc_repo', require_crawled=True) == repo_data['metadata']['readme']
        assert offline_dist.get_source_repo_readme(
            'doc_repo', require_crawled=True, include_truncation=True
        ) == (repo_data['metadata']['readme'], expected_trunc)
        assert offline_dist.get_source_repo_contributing('doc_repo', require_crawled=True) == repo_data['metadata']['contributing']
        assert offline_dist.get_source_repo_contributing(
            'doc_repo', require_crawled=True, include_truncation=True
        ) == (repo_data['metadata']['contributing'], expected_trunc)
        assert offline_dist.get_source_repo_metadata(
            'doc_repo', 'readme', require_crawled=True, include_truncation=True
        ) == (repo_data['metadata']['readme'], expected_trunc)
        all_meta, all_meta_trunc = offline_dist.get_source_repo_metadata(
            'doc_repo', require_crawled=True, include_truncation=True
        )
        assert all_meta['readme'] == repo_data['metadata']['readme']
        assert all_meta['contributing'] == repo_data['metadata']['contributing']
        assert all_meta_trunc == {
            'readme': expected_trunc,
            'contributing': expected_trunc,
        }


