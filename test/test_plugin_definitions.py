from rosdistro.resource_scanners import find_package_cmake_plugin_candidates
from rosdistro.resource_scanners.cmake_plugin_parser import (
    discover_cmake_plugin_xml_paths,
    extract_cmake_plugin_exports,
)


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

