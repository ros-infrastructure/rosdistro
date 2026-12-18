import json

import pytest
import yaml

from rosdistro import (
    CacheConfig,
    CachedManifestProvider,
    CachedSourceManifestProvider,
    Distribution,
    DistributionCache,
    ResourceNotCrawledError,
    decompress_gzip,
    get_cached_distribution,
    get_index,
    load_cache_data,
)
from rosdistro.distribution_cache_generator import generate_distribution_caches

from . import path_to_url
from .helpers import init_git_repo, pkg_xml, validate_cache_data, write_index_and_distros


@pytest.mark.network
def test_build_cache_e2e_rolling_schema(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = CacheConfig.extended()
    cfg['rosdep']['limit'] = 2
    cfg['rosdep']['platforms'] = 'release_platforms'
    caches = generate_distribution_caches(
        'https://raw.githubusercontent.com/ros/rosdistro/master/index-v4.yaml',
        dist_names=['rolling'], preclean=True, ignore_local=True, include_source=True,
        debug=False, limit=2, config=cfg,
    )
    assert 'rolling' in caches and len(caches['rolling'].release_resources) > 0
    assert len(caches['rolling'].rosdep_resources.get('keys', {})) <= 2
    validate_cache_data(caches['rolling'].get_data(version=3))


def test_build_cache_e2e_local_interface_definitions(tmp_path, monkeypatch):
    long_msg = '# Units: meters  \r\n' + ''.join(f'float64 x_{i} {i}.0  \r\n' for i in range(110))
    repo_dir = init_git_repo(tmp_path / 'sample_interfaces_repo', {
        'sample_msgs/package.xml': pkg_xml('sample_msgs', '1.2.3'),
        'sample_msgs/msg/LongScan.msg': long_msg.encode('utf-8'),
        'sample_msgs/srv/SetMode.srv': b'uint8 MODE_ON=1\r\nuint8 mode\r\n---\r\nbool ok\r\n',
        'sample_msgs/action/Move.action': b'float32 dist\r\n---\r\nbool done\r\n---\r\nfloat32 rem\r\n',
        'sample_msgs/ignored_dir/COLCON_IGNORE': '',
        'sample_msgs/ignored_dir/msg/Ignored.msg': 'int32 nope\n',
    })
    dist_dir = tmp_path / 'rolling'
    dist_dir.mkdir()
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump({
        'type': 'distribution', 'version': 2,
        'repositories': {'sample_interfaces': {'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'}}},
    }), encoding='utf-8')
    index_path = tmp_path / 'index-v4.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index', 'version': 4,
        'distributions': {'rolling': {'distribution': ['rolling/distribution.yaml'], 'distribution_type': 'ros2', 'python_version': 3}},
    }), encoding='utf-8')

    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    no_def_cfg = CacheConfig({
        'source_package_resources': {'package.xml': True, 'msg_files': True, 'srv_files': True, 'action_files': True},
    })
    caches_no_def = generate_distribution_caches(
        str(index_path), dist_names=['rolling'], preclean=True, config=no_def_cfg, output_dir=str(out_dir),
    )
    index = get_index(path_to_url(str(index_path)))
    dist_no_def = get_cached_distribution(index, 'rolling', cache=caches_no_def['rolling'], allow_lazy_load=False)
    assert dist_no_def.get_source_resource('sample_msgs', 'msg_files', require_crawled=True) == ['msg/LongScan.msg']
    with pytest.raises(ResourceNotCrawledError):
        dist_no_def.get_source_resource('sample_msgs', 'msg_definitions', require_crawled=True)

    # Warm-cache upgrade to 'extended'
    caches_ext = generate_distribution_caches(
        str(index_path), dist_names=['rolling'], preclean=False, config='extended', output_dir=str(out_dir),
    )
    ext_json = json.loads((out_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8'))
    assert ext_json == json.loads(decompress_gzip((out_dir / 'rolling-extended-cache.json.gz').read_bytes()).decode('utf-8'))
    validate_cache_data(ext_json)
    assert ext_json['distribution_type'] == 'ros2' and ext_json['python_version'] == 3 and 'distribution_status' not in ext_json

    legacy_yaml = yaml.safe_load((out_dir / 'rolling-cache.yaml').read_text(encoding='utf-8'))
    assert legacy_yaml['version'] == 2 and 'source_repo_resources' not in legacy_yaml
    assert not any(k in legacy_yaml for k in ('distribution_type', 'distribution_status', 'python_version'))

    dist_ext = get_cached_distribution(index, 'rolling', cache=caches_ext['rolling'], allow_lazy_load=False)
    assert (dist_ext.distribution_type, dist_ext.distribution_status, dist_ext.python_version) == ('ros2', None, 3)
    assert dist_ext.get_package_condition_context() == {'ROS_DISTRO': 'rolling', 'ROS_PYTHON_VERSION': '3', 'ROS_VERSION': '2'}
    msg_defs = dist_ext.get_source_resource('sample_msgs', 'msg_definitions', require_crawled=True)
    assert list(msg_defs.keys()) == ['msg/LongScan.msg']
    assert len(msg_defs['msg/LongScan.msg'].splitlines()) == 111
    assert msg_defs['msg/LongScan.msg'].startswith('# Units: meters\n') and 'Truncated content' not in msg_defs['msg/LongScan.msg']
    assert dist_ext.get_source_resource('sample_msgs', 'srv_definitions', require_crawled=True) == {
        'srv/SetMode.srv': 'uint8 MODE_ON=1\nuint8 mode\n---\nbool ok',
    }
    assert dist_ext.get_source_resource('sample_msgs', 'action_definitions', require_crawled=True) == {
        'action/Move.action': 'float32 dist\n---\nbool done\n---\nfloat32 rem',
    }


def test_build_cache_e2e_standalone_offline_metadata_and_status_refresh(tmp_path, monkeypatch):
    repo_dir = init_git_repo(tmp_path / 'demo_repo', {'demo_pkg/package.xml': pkg_xml('demo_pkg', '0.1.0')})
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    for status, preclean in (('active', True), ('end-of-life', False)):
        index_path = write_index_and_distros(
            tmp_path,
            {'kilted': {'demo_repo': {'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'}}}},
            extra_dist_fields={'kilted': {'distribution_status': status}},
        )
        generate_distribution_caches(
            index_path, dist_names=['kilted'], preclean=preclean, config='extended', output_dir=str(out_dir),
        )
        raw_data = load_cache_data(
            (out_dir / 'kilted-extended-cache.json.gz').read_bytes(), filename='kilted-extended-cache.json.gz',
        )
        validate_cache_data(raw_data)

        offline_cache = DistributionCache(raw_data['name'], data=raw_data)
        offline_dist = Distribution(
            offline_cache.distribution_file,
            [CachedManifestProvider(offline_cache, None)],
            [CachedSourceManifestProvider(offline_cache, None)],
        )
        for obj in (offline_cache, offline_dist):
            assert (obj.distribution_type, obj.distribution_status, obj.python_version) == ('ros2', status, 3)
            assert obj.get_package_condition_context() == {'ROS_DISTRO': 'kilted', 'ROS_PYTHON_VERSION': '3', 'ROS_VERSION': '2'}


def test_build_cache_e2e_structured_truncation_and_warm_rebuild(tmp_path, monkeypatch):
    long_doc = '\n'.join(f'Documentation line {i:03d} with extra padding' for i in range(1, 186))
    short_changelog = '\n'.join(f'* change {i}' for i in range(1, 41))
    repo_dir = init_git_repo(tmp_path / 'doc_repo', {
        'doc_pkg/package.xml': pkg_xml('doc_pkg', '0.1.0'),
        'README.md': long_doc + '\n',
        'CONTRIBUTING.md': long_doc + '\n',
        'doc_pkg/README.md': long_doc + '\n',
        'doc_pkg/CHANGELOG.rst': short_changelog + '\n',
    })
    index_path = write_index_and_distros(tmp_path, {
        'rolling': {'doc_repo': {'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'}}},
    })
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    expected_trunc = {'kept_lines': 100, 'total_lines': 185}
    for preclean in (True, False):
        generate_distribution_caches(
            index_path, dist_names=['rolling'], preclean=preclean, config='extended', output_dir=str(out_dir),
        )
        ext_text = (out_dir / 'rolling-extended-cache.json').read_text(encoding='utf-8')
        assert 'Truncated content' not in ext_text
        raw_data = load_cache_data(ext_text, filename='rolling-extended-cache.json')
        assert raw_data == load_cache_data(
            (out_dir / 'rolling-extended-cache.json.gz').read_bytes(), filename='rolling-extended-cache.json.gz',
        )
        validate_cache_data(raw_data)

        repo_data = raw_data['repositories']['doc_repo']
        assert repo_data['metadata']['truncation'] == {'readme': expected_trunc, 'contributing': expected_trunc}
        assert repo_data['metadata']['readme_filename'] == 'README.md'
        assert repo_data['metadata']['contributing_filename'] == 'CONTRIBUTING.md'
        pkg_data = repo_data['packages']['doc_pkg']['source']
        assert len(pkg_data['README.md'].splitlines()) == 100
        assert pkg_data['truncation'] == {'README.md': expected_trunc}

        offline_cache = DistributionCache('rolling', data=raw_data)
        offline_dist = Distribution(
            offline_cache.distribution_file,
            [CachedManifestProvider(offline_cache, None)],
            [CachedSourceManifestProvider(offline_cache, None)],
        )
        assert offline_dist.get_source_resource('doc_pkg', 'README.md', require_crawled=True, include_truncation=True) == (pkg_data['README.md'], expected_trunc)
        assert offline_dist.get_source_resource('doc_pkg', 'CHANGELOG.rst', require_crawled=True, include_truncation=True) == (short_changelog, None)
        assert offline_dist.get_source_repo_metadata('doc_repo', 'readme', require_crawled=True, include_truncation=True) == (repo_data['metadata']['readme'], expected_trunc)
        assert offline_dist.get_source_repo_metadata('doc_repo', 'contributing', require_crawled=True, include_truncation=True) == (repo_data['metadata']['contributing'], expected_trunc)
        all_meta, all_meta_trunc = offline_dist.get_source_repo_metadata('doc_repo', require_crawled=True, include_truncation=True)
        assert all_meta['readme'] == repo_data['metadata']['readme'] and all_meta['contributing'] == repo_data['metadata']['contributing']
        assert all_meta_trunc == {'readme': expected_trunc, 'contributing': expected_trunc}
