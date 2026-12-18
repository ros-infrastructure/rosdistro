import copy
import gzip
import io
import json

from jsonschema import Draft202012Validator, ValidationError
import pytest

from rosdistro import (
    CachedManifestProvider,
    CachedSourceManifestProvider,
    Distribution,
    DistributionCache,
    ResourceNotCrawledError,
    get_cached_distribution,
    get_index,
    load_cache_data,
    load_cache_yaml,
)
from rosdistro.distribution_cache import CacheConfig
from rosdistro.distribution_cache_generator import generate_distribution_caches
from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider.engine import ManifestQuery, fetch_source_cache
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.resource_scanners import (
    discover_plugin_xml_paths,
    find_package_cmake_plugin_candidates,
    get_resource_registry,
)
from rosdistro.resource_scanners.cmake_plugin_parser import (
    discover_cmake_plugin_xml_paths,
    extract_cmake_plugin_exports,
)
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url
from .helpers import (
    MemoryProvider,
    assert_all_dict_keys_str,
    init_git_repo,
    load_schema,
    load_validator,
    pkg_xml,
    sample_dist_file_data,
    src_repo,
    validate_cache_data,
    write_index_and_distros,
)


def test_plugin_definitions_config_and_no_max_lines():
    registry = get_resource_registry()
    assert not registry.resource_supports_max_lines('plugin_definitions')
    assert 'plugin_definitions' in registry.default_source_package_resources()

    minimal = CacheConfig.minimal()
    extended = CacheConfig.extended()
    assert minimal.is_source_resource_enabled('plugin_definitions') is False
    assert minimal.to_dict()['source_package_resources']['plugin_definitions'] == {'enabled': False}
    assert extended.is_source_resource_enabled('plugin_definitions') is True
    assert extended.to_dict()['source_package_resources']['plugin_definitions'] == {'enabled': True}
    assert extended.get_source_resource_max_lines('plugin_definitions') is None

    cfg = CacheConfig({
        'source_package_resources': {'plugin_definitions': {'enabled': True, 'max_lines': 15}},
    })
    assert cfg.to_dict()['source_package_resources']['plugin_definitions'] == {'enabled': True}
    assert cfg.get_source_resource_max_lines('plugin_definitions') is None


def test_plugin_definitions_schema_validation_v2_isolation_and_json_roundtrip():
    schema = load_schema()
    Draft202012Validator.check_schema(schema)
    validator = load_validator()

    cache = DistributionCache(
        'rolling',
        distribution_file_data=sample_dist_file_data(),
        config=CacheConfig.extended(),
    )
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', 'src/my_pkg', pkg_xml('my_pkg'), 'package.xml')
    rc.add(
        'my_pkg',
        'src/my_pkg',
        {r'plugins\z.xml': '<?xml version="1.0" ?><library path="z"/>', 'a.xml': None},
        'plugin_definitions',
    )
    cache.source_repo_resources['my_repo'] = rc

    assert list(rc.get_package_resources('my_pkg')['plugin_definitions'].keys()) == ['a.xml', 'plugins/z.xml']

    v3_data = cache.get_data(version=3)
    validator.validate(v3_data)
    reloaded = json.loads(json.dumps(v3_data, allow_nan=False))
    validator.validate(reloaded)
    assert_all_dict_keys_str(reloaded)

    for empty_val in ({}, None):
        variant = copy.deepcopy(reloaded)
        variant['repositories']['my_repo']['packages']['my_pkg']['source']['plugin_definitions'] = empty_val
        validator.validate(variant)

    # V2 legacy cache MUST NOT emit plugin_definitions
    v2_data = cache.get_legacy_data(include_source=True)
    assert v2_data['source_repo_package_xmls']['my_repo'] == {
        '_ref': 'deadbeef',
        'my_pkg': ['src/my_pkg', pkg_xml('my_pkg')],
    }
    assert cache.get_data(version=2, include_source=True) == v2_data

    for bad_plugin in ('str', ['a.xml'], 42, {'a.xml': 123}, {'a.xml': ['xml']}):
        broken = copy.deepcopy(reloaded)
        broken['repositories']['my_repo']['packages']['my_pkg']['source']['plugin_definitions'] = bad_plugin
        with pytest.raises(ValidationError):
            validator.validate(broken)


def test_plugin_xml_discovery_traversal_guard_prefetch_and_sanitization():
    xml_str = pkg_xml(
        'my_pkg',
        exports='\n'.join([
            '    <nav2_core plugin="${prefix}/global_planner_plugin.xml"/>',
            '    <nav2_core plugin="${prefix}/./global_planner_plugin.xml"/>',
            '    <controller_interface plugin="${prefix}/share/my_pkg/installed_plugin.xml"/>',
            '    <rviz_common plugin="plugins\\display_plugin.xml"/>',
            '    <direct_share plugin="${prefix}/share/my_pkg/in_share_tree.xml"/>',
            '    <missing_tag plugin="${prefix}/does_not_exist.xml"/>',
            '    <evil1 plugin="${prefix}/../../secret.xml"/>',
            '    <evil2 plugin="../other_pkg/secret.xml"/>',
            '    <evil3 plugin="sub/../../secret.xml"/>',
            '    <evil4 plugin="/etc/passwd"/>',
            '    <evil5 plugin="${prefix}//etc/passwd"/>',
            '    <evil6 plugin="C:/Windows/win.ini"/>',
            '    <empty_tag plugin="   "/>',
            '    <no_attr_tag>value</no_attr_tag>',
        ]),
    )
    long_plugin_xml = (
        '<?xml version="1.0"?>\n<!-- Top comment to strip -->\n<library path="my_planner">\n'
        + ''.join(
            f'  <!-- class comment {i} -->\n'
            f'  <class type="my_pkg::Planner{i}" base_class_type="nav2_core::GlobalPlanner">\n'
            f'    <description>   Planner   number   {i}   </description>\n'
            f'  </class>\n'
            for i in range(40)
        )
        + '</library>\n'
    )
    assert len(long_plugin_xml.splitlines()) > 120

    files = {
        'secret.xml': '<library path="secret"/>',
        'other_pkg/secret.xml': '<library path="other_secret"/>',
        'pkgs/my_pkg/package.xml': xml_str,
        'pkgs/my_pkg/global_planner_plugin.xml': long_plugin_xml,
        'pkgs/my_pkg/installed_plugin.xml': '<!-- comment --><library path="ctrl"><class type="A"/></library>',
        'pkgs/my_pkg/plugins/display_plugin.xml': '<library path="broken">',
        'pkgs/my_pkg/share/my_pkg/in_share_tree.xml': '<library path="share_direct"/>',
        'pkgs/no_plugins/package.xml': pkg_xml('no_plugins'),
    }
    expected_paths = [
        'global_planner_plugin.xml',
        'installed_plugin.xml',
        'plugins/display_plugin.xml',
        'share/my_pkg/in_share_tree.xml',
    ]
    assert discover_plugin_xml_paths(xml_str, 'pkgs/my_pkg', 'my_pkg', set(files)) == expected_paths

    provider = MemoryProvider(files)
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, src_repo(), filepaths=('plugin_definitions',), metadata=())

    for forbidden in ('secret.xml', 'other_pkg/secret.xml', '/etc/passwd', 'pkgs/my_pkg/does_not_exist.xml'):
        assert forbidden not in provider.read_paths
    assert any('pkgs/my_pkg/global_planner_plugin.xml' in batch for batch in provider.prefetched)

    defs = cache.get_package_resources('my_pkg')['plugin_definitions']
    assert list(defs.keys()) == expected_paths
    assert '<!--' not in defs['global_planner_plugin.xml']
    assert 'Planner number 39' in defs['global_planner_plugin.xml']
    assert 'Truncated content' not in defs['global_planner_plugin.xml']
    assert defs['installed_plugin.xml'] == '<?xml version="1.0" ?><library path="ctrl"><class type="A"/></library>'
    assert defs['plugins/display_plugin.xml'] is None
    assert defs['share/my_pkg/in_share_tree.xml'] == '<?xml version="1.0" ?><library path="share_direct"/>'
    assert cache.get_package_resources('no_plugins')['plugin_definitions'] == {}
    assert 'source:plugin_definitions' in stream.getvalue()

    # Disabled makes zero extra read_file calls
    quiet_provider = MemoryProvider({
        'pkg_a/package.xml': pkg_xml('pkg_a', exports='<x plugin="${prefix}/plugins.xml"/>'),
        'pkg_a/plugins.xml': '<library path="x"/>',
    })
    fetch_source_cache(quiet_provider, src_repo(), filepaths=(), metadata=())
    assert quiet_provider.read_paths == ['pkg_a/package.xml']

    # Non-UTF-8 and missing None return -> None; transient & rate-limit errors propagate
    err_provider = MemoryProvider(
        files={
            'pkg/package.xml': pkg_xml(
                'pkg',
                exports=(
                    '<a plugin="${prefix}/bad_utf8.xml"/>'
                    '<b plugin="${prefix}/dtd.xml"/>'
                    '<c plugin="${prefix}/gone.xml"/>'
                ),
            ),
            'pkg/bad_utf8.xml': 'x',
            'pkg/dtd.xml': '<!DOCTYPE foo [<!ENTITY x "y">]><library path="&x;"/>',
            'pkg/gone.xml': None,
        },
        read_errors={
            'pkg/bad_utf8.xml': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
        },
    )
    err_cache = fetch_source_cache(err_provider, src_repo(), filepaths=('plugin_definitions',), metadata=())
    assert err_cache.get_package_resources('pkg')['plugin_definitions'] == {
        'bad_utf8.xml': None, 'dtd.xml': None, 'gone.xml': None,
    }
    assert discover_plugin_xml_paths(
        '<!DOCTYPE package [<!ENTITY e "x">]><package><export><a plugin="${prefix}/p.xml"/></export></package>',
        'pkg', 'pkg', {'pkg/p.xml'},
    ) == []

    for err in (RuntimeError('network glitch'), HostRateLimitError('example.com', 5.0, reason='429')):
        fail_provider = MemoryProvider(
            files={
                'pkg/package.xml': pkg_xml('pkg', exports='<a plugin="${prefix}/p.xml"/>'),
                'pkg/p.xml': '<library path="p"/>',
            },
            read_errors={'pkg/p.xml': err},
        )
        with pytest.raises(type(err)):
            fetch_source_cache(fail_provider, src_repo(), filepaths=('plugin_definitions',), metadata=())

    rel_repo = ReleaseRepositorySpecification('my_repo', {
        'url': 'https://example.com/my_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })
    assert ManifestQuery.for_release(rel_repo, 'pkg', filepaths=('plugin_definitions',)).needs_tree is True


def test_ament_cmake_plugin_parser_syntax_variables_and_traversal_guard():
    cmake_root = '''
# Commented out call MUST be ignored:
# pluginlib_export_plugin_description_file(rviz_common commented_out.xml)
#[[
  Bracket comment MUST also be ignored:
  pluginlib_export_plugin_description_file(rviz_common bracket_commented.xml)
]]

macro(pluginlib_export_plugin_description_file plugin_category relative_filename)
  # Definition itself must not be treated as a call
endmacro()

project(my_robot_plugins VERSION 1.2.3)

set(BASE_PLUGIN "plugins/quoted_plugin.xml")
set(CHAINED_PLUGIN "${BASE_PLUGIN}")
set(CACHED_PLUGIN "cached_plugin.xml" CACHE STRING "desc")
set(TEMP_VAR "removed.xml")
unset(TEMP_VAR)
set(MULTI_VAL a.xml b.xml)

pluginlib_export_plugin_description_file(
  rviz_common # inline comment between args
  plugins_description.xml
)
PLUGINLIB_EXPORT_PLUGIN_DESCRIPTION_FILE(nav2_core "${PROJECT_NAME}_nav.xml")
pluginlib_export_plugin_description_file(controller_interface ${CHAINED_PLUGIN})
pluginlib_export_plugin_description_file(hardware_interface "${CACHED_PLUGIN}")
pluginlib_export_plugin_description_file(cat "${CMAKE_CURRENT_SOURCE_DIR}/current_dir.xml")
pluginlib_export_plugin_description_file(cat "${PROJECT_SOURCE_DIR}/pkg_root.xml")
pluginlib_export_plugin_description_file(cat [[bracket_arg.xml]])
pluginlib_export_plugin_description_file(cat ${TEMP_VAR})
pluginlib_export_plugin_description_file(cat ${MULTI_VAL})
pluginlib_export_plugin_description_file(cat ${UNKNOWN_VAR}/x.xml)
pluginlib_export_plugin_description_file(cat $<TARGET_FILE_DIR:foo>/gen.xml)
pluginlib_export_plugin_description_file(cat ../escape.xml)
pluginlib_export_plugin_description_file(cat sub/../../escape.xml)
pluginlib_export_plugin_description_file(cat /etc/passwd)
pluginlib_export_plugin_description_file(cat "${CMAKE_CURRENT_SOURCE_DIR}/../escape.xml")
pluginlib_export_plugin_description_file(cat "C:/secret.xml")
pluginlib_export_plugin_description_file(cat missing_from_tree.xml)
'''
    raw_exports = extract_cmake_plugin_exports(cmake_root, default_project_name='fallback_pkg')
    assert 'commented_out.xml' not in raw_exports
    assert 'bracket_commented.xml' not in raw_exports
    for expected in (
        'plugins_description.xml', 'my_robot_plugins_nav.xml',
        'plugins/quoted_plugin.xml', 'cached_plugin.xml', 'bracket_arg.xml',
    ):
        assert expected in raw_exports

    blob_set = {
        'escape.xml', 'pkgs/my_pkg/package.xml', 'pkgs/my_pkg/CMakeLists.txt',
        'pkgs/my_pkg/plugins_description.xml', 'pkgs/my_pkg/my_robot_plugins_nav.xml',
        'pkgs/my_pkg/plugins/quoted_plugin.xml', 'pkgs/my_pkg/cached_plugin.xml',
        'pkgs/my_pkg/current_dir.xml', 'pkgs/my_pkg/pkg_root.xml',
        'pkgs/my_pkg/bracket_arg.xml', 'pkgs/my_pkg/sub/CMakeLists.txt',
        'pkgs/my_pkg/sub/sub_plugin.xml',
    }
    assert discover_cmake_plugin_xml_paths(cmake_root, 'pkgs/my_pkg', 'CMakeLists.txt', 'my_pkg', blob_set) == [
        'bracket_arg.xml', 'cached_plugin.xml', 'current_dir.xml',
        'my_robot_plugins_nav.xml', 'pkg_root.xml', 'plugins/quoted_plugin.xml',
        'plugins_description.xml',
    ]

    cmake_sub = '''
pluginlib_export_plugin_description_file(nav2_core sub_plugin.xml)
pluginlib_export_plugin_description_file(nav2_core "${CMAKE_CURRENT_LIST_DIR}/sub_plugin.xml")
pluginlib_export_plugin_description_file(nav2_core "${PROJECT_SOURCE_DIR}/pkg_root.xml")
pluginlib_export_plugin_description_file(nav2_core ../pkg_root.xml)
'''
    assert discover_cmake_plugin_xml_paths(cmake_sub, 'pkgs/my_pkg', 'sub/CMakeLists.txt', 'my_pkg', blob_set) == [
        'pkg_root.xml', 'sub/sub_plugin.xml',
    ]


def test_find_package_cmake_plugin_candidates_filtering_and_boundaries():
    blob_paths = [
        'pkg_plugin/package.xml', 'pkg_plugin/CMakeLists.txt',
        'pkg_plugin/sub/CMakeLists.txt', 'pkg_plugin/plugins_description.xml',
        # Nested package must NOT leak
        'pkg_plugin/nested/package.xml', 'pkg_plugin/nested/CMakeLists.txt', 'pkg_plugin/nested/nested_plugin.xml',
        # Ignored dir must NOT leak
        'pkg_plugin/ignored/AMENT_IGNORE', 'pkg_plugin/ignored/CMakeLists.txt', 'pkg_plugin/ignored/ignored_plugin.xml',
        # Non-candidates
        'pkg_no_xml/package.xml', 'pkg_no_xml/CMakeLists.txt', 'pkg_no_xml/src/main.cpp',
        'pkg_only_launch_xml/package.xml', 'pkg_only_launch_xml/CMakeLists.txt',
        'pkg_only_launch_xml/launch/demo.launch.xml',
        'pkg_py/package.xml', 'pkg_py/plugin.xml',
    ]
    assert find_package_cmake_plugin_candidates(blob_paths) == {
        'pkg_plugin': ['CMakeLists.txt', 'sub/CMakeLists.txt'],
    }


def test_engine_ament_cmake_plugins_merge_dedup_prefetch_and_errors():
    files = {
        'secret.xml': '<library path="secret"/>',
        'rviz_like/package.xml': pkg_xml('rviz_like'),
        'rviz_like/CMakeLists.txt': (
            'project(rviz_like)\n'
            'pluginlib_export_plugin_description_file(rviz_common plugins_description.xml)\n'
            'pluginlib_export_plugin_description_file(rviz_common ../secret.xml)\n'
        ),
        'rviz_like/plugins_description.xml': (
            '<!-- rviz plugin comment -->\n'
            '<library path="rviz_like"><class type="rviz_like::Grid"/></library>\n'
        ),
        'both_pkg/package.xml': pkg_xml(
            'both_pkg',
            exports=(
                '<nav2_core plugin="${prefix}/shared.xml"/>'
                '<nav2_core plugin="${prefix}/stale_missing.xml"/>'
            ),
        ),
        'both_pkg/CMakeLists.txt': (
            'pluginlib_export_plugin_description_file(nav2_core shared.xml)\n'
            'pluginlib_export_plugin_description_file(nav2_core cmake_only.xml)\n'
        ),
        'both_pkg/sub/CMakeLists.txt': 'pluginlib_export_plugin_description_file(nav2_core nested_plugin.xml)\n',
        'both_pkg/shared.xml': '<library path="shared"/>',
        'both_pkg/cmake_only.xml': '<library path="cmake_only"/>',
        'both_pkg/sub/nested_plugin.xml': '<library path="nested"/>',
        'no_xml_pkg/package.xml': pkg_xml('no_xml_pkg'),
        'no_xml_pkg/CMakeLists.txt': 'project(no_xml_pkg)\n',
    }
    provider = MemoryProvider(files)
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, src_repo(), filepaths=('plugin_definitions',), metadata=())

    assert 'no_xml_pkg/CMakeLists.txt' not in provider.read_paths
    assert 'secret.xml' not in provider.read_paths
    assert provider.read_paths.count('both_pkg/shared.xml') == 1
    assert 'source:plugin_cmake' in stream.getvalue()
    assert 'source:plugin_definitions' in stream.getvalue()
    # Both CMakeLists.txt candidates and discovered plugin XMLs are prefetched
    assert any('rviz_like/CMakeLists.txt' in batch for batch in provider.prefetched)
    assert any('rviz_like/plugins_description.xml' in batch for batch in provider.prefetched)

    assert cache.get_package_resources('rviz_like')['plugin_definitions'] == {
        'plugins_description.xml': '<?xml version="1.0" ?><library path="rviz_like"><class type="rviz_like::Grid"/></library>',
    }
    assert cache.get_package_resources('both_pkg')['plugin_definitions'] == {
        'cmake_only.xml': '<?xml version="1.0" ?><library path="cmake_only"/>',
        'shared.xml': '<?xml version="1.0" ?><library path="shared"/>',
        'sub/nested_plugin.xml': '<?xml version="1.0" ?><library path="nested"/>',
    }
    assert cache.get_package_resources('no_xml_pkg')['plugin_definitions'] == {}

    # Disabled makes zero CMakeLists.txt reads
    quiet_provider = MemoryProvider(files)
    fetch_source_cache(quiet_provider, src_repo(), filepaths=(), metadata=())
    assert not any(p.endswith('CMakeLists.txt') for p in quiet_provider.read_paths)

    # Unreadable (non-UTF-8) CMakeLists.txt degrades gracefully; transient & rate-limit errors propagate
    bad_cmake_provider = MemoryProvider(
        files={
            'pkg_a/package.xml': pkg_xml('pkg_a', exports='<x plugin="${prefix}/from_export.xml"/>'),
            'pkg_a/CMakeLists.txt': 'x',
            'pkg_a/from_export.xml': '<library path="from_export"/>',
        },
        read_errors={'pkg_a/CMakeLists.txt': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad')},
    )
    bad_cache = fetch_source_cache(bad_cmake_provider, src_repo(), filepaths=('plugin_definitions',), metadata=())
    assert bad_cache.get_package_resources('pkg_a')['plugin_definitions'] == {
        'from_export.xml': '<?xml version="1.0" ?><library path="from_export"/>',
    }

    for err in (RuntimeError('cmake 503'), HostRateLimitError('example.com', 5.0, reason='429')):
        cmake_fail_provider = MemoryProvider(
            files={
                'pkg_a/package.xml': pkg_xml('pkg_a'),
                'pkg_a/CMakeLists.txt': 'pluginlib_export_plugin_description_file(cat p.xml)\n',
                'pkg_a/p.xml': '<library path="p"/>',
            },
            read_errors={'pkg_a/CMakeLists.txt': err},
        )
        with pytest.raises(type(err)):
            fetch_source_cache(cmake_fail_provider, src_repo(), filepaths=('plugin_definitions',), metadata=())


def test_cmake_plugin_parser_bounds_exponential_expansion_and_var_count():
    # 14-level 4x expansion bomb (>2.6 GiB unbounded) must be bounded cleanly without OOM
    lines = ['# pluginlib_export_plugin_description_file', 'set(V0 "0123456789")']
    for i in range(1, 15):
        lines.append('set(V%d "${V%d}${V%d}${V%d}${V%d}")' % (i, i - 1, i - 1, i - 1, i - 1))
    lines.append('pluginlib_export_plugin_description_file(cat "${V14}")')
    lines.append('pluginlib_export_plugin_description_file(cat safe_plugin.xml)')
    exports = extract_cmake_plugin_exports('\n'.join(lines))
    assert 'safe_plugin.xml' in exports
    assert all(len(e) <= 4096 for e in exports)

    # Variable count cap (>1024 vars) stays bounded and still resolves earlier vars
    many_vars = ['set(KEEP "good.xml")'] + ['set(K%d "v")' % i for i in range(1200)] + [
        'pluginlib_export_plugin_description_file(cat "${KEEP}")',
        'pluginlib_export_plugin_description_file(cat "${K1199}")',
    ]
    many_exports = extract_cmake_plugin_exports('\n'.join(many_vars))
    assert 'good.xml' in many_exports
    assert '${K1199}' in many_exports


def test_plugin_definitions_local_git_e2e_and_require_crawled(tmp_path, monkeypatch):
    repo_dir = init_git_repo(tmp_path / 'plugin_e2e_repo', {
        'nav_demo/package.xml': pkg_xml('nav_demo', exports='<nav2_core plugin="${prefix}/planner_plugin.xml"/>'),
        'nav_demo/planner_plugin.xml': (
            '<!-- comment -->\n<library path="nav_demo_planner"><class type="nav_demo::Planner"/></library>\n'
        ),
        'rviz_custom_plugins/package.xml': pkg_xml('rviz_custom_plugins'),
        'rviz_custom_plugins/CMakeLists.txt': (
            'cmake_minimum_required(VERSION 3.8)\n'
            'project(rviz_custom_plugins)\n'
            'pluginlib_export_plugin_description_file(rviz_common plugins_description.xml)\n'
        ),
        'rviz_custom_plugins/plugins_description.xml': (
            '<!-- custom rviz plugin -->\n'
            '<library path="rviz_custom_plugins">\n'
            '  <class type="rviz_custom_plugins::Display" base_class_type="rviz_common::Display"/>\n'
            '</library>\n'
        ),
    })
    e2e_index = write_index_and_distros(tmp_path / 'e2e', {
        'rolling': {
            'plugin_demo_repo': {'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'}},
        },
    })
    out_dir = tmp_path / 'e2e_out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    caches = generate_distribution_caches(
        e2e_index, dist_names=['rolling'], preclean=True, config='extended', output_dir=str(out_dir),
    )
    raw = load_cache_data(
        (out_dir / 'rolling-extended-cache.json.gz').read_bytes(),
        filename='rolling-extended-cache.json.gz',
    )
    validate_cache_data(raw)
    assert_all_dict_keys_str(raw)
    json.dumps(raw, allow_nan=False)

    with gzip.open(out_dir / 'rolling-cache.yaml.gz', 'rb') as f:
        legacy = load_cache_yaml(f.read().decode('utf-8'))
    assert legacy['version'] == 2
    assert 'source_repo_resources' not in legacy
    legacy_with_src = caches['rolling'].get_legacy_data(include_source=True)
    assert set(legacy_with_src['source_repo_package_xmls']['plugin_demo_repo'].keys()) == {
        '_ref', 'nav_demo', 'rviz_custom_plugins',
    }

    dist_e2e = get_cached_distribution(
        get_index(path_to_url(e2e_index)), 'rolling', cache=caches['rolling'], allow_lazy_load=False,
    )
    assert dist_e2e.get_source_resource('nav_demo', 'plugin_definitions', require_crawled=True) == {
        'planner_plugin.xml': '<?xml version="1.0" ?><library path="nav_demo_planner"><class type="nav_demo::Planner"/></library>',
    }
    assert dist_e2e.get_source_resource('rviz_custom_plugins', 'plugin_definitions', require_crawled=True) == {
        'plugins_description.xml': (
            '<?xml version="1.0" ?>'
            '<library path="rviz_custom_plugins">'
            '<class type="rviz_custom_plugins::Display" base_class_type="rviz_common::Display"/>'
            '</library>'
        ),
    }

    min_cache = DistributionCache(
        'rolling', distribution_file_data=sample_dist_file_data(), config=CacheConfig.minimal(),
    )
    min_dist = Distribution(
        min_cache.distribution_file,
        [CachedManifestProvider(min_cache, None)],
        [CachedSourceManifestProvider(min_cache, None)],
    )
    assert min_dist.get_source_resource('my_pkg', 'plugin_definitions') is None
    with pytest.raises(ResourceNotCrawledError):
        min_dist.get_source_resource('my_pkg', 'plugin_definitions', require_crawled=True)
