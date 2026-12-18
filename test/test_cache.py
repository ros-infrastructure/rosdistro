import os

import pytest
import yaml

from rosdistro import (
    CacheConfig,
    DEFAULT_EXTENDED_CONFIG,
    DistributionCache,
    MINIMAL_CACHE_CONFIG,
    get_distribution_cache,
    get_index,
    get_release_cache,
    load_cache_yaml,
)
from rosdistro.loader import load_url
from rosdistro.release_cache import ReleaseCache
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url
from .helpers import make_source_repo_cache

FILES_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'files'))


def _load_foo_distribution_data():
    url = path_to_url(os.path.join(FILES_DIR, 'foo', 'distribution.yaml'))
    return yaml.safe_load(load_url(url))


def test_get_release_cache():
    i = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml')))
    dist_cache = get_distribution_cache(i, 'foo')
    assert isinstance(dist_cache, DistributionCache)
    assert 'catkin' in dist_cache.release_package_xmls
    assert 'catkin' in dist_cache.release_resources

    rel_cache = get_release_cache(i, 'foo')
    assert isinstance(rel_cache, ReleaseCache)
    assert 'catkin' in rel_cache.package_xmls
    assert 'catkin' in rel_cache.release_package_xmls


def test_cache_config_normalization_and_presets(tmp_path):
    minimal = CacheConfig.minimal()
    assert minimal == MINIMAL_CACHE_CONFIG
    assert minimal.is_release_resource_enabled('package.xml') is True
    assert minimal.is_release_resource_enabled('README.md') is False
    assert minimal.is_source_resource_enabled('package.xml') is False
    assert minimal.is_source_metadata_enabled('stars') is False
    assert minimal.has_any_source_enabled() is False
    assert minimal.fallback_src_to_doc is True

    extended = CacheConfig.extended()
    assert extended == DEFAULT_EXTENDED_CONFIG
    assert extended.is_release_resource_enabled('package.xml') is True
    assert extended.is_release_resource_enabled('README.md') is True
    assert extended.get_release_resource_max_lines('README.md') == 100
    for src_res in (
        'package.xml', 'CHANGELOG.rst', 'launch_files', 'msg_files', 'srv_files', 'action_files',
        'msg_definitions', 'srv_definitions', 'action_definitions', 'plugin_definitions', 'launch_summaries',
    ):
        assert extended.is_source_resource_enabled(src_res) is True
    for no_ml in (
        'launch_files', 'msg_files', 'srv_files', 'action_files',
        'msg_definitions', 'srv_definitions', 'action_definitions',
    ):
        assert extended.get_source_resource_max_lines(no_ml) is None
    for def_key in ('msg_definitions', 'srv_definitions', 'action_definitions', 'plugin_definitions', 'launch_summaries'):
        assert minimal.is_source_resource_enabled(def_key) is False
        assert minimal.to_dict()['source_package_resources'][def_key] == {'enabled': False}
        assert extended.to_dict()['source_package_resources'][def_key] == {'enabled': True}

    no_trunc_cfg = CacheConfig({
        'source_package_resources': {
            'msg_definitions': {'enabled': True, 'max_lines': 10},
            'srv_definitions': 25,
            'action_definitions': {'enabled': False, 'max_lines': 5},
        },
    })
    assert no_trunc_cfg.to_dict()['source_package_resources']['msg_definitions'] == {'enabled': True}
    assert no_trunc_cfg.to_dict()['source_package_resources']['srv_definitions'] == {'enabled': True}
    assert no_trunc_cfg.to_dict()['source_package_resources']['action_definitions'] == {'enabled': False}
    for k in ('msg_definitions', 'srv_definitions', 'action_definitions'):
        assert no_trunc_cfg.get_source_resource_max_lines(k) is None

    for meta_key in ('stars', 'description', 'tags', 'last_commit_time', 'contributing', 'readme'):
        assert extended.is_source_metadata_enabled(meta_key) is True
    assert extended.has_any_source_enabled() is True
    assert extended.fallback_src_to_doc is True

    cfg_path = tmp_path / 'custom.yaml'
    cfg_path.write_text(yaml.safe_dump({
        'release_package_resources': {'README.md': {'max_lines': 40}, 'LICENSE': True},
        'source_package_resources': {'README.md': 25},
        'source_repo_metadata': {'stars': True, 'custom_metric': {'enabled': True}},
        'fallback_src_to_doc': False,
        'min_update_delta': 1800,
        'failure_retry_delta': 7200,
        'permanent_failure_retry_delta': 1209600,
        'limit': 5,
    }))
    cfg = CacheConfig.from_input(str(cfg_path))
    assert cfg.is_release_resource_enabled('package.xml') is True
    assert cfg.get_release_resource_max_lines('README.md') == 40
    assert cfg.is_release_resource_enabled('LICENSE') is True
    assert cfg.is_release_resource_enabled('CHANGELOG.rst') is False
    assert cfg.is_source_resource_enabled('package.xml') is True
    assert cfg.get_source_resource_max_lines('README.md') == 25
    assert cfg.is_source_metadata_enabled('stars') is True
    assert cfg.is_source_metadata_enabled('custom_metric') is True
    assert cfg.is_source_metadata_enabled('description') is False
    assert cfg.fallback_src_to_doc is False
    assert cfg.min_update_delta == 1800
    assert cfg.failure_retry_delta == 7200
    assert cfg.permanent_failure_retry_delta == 1209600
    assert cfg.get_failure_retry_delta(permanent=False) == 7200
    assert cfg.get_failure_retry_delta(permanent=True) == 1209600
    assert cfg.limit == 5
    # When failure_retry_delta is omitted, it defaults to min_update_delta;
    # permanent_failure_retry_delta defaults to 1 week (604800s).
    default_fail_cfg = CacheConfig({'min_update_delta': 900})
    assert default_fail_cfg.failure_retry_delta == 900
    assert default_fail_cfg.permanent_failure_retry_delta == 604800
    assert default_fail_cfg.get_failure_retry_delta(permanent=False) == 900
    assert default_fail_cfg.get_failure_retry_delta(permanent=True) == 604800

    with pytest.raises(ValueError, match='Unknown cache configuration keys'):
        CacheConfig({'unknown_top_level_key': True})
    assert CacheConfig.from_cache_data({'config': {'future_key': 123, 'limit': 10}}).limit == 10

    assert CacheConfig.from_input('extended', min_update_delta=86400).min_update_delta == 86400
    zero_cfg = CacheConfig.from_input({'min_update_delta': 1800}, min_update_delta=0)
    assert zero_cfg.min_update_delta == 0 and zero_cfg.failure_retry_delta == 0
    ttl_cfg = CacheConfig.from_input(
        {'min_update_delta': 1800}, failure_retry_delta=120, permanent_failure_retry_delta=86400
    )
    assert ttl_cfg.get_failure_retry_delta(permanent=False) == 120
    assert ttl_cfg.get_failure_retry_delta(permanent=True) == 86400
    for bad in (lambda: CacheConfig({'min_update_delta': -1}), lambda: CacheConfig.from_input('extended', min_update_delta=-5)):
        with pytest.raises(ValueError, match='min_update_delta must be >= 0'):
            bad()
    for bad in (lambda: CacheConfig({'failure_retry_delta': -1}), lambda: CacheConfig.from_input('extended', failure_retry_delta=-5)):
        with pytest.raises(ValueError, match='failure_retry_delta must be >= 0'):
            bad()
    for bad in (
        lambda: CacheConfig({'permanent_failure_retry_delta': -1}),
        lambda: CacheConfig.from_input('extended', permanent_failure_retry_delta=-5),
    ):
        with pytest.raises(ValueError, match='permanent_failure_retry_delta must be >= 0'):
            bad()


def test_distribution_cache_dual_v2_and_v3_export():
    dist_data = _load_foo_distribution_data()
    bar_xml = '<package><name>bar_repo</name><version>0.1.2</version></package>'
    cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.extended())
    cache.release_resources['bar_repo'] = {
        'version': '0.1.2-0', 'package.xml': bar_xml, 'README.md': '# bar_repo', 'CHANGELOG.rst': None,
    }
    repo_cache = make_source_repo_cache(
        ref='deadbeef', stars=12, description='Bar repository', tags=['ros', 'bar'],
        last_commit_time='2026-03-01T12:00:00Z', contributing='# Contributing', readme='# Repo Root README',
    )
    for res_name, val in (
        ('package.xml', bar_xml),
        ('README.md', '# bar_repo source'),
        ('launch_files', ['launch/demo.launch.py']),
        ('msg_files', ['msg/Bar.msg']),
        ('srv_files', ['srv/GetBar.srv']),
        ('action_files', ['action/DoBar.action']),
        ('msg_definitions', {r'msg\sub\Zed.msg': 'int32 z', 'msg/Bar.msg': 'int32 bar'}),
        ('srv_definitions', {'srv/GetBar.srv': '---\nint32 bar'}),
        ('action_definitions', {'action/DoBar.action': 'int32 goal\n---\nbool ok\n---\nfloat32 pct'}),
    ):
        repo_cache.add('bar_repo', 'src/bar_repo', val, res_name)
    cache.source_repo_resources['bar_repo'] = repo_cache

    assert isinstance(cache.release_package_xmls, dict)
    assert cache.release_package_xmls == {'bar_repo': bar_xml}
    assert yaml.safe_load(yaml.safe_dump(cache.release_package_xmls)) == {'bar_repo': bar_xml}
    view = cache.release_package_xmls
    view.update({'baz_pkg1': '<package><name>baz_pkg1</name></package>'})
    assert cache.release_resources['baz_pkg1']['package.xml'] == '<package><name>baz_pkg1</name></package>'
    assert view.pop('baz_pkg1') == '<package><name>baz_pkg1</name></package>'
    assert 'baz_pkg1' not in cache.release_resources
    assert repo_cache['bar_repo'][0] == 'src/bar_repo' and repo_cache['bar_repo'][1] == bar_xml

    rc_view = cache.source_repo_package_xmls['bar_repo']
    assert rc_view.get_metadata('stars') == 12
    assert rc_view.get_metadata('description') == 'Bar repository'
    assert rc_view.get_metadata('tags') == ['ros', 'bar']
    assert rc_view.get_metadata('last_commit_time') == '2026-03-01T12:00:00Z'
    assert rc_view.get_metadata('contributing') == '# Contributing'
    assert rc_view.get_metadata('readme') == '# Repo Root README'
    assert list(rc_view['bar_repo']['msg_definitions'].items()) == [
        ('msg/Bar.msg', 'int32 bar'), ('msg/sub/Zed.msg', 'int32 z'),
    ]

    v3_data = cache.get_data(version=3)
    assert v3_data['version'] == 3 and v3_data['config'] == CacheConfig.extended().to_dict()
    bar_entry = v3_data['repositories']['bar_repo']
    assert bar_entry['packages']['bar_repo']['release']['README.md'] == '# bar_repo'
    assert bar_entry['packages']['bar_repo']['release']['CHANGELOG.rst'] is None
    assert bar_entry['metadata']['stars'] == 12
    assert bar_entry['metadata']['contributing'] == '# Contributing'
    assert bar_entry['metadata']['readme'] == '# Repo Root README'
    bar_src = bar_entry['packages']['bar_repo']['source']
    assert bar_src['package_path'] == 'src/bar_repo'
    assert bar_src['launch_files'] == ['launch/demo.launch.py']
    assert bar_src['msg_definitions'] == {'msg/Bar.msg': 'int32 bar', 'msg/sub/Zed.msg': 'int32 z'}
    assert bar_src['srv_definitions'] == {'srv/GetBar.srv': '---\nint32 bar'}
    assert bar_src['action_definitions'] == {'action/DoBar.action': 'int32 goal\n---\nbool ok\n---\nfloat32 pct'}

    v2_data = cache.get_legacy_data()
    assert v2_data['version'] == 2 and 'config' not in v2_data and 'release_resources' not in v2_data
    assert v2_data['release_package_xmls'] == {'bar_repo': bar_xml}
    assert v2_data['source_repo_package_xmls'] == {}
    v2_with_src = cache.get_legacy_data(include_source=True)
    assert v2_with_src['source_repo_package_xmls']['bar_repo'] == {'_ref': 'deadbeef', 'bar_repo': ['src/bar_repo', bar_xml]}



def test_load_cache_yaml_legacy_python2_string_tags():
    legacy_yaml = (
        'type: cache\nversion: 2\nname: hydro\nrelease_package_xmls:\n'
        '  ar_sys: !!python/str "<?xml version=\\"1.0\\"?><package><name>ar_sys</name></package>"\n'
        '  uni_pkg: !!python/unicode "<?xml version=\\"1.0\\"?><package><name>uni_pkg</name>'
        '<maintainer email=\\"a@b.c\\">Ren\\u00e9</maintainer></package>"\n'
    )
    for payload in (legacy_yaml, legacy_yaml.encode('utf-8')):
        loaded = load_cache_yaml(payload)
        assert loaded['name'] == 'hydro'
        assert type(loaded['release_package_xmls']['ar_sys']) is str
        assert '<name>ar_sys</name>' in loaded['release_package_xmls']['ar_sys']
        assert type(loaded['release_package_xmls']['uni_pkg']) is str
        assert 'René' in loaded['release_package_xmls']['uni_pkg']

    for unsafe_yaml in ('bad: !!python/object/apply:os.system ["echo unsafe"]', 'bad: !!python/name:os.system'):
        with pytest.raises(yaml.constructor.ConstructorError):
            load_cache_yaml(unsafe_yaml)
    with pytest.raises(yaml.constructor.ConstructorError):
        yaml.safe_load('x: !!python/str "should still fail"')


def test_source_repository_cache_add_validation_and_package_path_normalization():
    rc = SourceRepositoryCache.from_ref('deadbeef')
    for pkg_name in ('depthai-ros', 'pkg.v2', 'foo_bar'):
        rc.add(pkg_name, './src/' + pkg_name + '/', '<package><name>%s</name></package>' % pkg_name)
        assert rc[pkg_name]['package_path'] == 'src/' + pkg_name

    for raw_path, expected in (('', ''), ('.', ''), ('./', ''), ('/', ''), (r'core\sub' + '\\', 'core/sub'), ('./src/my_pkg/', 'src/my_pkg')):
        rc.add('norm_pkg', raw_path, '<package><name>norm_pkg</name></package>')
        assert rc['norm_pkg']['package_path'] == expected

    for bad_name in ('', '_meta', 'a/b', '-bad', '.bad', None, 123):
        with pytest.raises(ValueError):
            rc.add(bad_name, '', '<package/>')
    for bad_path in (None, 123):
        with pytest.raises(TypeError):
            rc.add('valid_pkg', bad_path, '<package/>')


def test_cache_config_rejects_removed_yaml_alias_min_length():
    with pytest.raises(ValueError):
        CacheConfig({'yaml_alias_min_length': 100})
    with pytest.raises(ValueError):
        CacheConfig({'rosdep': {'yaml_alias_min_length': 10}})

    inferred = CacheConfig.from_cache_data({'config': {'yaml_alias_min_length': 100, 'limit': 5}})
    assert inferred.limit == 5
    assert 'yaml_alias_min_length' not in inferred and 'yaml_alias_min_length' not in inferred.to_dict()
