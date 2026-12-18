import copy
import gzip
import json
import os
import pickle
from unittest.mock import patch

from jsonschema import ValidationError
import pytest
import yaml

from rosdistro import (
    CacheConfig,
    CachedManifestProvider,
    CachedSourceManifestProvider,
    DEFAULT_EXTENDED_CONFIG,
    Distribution,
    DistributionCache,
    MINIMAL_CACHE_CONFIG,
    ResourceNotCrawledError,
    get_cached_distribution,
    get_distribution_cache,
    get_index,
    get_release_cache,
    load_cache_yaml,
)
from rosdistro.cli.rosdistro_build_cache import main as build_cache_main
from rosdistro.loader import load_url
from rosdistro.manifest_provider.sanitize import (
    sanitize_xml,
    set_truncation_entry,
    truncate_doc_with_metadata,
)
from rosdistro.manifest_provider.tree import IGNORE_MARKERS, list_local_repo_files
from rosdistro.release_cache import ReleaseCache
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url
from .helpers import load_validator, make_source_repo_cache, pkg_xml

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
    assert list(rc_view.get_package_resources('bar_repo')['msg_definitions'].items()) == [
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


def test_not_crawled_vs_not_found():
    index = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml')))
    dist_data = _load_foo_distribution_data()
    bar_xml = pkg_xml('bar_repo', '0.1.2', fmt=2)

    min_cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.minimal())
    min_cache.release_resources['bar_repo'] = {'package.xml': bar_xml}
    min_dist = get_cached_distribution(index, 'foo', cache=min_cache, allow_lazy_load=False)

    assert min_dist.is_release_resource_crawled('package.xml') is True
    assert min_dist.is_release_resource_crawled('README.md') is False
    assert min_dist.is_source_resource_crawled('package.xml') is False
    assert min_dist.is_source_metadata_crawled('stars') is False

    assert min_dist.get_release_resource('bar_repo', 'README.md') is None
    assert min_dist.get_source_package_xml('bar_repo') is None
    assert min_dist.get_source_repo_metadata('bar_repo', 'stars') is None

    with pytest.raises(ResourceNotCrawledError):
        min_dist.get_release_resource('bar_repo', 'README.md', require_crawled=True)
    with pytest.raises(ResourceNotCrawledError):
        min_dist.get_source_package_xml('bar_repo', require_crawled=True)
    with pytest.raises(ResourceNotCrawledError):
        min_dist.get_source_repo_metadata('bar_repo', 'stars', require_crawled=True)
    for res in ('msg_definitions', 'srv_definitions', 'action_definitions', 'plugin_definitions', 'launch_summaries'):
        with pytest.raises(ResourceNotCrawledError):
            min_dist.get_source_resource('bar_repo', res, require_crawled=True)

    ext_cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.extended())
    ext_cache.release_resources['bar_repo'] = {'package.xml': bar_xml, 'README.md': '# bar_repo', 'CHANGELOG.rst': None}
    rc = make_source_repo_cache(ref='deadbeef', stars=5)
    rc.add('bar_repo', '', bar_xml, 'package.xml')
    ext_cache.source_repo_resources['bar_repo'] = rc
    ext_dist = get_cached_distribution(index, 'foo', cache=ext_cache, allow_lazy_load=False)

    assert ext_dist.is_release_resource_crawled('CHANGELOG.rst') is True
    assert ext_dist.get_release_resource('bar_repo', 'CHANGELOG.rst', require_crawled=True) is None
    assert ext_dist.get_source_resource('bar_repo', 'README.md', require_crawled=True) is None
    assert ext_dist.get_source_repo_metadata('bar_repo', 'stars', require_crawled=True) == 5
    assert ext_dist.get_source_repo_metadata('bar_repo', 'description', require_crawled=True) is None
    with pytest.raises(ResourceNotCrawledError):
        ext_dist.get_release_resource('bar_repo', 'CMakeLists.txt', require_crawled=True)
    with pytest.raises(ResourceNotCrawledError):
        ext_dist.get_source_repo_metadata('bar_repo', 'unconfigured_key', require_crawled=True)

    # Skipped due to --limit
    assert ext_dist.is_release_resource_crawled('README.md', pkg_name='baz_pkg1') is False
    assert ext_dist.is_source_resource_crawled('README.md', pkg_name='baz_pkg1') is False
    assert ext_dist.is_source_metadata_crawled('stars', repo_name='baz-repo') is False
    with pytest.raises(ResourceNotCrawledError):
        ext_dist.get_release_resource('baz_pkg1', 'README.md', require_crawled=True)
    with pytest.raises(ResourceNotCrawledError):
        ext_dist.get_source_resource('baz_pkg1', 'README.md', require_crawled=True)
    with pytest.raises(ResourceNotCrawledError):
        ext_dist.get_source_repo_metadata('baz-repo', 'stars', require_crawled=True)

    # Doc-only repository respects fallback_src_to_doc
    dist_with_doc_only = copy.deepcopy(dist_data)
    dist_with_doc_only['repositories']['doc_only_repo'] = {
        'doc': {'type': 'git', 'url': 'https://github.com/example-test/doc_only_repo.git', 'version': 'main'},
    }
    doc_cache = DistributionCache('foo', distribution_file_data=dist_with_doc_only, config=CacheConfig.extended())
    doc_dist = get_cached_distribution(index, 'foo', cache=doc_cache, allow_lazy_load=False)
    assert doc_dist.is_source_resource_crawled('README.md', pkg_name='doc_only_repo') is False
    assert doc_dist.is_source_metadata_crawled('stars', repo_name='doc_only_repo') is False
    with pytest.raises(ResourceNotCrawledError):
        doc_dist.get_source_resource('doc_only_repo', 'README.md', require_crawled=True)

    no_fallback_cfg = CacheConfig.extended().to_dict()
    no_fallback_cfg['fallback_src_to_doc'] = False
    doc_cache.apply_config(no_fallback_cfg)
    assert doc_dist.is_source_resource_crawled('README.md', pkg_name='doc_only_repo') is True
    assert doc_dist.get_source_resource('doc_only_repo', 'README.md', require_crawled=True) is None
    assert doc_dist.get_source_repo_metadata('doc_only_repo', 'stars', require_crawled=True) is None


def test_package_path_posix_normalization():
    index = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml')))
    dist_data = _load_foo_distribution_data()
    bar_xml = '<?xml version="1.0" ?><package format="2"><name>bar_repo</name><version>0.1.2</version><description>bar</description><maintainer email="a@b.c">a</maintainer><license>BSD</license></package>'
    root_xml = '<?xml version="1.0" ?><package format="2"><name>root_pkg</name><version>0.1.2</version><description>root</description><maintainer email="a@b.c">a</maintainer><license>BSD</license></package>'

    repo_cache = SourceRepositoryCache.from_ref('deadbeef')
    repo_cache.add('bar_repo', r'core\bar_repo', bar_xml, 'package.xml')
    repo_cache.add('bar_repo', r'core\bar_repo', [r'launch\sub\demo.launch.py'], 'launch_files')
    repo_cache.add('posix_pkg', 'nested/posix_pkg', bar_xml, 'package.xml')
    repo_cache.add('root_pkg', '', root_xml, 'package.xml')

    assert repo_cache.get_package_resources('bar_repo')['package_path'] == 'core/bar_repo'
    assert repo_cache['bar_repo'][0] == 'core/bar_repo'
    assert repo_cache.get_package_resources('bar_repo')['launch_files'] == ['launch/sub/demo.launch.py']
    assert repo_cache.get_package_resources('posix_pkg')['package_path'] == 'nested/posix_pkg'
    assert repo_cache.get_package_resources('root_pkg')['package_path'] == '' and repo_cache['root_pkg'][0] == ''

    repo_cache.get_package_resources('bar_repo')['package_path'] = r'updated\bar_repo'
    assert repo_cache.get_package_resources('bar_repo')['package_path'] == 'updated/bar_repo'
    repo_cache.get_package_resources('bar_repo').update({'package_path': r'core\bar_repo'})
    assert repo_cache.get_package_resources('bar_repo')['package_path'] == 'core/bar_repo'

    v2_loaded = SourceRepositoryCache({'_ref': 'deadbeef', 'p_posix': ['a/b', bar_xml], 'p_win': [r'c\d', bar_xml]})
    assert v2_loaded.get_package_resources('p_win')['package_path'] == 'c/d' and v2_loaded['p_win'][0] == 'c/d'
    assert v2_loaded.get_data(version=2)['p_win'][0] == 'c/d'
    assert v2_loaded.get_data(version=3)['p_win']['package_path'] == 'c/d'

    cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.extended())
    cache.source_repo_resources['bar_repo'] = repo_cache
    cache.distribution_file.source_packages = cache.get_source_packages()
    dist = get_cached_distribution(index, 'foo', cache=cache, allow_lazy_load=False)
    assert dist.get_source_resource('bar_repo', 'package_path') == 'core/bar_repo'

    v3_data = cache.get_data(version=3)
    assert v3_data['repositories']['bar_repo']['packages']['bar_repo']['source']['package_path'] == 'core/bar_repo'
    assert cache.get_legacy_data(include_source=True)['source_repo_package_xmls']['bar_repo']['bar_repo'] == ['core/bar_repo', bar_xml]
    assert json.loads(json.dumps(v3_data, allow_nan=False))['repositories']['bar_repo']['packages']['bar_repo']['source']['package_path'] == 'core/bar_repo'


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


def test_legacy_python2_tagged_cache_loads_in_get_cache_and_build_cache(tmp_path, monkeypatch):
    dist_dir = tmp_path / 'hydro'
    dist_dir.mkdir()
    dist_data = {
        'type': 'distribution', 'version': 2,
        'repositories': {
            'ar_sys': {
                'release': {
                    'packages': ['ar_sys'],
                    'tags': {'release': 'release/hydro/{package}/{version}'},
                    'url': 'https://github.com/Sahloul/arsys_release.git',
                    'version': '1.0.4-0',
                },
            },
        },
    }
    (dist_dir / 'distribution.yaml').write_text(yaml.safe_dump(dist_data))
    ar_sys_xml = (
        '<?xml version="1.0"?><package><name>ar_sys</name><version>1.0.4</version>'
        '<description>ar_sys</description><maintainer email="a@example.com">René</maintainer>'
        '<license>BSD</license></package>'
    )
    legacy_cache_yaml = (
        'type: cache\nversion: 2\nname: hydro\ndistribution_file:\n'
        + '\n'.join('  ' + line for line in yaml.safe_dump(dist_data).splitlines())
        + '\nrelease_package_xmls:\n  ar_sys: !!python/str ' + json.dumps(ar_sys_xml, ensure_ascii=False) + '\n'
    )
    remote_cache_gz = tmp_path / 'remote_hydro-cache.yaml.gz'
    with gzip.open(remote_cache_gz, 'wb') as f:
        f.write(legacy_cache_yaml.encode('utf-8'))

    index_path = tmp_path / 'index.yaml'
    index_path.write_text(yaml.safe_dump({
        'type': 'index', 'version': 4,
        'distributions': {
            'hydro': {'distribution': ['hydro/distribution.yaml'], 'distribution_cache': path_to_url(str(remote_cache_gz))},
        },
    }))
    dist_cache = get_distribution_cache(get_index(path_to_url(str(index_path))), 'hydro')
    assert '<name>ar_sys</name>' in dist_cache.release_package_xmls['ar_sys']

    # Deprecated get_release_cache() also loads legacy !!python/str caches
    legacy_v1_cache_gz = tmp_path / 'remote_v1_hydro-cache.yaml.gz'
    with gzip.open(legacy_v1_cache_gz, 'wb') as f:
        f.write(legacy_cache_yaml.replace('  version: 2\n', '  version: 1\n', 1).encode('utf-8'))
    v1_index_path = tmp_path / 'index_v1.yaml'
    v1_index_path.write_text(yaml.safe_dump({
        'type': 'index', 'version': 3,
        'distributions': {
            'hydro': {'distribution': ['hydro/distribution.yaml'], 'distribution_cache': path_to_url(str(legacy_v1_cache_gz))},
        },
    }))
    assert 'ar_sys' in get_release_cache(get_index(path_to_url(str(v1_index_path))), 'hydro').release_package_xmls

    fetched = []

    def dead_repo_provider(_dist_name, _repo, pkg_name, filepath='package.xml'):
        if filepath == 'package.xml':
            fetched.append(pkg_name)
        raise RuntimeError('Repository not found')

    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)
    with patch('rosdistro.Distribution.default_manifest_providers', [dead_repo_provider]):
        assert not build_cache_main([str(index_path), 'hydro', '--strict'])
    assert fetched == []
    regenerated_text = (out_dir / 'hydro-cache.yaml').read_text(encoding='utf-8')
    assert 'ar_sys' in yaml.safe_load(regenerated_text)['release_package_xmls']
    assert '!!python/' not in regenerated_text

    local_dir = tmp_path / 'local_out'
    local_dir.mkdir()
    with gzip.open(local_dir / 'hydro-cache.yaml.gz', 'wb') as f:
        f.write(legacy_cache_yaml.encode('utf-8'))
    monkeypatch.chdir(local_dir)
    with patch('rosdistro.Distribution.default_manifest_providers', [dead_repo_provider]):
        assert not build_cache_main([str(index_path), 'hydro', '--strict'])
    assert fetched == []


def test_distribution_cache_metadata_roundtrip_pickle_apply_config_and_condition_context():
    dist_data = _load_foo_distribution_data()
    meta_keys = ('distribution_type', 'distribution_status', 'python_version')

    empty_cache = DistributionCache('foo', distribution_file_data=dist_data)
    assert (empty_cache.distribution_type, empty_cache.distribution_status, empty_cache.python_version) == (None, None, None)
    assert not any(k in empty_cache.get_data(version=3) for k in meta_keys)
    assert empty_cache.get_package_condition_context() == {'ROS_DISTRO': 'foo'}

    cache = DistributionCache(
        'foo', distribution_file_data=dist_data, config=CacheConfig.extended(),
        distribution_type='ros2', distribution_status='active', python_version=3,
    )
    v3_data = cache.get_data(version=3)
    assert (v3_data['distribution_type'], v3_data['distribution_status'], v3_data['python_version']) == ('ros2', 'active', 3)
    for v2_data in (cache.get_legacy_data(), cache.get_legacy_data(include_source=True), cache.get_data(version=2, include_source=True)):
        assert not any(k in v2_data for k in meta_keys)

    reloaded = DistributionCache('foo', data=v3_data)
    assert (reloaded.distribution_type, reloaded.distribution_status, reloaded.python_version) == ('ros2', 'active', 3)
    overridden = DistributionCache('foo', data=v3_data, distribution_status='end-of-life')
    assert (overridden.distribution_type, overridden.distribution_status, overridden.python_version) == ('ros2', 'end-of-life', 3)

    null_v3 = dict(v3_data, distribution_type=None, distribution_status=None, python_version=None)
    null_loaded = DistributionCache('foo', data=null_v3)
    assert not any(k in null_loaded.get_data(version=3) for k in meta_keys)

    v2_with_extra = dict(cache.get_legacy_data(), distribution_type='ros1')
    v2_loaded = DistributionCache('foo', data=v2_with_extra)
    assert v2_loaded.distribution_type is None

    unpickled = pickle.loads(pickle.dumps(reloaded))
    assert (unpickled.distribution_type, unpickled.distribution_status, unpickled.python_version) == ('ros2', 'active', 3)

    reloaded.apply_config(CacheConfig.minimal())
    assert (reloaded.distribution_type, reloaded.distribution_status, reloaded.python_version) == ('ros2', 'active', 3)

    reloaded.set_distribution_metadata(distribution_status='rolling')
    reloaded.set_distribution_metadata(distribution_type='ros1', python_version=2)
    assert reloaded.get_package_condition_context() == {'ROS_DISTRO': 'foo', 'ROS_PYTHON_VERSION': '2', 'ROS_VERSION': '1'}
    reloaded.set_distribution_metadata(distribution_status=None)
    assert 'distribution_status' not in reloaded.get_data(version=3)

    standalone_dist = Distribution(
        reloaded.distribution_file,
        [CachedManifestProvider(reloaded, None)],
        [CachedSourceManifestProvider(reloaded, None)],
    )
    assert (standalone_dist.distribution_type, standalone_dist.distribution_status, standalone_dist.python_version) == ('ros1', None, 2)
    assert standalone_dist.get_package_condition_context() == {'ROS_DISTRO': 'foo', 'ROS_PYTHON_VERSION': '2', 'ROS_VERSION': '1'}

    uncached_dist = Distribution(reloaded.distribution_file, manifest_providers=[], source_manifest_providers=[])
    assert uncached_dist.get_package_condition_context() == {'ROS_DISTRO': 'foo'}

    index_v4 = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v4.yaml')))
    index_v4.distributions['foo'].pop('distribution_cache', None)
    index_v4.distributions['foo'].pop('extended_distribution_cache', None)
    fallback_dist = get_cached_distribution(index_v4, 'foo', allow_lazy_load=True)
    assert (fallback_dist.distribution_type, fallback_dist.distribution_status, fallback_dist.python_version) == ('ros1', 'active', 3)
    assert fallback_dist.get_package_condition_context() == {'ROS_DISTRO': 'foo', 'ROS_PYTHON_VERSION': '3', 'ROS_VERSION': '1'}


def test_truncation_metadata_schema_accessors_v2_isolation_and_distribution_helpers():
    validator = load_validator()
    index = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v4.yaml')))
    dist_data = _load_foo_distribution_data()
    bar_xml = pkg_xml('bar_repo', '0.1.2', fmt=2)
    doc_185 = '\n'.join(f'Line {i}' for i in range(1, 186))
    doc_40 = '\n'.join(f'Short {i}' for i in range(1, 41))
    rel_readme, expected_trunc = truncate_doc_with_metadata(doc_185, 100)

    cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.extended())
    rel_entry = {'version': '0.1.2-0', 'package.xml': bar_xml, 'README.md': rel_readme, 'CHANGELOG.rst': doc_40}
    set_truncation_entry(rel_entry, 'README.md', expected_trunc)
    cache.release_resources['bar_repo'] = rel_entry

    rc = make_source_repo_cache(ref='deadbeef', stars=12, readme=rel_readme, contributing=doc_40)
    rc.set_metadata_truncation('readme', expected_trunc)
    rc.add('bar_repo', 'src/bar_repo', bar_xml, 'package.xml')
    rc.add('bar_repo', 'src/bar_repo', rel_readme, 'README.md')
    rc.set_resource_truncation('bar_repo', 'README.md', expected_trunc)
    rc.add('bar_repo', 'src/bar_repo', doc_40, 'CHANGELOG.rst')
    cache.source_repo_resources['bar_repo'] = rc
    cache.distribution_file.source_packages = cache.get_source_packages()

    assert rc.get_all_metadata() == {'stars': 12, 'readme': rel_readme, 'contributing': doc_40}
    assert rc.get_metadata_truncation('readme') == expected_trunc
    assert rc.get_metadata_truncation('_readme') == expected_trunc
    assert rc.get_metadata_truncation('contributing') is None
    assert rc.get_resource_truncation('bar_repo', 'README.md') == expected_trunc
    assert rc.get_resource_truncation('bar_repo', 'CHANGELOG.rst') is None
    assert rc.get_resource_truncation('missing_pkg', 'README.md') is None

    v3_data = cache.get_data(version=3)
    validator.validate(v3_data)
    reloaded = json.loads(json.dumps(v3_data, allow_nan=False))
    validator.validate(reloaded)

    untrunc_cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.extended())
    untrunc_cache.release_resources['bar_repo'] = {
        'version': '0.1.2-0', 'package.xml': bar_xml, 'README.md': doc_40, 'CHANGELOG.rst': None,
    }
    untrunc_rc = make_source_repo_cache(ref='deadbeef', readme=doc_40)
    untrunc_rc.add('bar_repo', 'src/bar_repo', bar_xml, 'package.xml')
    untrunc_rc.add('bar_repo', 'src/bar_repo', doc_40, 'README.md')
    untrunc_cache.source_repo_resources['bar_repo'] = untrunc_rc
    untrunc_cache.distribution_file.source_packages = untrunc_cache.get_source_packages()
    validator.validate(untrunc_cache.get_data(version=3))

    for v2 in (cache.get_legacy_data(), cache.get_legacy_data(include_source=True), cache.get_data(version=2, include_source=True)):
        assert '_truncation' not in yaml.safe_dump(v2)

    bad_maps = [
        None, 'not-a-dict',
        {'README.md': {'kept_lines': '100', 'total_lines': 185}},
        {'README.md': {'kept_lines': 0, 'total_lines': 0}},
        {'README.md': {'kept_lines': -1, 'total_lines': 10}},
        {'README.md': {'kept_lines': 5}},
        {'README.md': {'kept_lines': 5, 'total_lines': 10, 'extra': 1}},
    ]
    for bad_map in bad_maps:
        for path_fn in (
            lambda d: d['repositories']['bar_repo']['packages']['bar_repo']['release'],
            lambda d: d['repositories']['bar_repo']['packages']['bar_repo']['source'],
            lambda d: d['repositories']['bar_repo']['metadata'],
        ):
            broken = copy.deepcopy(reloaded)
            path_fn(broken)['truncation'] = bad_map
            with pytest.raises(ValidationError):
                validator.validate(broken)

    dist_offline = get_cached_distribution(index, 'foo', cache=cache, allow_lazy_load=False)
    assert dist_offline.get_release_resource('bar_repo', 'README.md', require_crawled=True, include_truncation=True) == (rel_readme, expected_trunc)
    assert dist_offline.get_release_resource('bar_repo', 'CHANGELOG.rst', require_crawled=True, include_truncation=True) == (doc_40, None)
    assert dist_offline.get_release_resource('unknown_pkg', 'README.md', include_truncation=True) == (None, None)
    assert dist_offline.get_source_resource('bar_repo', 'README.md', require_crawled=True, include_truncation=True) == (rel_readme, expected_trunc)
    assert dist_offline.get_source_resource('bar_repo', 'CHANGELOG.rst', require_crawled=True, include_truncation=True) == (doc_40, None)
    assert dist_offline.get_source_resource('unknown_pkg', 'README.md', include_truncation=True) == (None, None)

    expected_all_meta = {'stars': 12, 'readme': rel_readme, 'contributing': doc_40}
    assert dist_offline.get_source_repo_metadata('bar_repo', 'readme', require_crawled=True, include_truncation=True) == (rel_readme, expected_trunc)
    assert dist_offline.get_source_repo_metadata('bar_repo', 'contributing', require_crawled=True, include_truncation=True) == (doc_40, None)
    assert dist_offline.get_source_repo_metadata('bar_repo', require_crawled=True, include_truncation=True) == (expected_all_meta, {'readme': expected_trunc})
    assert dist_offline.get_source_repo_metadata('unknown_repo', 'readme', include_truncation=True) == (None, None)
    assert dist_offline.get_source_repo_metadata('unknown_repo', include_truncation=True) == (None, None)

    untrunc_dist = get_cached_distribution(index, 'foo', cache=untrunc_cache, allow_lazy_load=False)
    assert untrunc_dist.get_release_resource('bar_repo', 'README.md', require_crawled=True, include_truncation=True) == (doc_40, None)
    assert untrunc_dist.get_release_resource('bar_repo', 'CHANGELOG.rst', require_crawled=True, include_truncation=True) == (None, None)
    assert untrunc_dist.get_source_resource('bar_repo', 'README.md', require_crawled=True, include_truncation=True) == (doc_40, None)
    assert untrunc_dist.get_source_repo_metadata('bar_repo', 'readme', require_crawled=True, include_truncation=True) == (doc_40, None)
    assert untrunc_dist.get_source_repo_metadata('bar_repo', require_crawled=True, include_truncation=True) == ({'readme': doc_40}, None)

    with pytest.raises(ResourceNotCrawledError):
        dist_offline.get_release_resource('bar_repo', 'UNCONFIGURED.md', require_crawled=True, include_truncation=True)
    with pytest.raises(ResourceNotCrawledError):
        dist_offline.get_source_resource('bar_repo', 'UNCONFIGURED.md', require_crawled=True, include_truncation=True)
    with pytest.raises(ResourceNotCrawledError):
        dist_offline.get_source_repo_metadata('bar_repo', 'unconfigured_meta', require_crawled=True, include_truncation=True)

    # Early-return paths when version or release_repository is None
    edge_cache = DistributionCache('foo', distribution_file_data=copy.deepcopy(dist_data), config=CacheConfig.extended())
    edge_dist = get_cached_distribution(index, 'foo', cache=edge_cache, allow_lazy_load=True)
    edge_dist.repositories['baz-repo'].release_repository.version = None
    assert edge_dist.get_release_resource('baz_pkg2', 'README.md', include_truncation=True) == (None, None)
    edge_dist.repositories['baz-repo'].release_repository = None
    assert edge_dist.get_release_resource('baz_pkg2', 'README.md', include_truncation=True) == (None, None)

    # Lazy-load via Distribution with include_truncation=True
    lazy_cache = DistributionCache('foo', distribution_file_data=dist_data, config=CacheConfig.extended())

    def lazy_rel_provider(_dist, _repo, _pkg, filepath='package.xml'):
        return {'package.xml': bar_xml, 'README.md': doc_185, 'CHANGELOG.rst': doc_40}.get(filepath)

    def lazy_src_provider(_repo, filepaths=None, metadata=None):
        s_rc = make_source_repo_cache(ref='deadbeef', readme=doc_185, contributing=doc_40)
        s_rc.add('baz_pkg1', 'baz_pkg1', pkg_xml('baz_pkg1', '0.1.2', fmt=2), 'package.xml')
        s_rc.add('baz_pkg1', 'baz_pkg1', doc_185, 'README.md')
        s_rc.add('baz_pkg1', 'baz_pkg1', doc_40, 'CHANGELOG.rst')
        return s_rc

    lazy_dist = get_cached_distribution(index, 'foo', cache=lazy_cache, allow_lazy_load=True)
    lazy_dist._manifest_providers[0]._manifest_providers = [lazy_rel_provider]
    lazy_dist._source_manifest_providers[0]._source_manifest_providers = [lazy_src_provider]

    assert lazy_dist.get_release_resource('bar_repo', 'README.md', include_truncation=True) == (rel_readme, expected_trunc)
    assert lazy_dist.get_release_resource('bar_repo', 'README.md') == rel_readme
    assert lazy_dist.get_release_resource('bar_repo', 'CHANGELOG.rst', include_truncation=True) == (doc_40, None)
    assert lazy_dist.get_source_resource('baz_pkg1', 'README.md', include_truncation=True) == (rel_readme, expected_trunc)
    assert lazy_dist.get_source_resource('baz_pkg1', 'CHANGELOG.rst', include_truncation=True) == (doc_40, None)
    assert lazy_dist.get_source_repo_metadata('baz_pkg1', 'readme', include_truncation=True) == (rel_readme, expected_trunc)
    assert lazy_dist.get_source_repo_metadata('baz_pkg1', 'contributing', include_truncation=True) == (doc_40, None)
    assert lazy_dist.get_source_repo_metadata('baz-repo', include_truncation=True) == (
        {'readme': rel_readme, 'contributing': doc_40}, {'readme': expected_trunc},
    )


def test_source_repository_cache_add_validation_and_package_path_normalization():
    rc = SourceRepositoryCache.from_ref('deadbeef')
    for pkg_name in ('depthai-ros', 'pkg.v2', 'foo_bar'):
        rc.add(pkg_name, './src/' + pkg_name + '/', '<package><name>%s</name></package>' % pkg_name)
        assert rc.get_package_resources(pkg_name)['package_path'] == 'src/' + pkg_name

    for raw_path, expected in (('', ''), ('.', ''), ('./', ''), ('/', ''), (r'core\sub' + '\\', 'core/sub'), ('./src/my_pkg/', 'src/my_pkg')):
        rc.add('norm_pkg', raw_path, '<package><name>norm_pkg</name></package>')
        assert rc.get_package_resources('norm_pkg')['package_path'] == expected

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


def test_truncate_doc_idempotence_and_negative_max_length():
    # C035: blank boundary line & trailing whitespace stay strictly idempotent
    for doc, limit, exp_text, exp_meta in (
        ('# Title\n\n\nP1\nP2\n', 3, '# Title', {'kept_lines': 1, 'total_lines': 5}),
        ('Line 1   \nLine 2\n', 1, 'Line 1', {'kept_lines': 1, 'total_lines': 2}),
        ('   \n\n\nP1\nP2\n', 3, '', {'kept_lines': 0, 'total_lines': 5}),
    ):
        t1, m1 = truncate_doc_with_metadata(doc, max_length=limit)
        assert (t1, m1) == (exp_text, exp_meta)
        assert truncate_doc_with_metadata(t1, max_length=limit, existing_truncation=m1) == (t1, m1)

    # C035: negative max_length on empty/blank docs never emits schema-invalid total_lines=0
    assert truncate_doc_with_metadata('', max_length=-1) == ('', None)
    assert truncate_doc_with_metadata('   \n\t\n', max_length=-5) == ('', None)
    assert truncate_doc_with_metadata('A\nB', max_length=-1) == ('', {'kept_lines': 0, 'total_lines': 2})


@pytest.mark.parametrize('payload', [
    '<!DOCTYPE package><package/>',
    '<!DOCTYPE foo SYSTEM "http://example.com/dtd"><foo/>',
    '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><lolz>&lol2;</lolz>',
    '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><foo>&xxe;</foo>',
    '<a>' * 129 + '</a>' * 129,
    '<a>' * 1500 + '</a>' * 1500,
])
def test_sanitize_xml_rejects_dtd_entities_and_excessive_depth(payload):
    with pytest.raises(ValueError):
        sanitize_xml(payload)


def test_list_local_repo_files_blocks_symlinks_and_hidden_paths(tmp_path):
    assert {'CATKIN_IGNORE', 'AMENT_IGNORE', 'COLCON_IGNORE', '.rosindex_ignore'}.issubset(IGNORE_MARKERS)
    outside = tmp_path / 'outside_secret.txt'
    outside.write_text('TOP_SECRET=1\n')
    outside_dir = tmp_path / 'outside_dir'
    outside_dir.mkdir()
    (outside_dir / 'leak.msg').write_text('string secret\n')

    repo = tmp_path / 'repo'
    (repo / '.git').mkdir(parents=True)
    (repo / '.git' / 'config').write_text('[core]\n')
    (repo / '.env').write_text('TOKEN=abc\n')
    (repo / 'pkg' / 'msg').mkdir(parents=True)
    (repo / 'pkg' / 'package.xml').write_text(pkg_xml('pkg'))
    (repo / 'pkg' / 'msg' / 'Good.msg').write_text('int32 x\n')
    (repo / 'ignored_pkg').mkdir()
    (repo / 'ignored_pkg' / '.rosindex_ignore').write_text('')
    (repo / 'ignored_pkg' / 'sub').mkdir()
    (repo / 'ignored_pkg' / 'sub' / 'package.xml').write_text(pkg_xml('ignored'))

    os.symlink(str(outside), str(repo / 'pkg' / 'msg' / 'env.msg'))
    os.symlink(str(repo / '.git' / 'config'), str(repo / 'pkg' / 'CHANGELOG.rst'))
    os.symlink(str(repo / 'pkg' / 'msg' / 'Good.msg'), str(repo / 'pkg' / 'msg' / 'Link.msg'))
    os.symlink(str(tmp_path / 'dangling_target'), str(repo / 'pkg' / 'msg' / 'Dangling.msg'))
    os.symlink(str(outside_dir), str(repo / 'pkg' / 'linked_dir'))

    listed = list_local_repo_files(str(repo))
    assert listed == ['ignored_pkg/.rosindex_ignore', 'pkg/package.xml', 'pkg/msg/Good.msg']


def test_v2_compat_view_hydration_and_rosdep_export():
    import datetime
    dist_data, xml = _load_foo_distribution_data(), pkg_xml('bar_repo', '0.1.2', fmt=2)
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('bar_repo', 'src/bar', xml, 'package.xml')
    rc.add('bar_repo', 'src/bar', '# hi', 'README.md')
    rc._data['_truncation'] = rc.get_package_resources('bar_repo')['_truncation'] = {}
    assert rc['bar_repo'] == ('src/bar', xml) and list(rc.items()) == [('bar_repo', 'src/bar', xml)] and rc.get_data() == {'_ref': 'deadbeef', 'bar_repo': ['src/bar', xml]}
    d3 = rc.get_data(version=3)
    assert type(d3['bar_repo']) is dict and '_truncation' in rc._data and '_truncation' in rc.get_package_resources('bar_repo')
    assert all('!!python' not in yaml.dump(o, Dumper=d) for n in ('Dumper', 'SafeDumper', 'CDumper', 'CSafeDumper') if (d := getattr(yaml, n, None)) for o in (d3, rc.get_package_resources('bar_repo')))
    cache = DistributionCache('foo', distribution_file_data=dist_data)
    cache.source_repo_resources['bar_repo'] = rc
    assert cache.get_data()['version'] == 2 and 'bar_repo' in cache.get_data()['source_repo_package_xmls'] and cache.get_data(version=2, include_source=False)['source_repo_package_xmls'] == {}
    for bad_v in (1, 4):
        for fn in (cache.get_data, rc.get_data):
            with pytest.raises(ValueError): fn(version=bad_v)
    v = cache.release_package_xmls
    assert v is cache.release_package_xmls and not v
    cache.release_resources['bar_repo'] = {'package.xml': xml, 'README.md': '# hi'}
    v |= {'baz_pkg1': xml}
    cache.release_package_xmls |= {'baz_pkg2': xml}
    cache.release_package_xmls = cache.release_package_xmls
    assert v == {'bar_repo': xml, 'baz_pkg1': xml, 'baz_pkg2': xml} and cache.release_resources['bar_repo']['README.md'] == '# hi'
    assert all(pickle.loads(pickle.dumps(v, protocol=p)) == {'bar_repo': xml, 'baz_pkg1': xml, 'baz_pkg2': xml} for p in range(pickle.HIGHEST_PROTOCOL + 1))
    long_idl = '\n'.join('L%d' % i for i in range(150))
    cfg_d = CacheConfig({'source_package_resources': {'package.xml': True}}).to_dict()
    cfg_d['source_package_resources'].update({'full_idl': {'enabled': True}, 'doc_cap': {'enabled': True, 'max_lines': 50}})
    reloaded = DistributionCache('foo', data={'type': 'cache', 'version': 3, 'name': 'foo', 'generated_at': '2026-12-01T00:00:00Z', 'config': cfg_d,
        'repositories': {'bar_repo': {'metadata': {'ref': 'a' * 40}, 'packages': {'bar_repo': {'source': {'package_path': '', 'package.xml': xml, 'full_idl': long_idl}}}}}})
    assert reloaded.get_data(version=3)['config'] == cfg_d
    hit = CachedSourceManifestProvider(reloaded, None)(cache.distribution_file.repositories['bar_repo'].source_repository)
    assert hit.get_package_resources('bar_repo')['full_idl'] == long_idl and hit.get_resource_truncation('bar_repo', 'full_idl') is None
    for bad_cfg in ({'release_package_resources': {'README.md': {'max_lines': -1}}}, {'source_package_resources': {'README.md': -2}}, {'source_repo_metadata': {'readme': {'max_lines': -1}}}):
        with pytest.raises(ValueError): CacheConfig(bad_cfg)
        with pytest.raises(ValueError): CacheConfig.from_cache_data({'config': bad_cfg})
    min_src = CacheConfig.from_input(None, include_source=True)
    assert min_src.enabled_source_resources() == ['package.xml'] and not min_src.enabled_source_metadata() and not min_src['rosdep']['enabled']
    assert CacheConfig({'rosdep': {'ubuntu_fallback_release': None}})['rosdep']['ubuntu_fallback_release'] is None
    assert CacheConfig({'rosdep': {'ubuntu_fallback_release': 'jammy'}})['rosdep']['ubuntu_fallback_release'] == 'jammy'
    naive = datetime.datetime(2026, 1, 2, 3, 4, 5)
    cache.rosdep_resources = {'last_update_time': naive, 'sources': [], 'keys': {},
        'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': '2026-01-02T03:04:05'}, 'pip': {'x': {'status': 'ok', 'last_update_time': naive}}}}
    exp = json.loads(json.dumps(cache.get_data(version=3), allow_nan=False))
    load_validator().validate(exp)
    er = exp['rosdep_resources']
    assert {er['last_update_time'], er['provider_state']['apt:ubuntu:noble']['last_update_time'], er['provider_state']['pip']['x']['last_update_time']} == {'2026-01-02T03:04:05Z'}
