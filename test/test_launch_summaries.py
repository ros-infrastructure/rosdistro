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
from rosdistro.resource_scanners import get_resource_registry, is_launch_file
from rosdistro.resource_scanners.launch_parser import (
    MAX_DESCRIPTION_LENGTH,
    MAX_EXPR_LENGTH,
    parse_launch_file,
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


def test_launch_summaries_config_and_no_max_lines():
    registry = get_resource_registry()
    assert not registry.resource_supports_max_lines('launch_summaries')
    assert 'launch_summaries' in registry.default_source_package_resources()

    minimal = CacheConfig.minimal()
    extended = CacheConfig.extended()
    assert minimal.is_source_resource_enabled('launch_summaries') is False
    assert minimal.to_dict()['source_package_resources']['launch_summaries'] == {'enabled': False}
    assert extended.is_source_resource_enabled('launch_summaries') is True
    assert extended.to_dict()['source_package_resources']['launch_summaries'] == {'enabled': True}
    assert extended.get_source_resource_max_lines('launch_summaries') is None

    cfg = CacheConfig({'source_package_resources': {'launch_summaries': 20}})
    assert cfg.to_dict()['source_package_resources']['launch_summaries'] == {'enabled': True}
    assert cfg.get_source_resource_max_lines('launch_summaries') is None


def test_launch_summaries_schema_validation_rejections_v2_isolation_and_json_roundtrip():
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
    rc.add('my_pkg', 'src/my_pkg', ['launch/nav.launch.py'], 'launch_files')
    rc.add(
        'my_pkg',
        'src/my_pkg',
        {
            r'launch\nav.launch.py': {
                'format': 'python',
                'description': 'Launch navigation',
                'args': [
                    {
                        'name': 'use_sim_time',
                        'default': 'false',
                        'description': 'Use Gazebo clock',
                        'choices': ['true', 'false'],
                    },
                    {'name': 'params_file', 'default': None, 'description': None},
                ],
                'nodes': [{
                    'package': 'nav2_planner',
                    'executable': 'planner_server',
                    'plugin': None,
                    'name': 'planner_server',
                }],
                'includes': ['$(find-pkg-share nav2_bringup)/launch/loc.launch.py'],
            },
        },
        'launch_summaries',
    )
    cache.source_repo_resources['my_repo'] = rc

    assert list(rc.get_package_resources('my_pkg')['launch_summaries'].keys()) == ['launch/nav.launch.py']

    v3_data = cache.get_data(version=3)
    validator.validate(v3_data)
    reloaded = json.loads(json.dumps(v3_data, allow_nan=False))
    validator.validate(reloaded)
    assert_all_dict_keys_str(reloaded)

    for empty_val in ({}, None):
        variant = copy.deepcopy(reloaded)
        variant['repositories']['my_repo']['packages']['my_pkg']['source']['launch_summaries'] = empty_val
        validator.validate(variant)

    # V2 legacy cache MUST NOT emit launch_summaries
    v2_data = cache.get_legacy_data(include_source=True)
    assert v2_data['source_repo_package_xmls']['my_repo'] == {
        '_ref': 'deadbeef',
        'my_pkg': ['src/my_pkg', pkg_xml('my_pkg')],
    }
    assert cache.get_data(version=2, include_source=True) == v2_data

    bad_summaries = [
        'not-a-dict',
        ['launch/a.py'],
        {'launch/a.py': None},
        {'launch/a.py': {'format': 'bash', 'args': [], 'nodes': [], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'nodes': [], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [], 'nodes': [], 'includes': [], 'extra': 1}},
        {'launch/a.py': {'format': 'python', 'args': [{'default': '1'}], 'nodes': [], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [{'name': 'a', 'default': False}], 'nodes': [], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [{'name': 'a', 'choices': [1, 2]}], 'nodes': [], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [{'name': 'a', 'unknown': 'x'}], 'nodes': [], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [], 'nodes': [{'package': 123}], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [], 'nodes': [{'extra': 'x'}], 'includes': []}},
        {'launch/a.py': {'format': 'python', 'args': [], 'nodes': [], 'includes': [123]}},
    ]
    for bad_summary in bad_summaries:
        broken = copy.deepcopy(reloaded)
        broken['repositories']['my_repo']['packages']['my_pkg']['source']['launch_summaries'] = bad_summary
        with pytest.raises(ValidationError):
            validator.validate(broken)


def test_parse_python_launch_file_comprehensive_and_never_executes(tmp_path):
    sentinel = tmp_path / 'should_never_be_created.txt'
    py_content = f'''#!/usr/bin/env python3
"""Bring up the navigation stack with planner and controller servers."""

import os
from launch import LaunchDescription
import launch.actions
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource, AnyLaunchDescriptionSource
from launch.substitutions import PathJoinSubstitution
from launch_ros.actions import Node, LifecycleNode
import launch_ros.descriptions
from launch_ros.substitutions import FindPackageShare

# Side-effect code that MUST NEVER execute during static parsing!
open({str(sentinel)!r}, 'w').write('EXECUTED')
raise SystemExit(99)


def generate_launch_description():
    dynamic_arg_name = 'not_static'
    loc_src = PythonLaunchDescriptionSource(
        PathJoinSubstitution([FindPackageShare('nav2_bringup'), 'launch', 'localization_launch.py'])
    )
    return LaunchDescription([
        DeclareLaunchArgument(
            'use_sim_time',
            default_value='false',
            description='Use simulation ' 'clock if true',
            choices=['true', 'false'],
        ),
        launch.actions.DeclareLaunchArgument(
            name='params_file',
            default_value=PathJoinSubstitution([
                FindPackageShare('nav2_bringup'),
                'params',
                'nav2_params.yaml',
            ]),
            description='Full path to parameter YAML',
        ),
        DeclareLaunchArgument('empty_default', default_value=''),
        DeclareLaunchArgument('required_arg'),
        DeclareLaunchArgument('bool_num_arg', default_value=False, choices=(1, 2, True)),
        DeclareLaunchArgument('dyn_choices', choices=[dynamic_arg_name, 'a']),
        DeclareLaunchArgument(dynamic_arg_name, default_value='ignored'),
        Node(package='nav2_planner', executable='planner_server', name='planner_server'),
        LifecycleNode(package='nav2_controller', executable='controller_server', name=dynamic_arg_name),
        launch_ros.descriptions.ComposableNode(
            package='nav2_bt_navigator',
            plugin='nav2_bt_navigator::BtNavigator',
            name='bt_navigator',
        ),
        Node(**{{}}),
        IncludeLaunchDescription(loc_src),
        IncludeLaunchDescription(AnyLaunchDescriptionSource('/opt/ros/share/pkg/launch/extra.launch.xml')),
        PythonLaunchDescriptionSource('standalone_source.launch.py'),
    ])
'''
    summary = parse_launch_file('launch/navigation_launch.py', py_content)
    assert not sentinel.exists()
    assert summary['format'] == 'python'
    assert summary['description'] == 'Bring up the navigation stack with planner and controller servers.'

    args_by_name = {a['name']: a for a in summary['args']}
    assert [a['name'] for a in summary['args']] == sorted(args_by_name.keys())
    assert 'not_static' not in args_by_name
    assert args_by_name['use_sim_time'] == {
        'name': 'use_sim_time', 'default': 'false',
        'description': 'Use simulation clock if true', 'choices': ['true', 'false'],
    }
    assert args_by_name['params_file'] == {
        'name': 'params_file',
        'default': "PathJoinSubstitution([FindPackageShare('nav2_bringup'), 'params', 'nav2_params.yaml'])",
        'description': 'Full path to parameter YAML',
    }
    assert args_by_name['empty_default'] == {'name': 'empty_default', 'default': '', 'description': None}
    assert args_by_name['required_arg'] == {'name': 'required_arg', 'default': None, 'description': None}
    assert args_by_name['bool_num_arg'] == {
        'name': 'bool_num_arg', 'default': 'false', 'description': None, 'choices': ['1', '2', 'true'],
    }
    assert 'choices' not in args_by_name['dyn_choices']

    assert summary['nodes'] == [
        {'package': 'nav2_bt_navigator', 'executable': None, 'plugin': 'nav2_bt_navigator::BtNavigator', 'name': 'bt_navigator'},
        {'package': 'nav2_controller', 'executable': 'controller_server', 'plugin': None, 'name': None},
        {'package': 'nav2_planner', 'executable': 'planner_server', 'plugin': None, 'name': 'planner_server'},
    ]
    assert summary['includes'] == [
        '/opt/ros/share/pkg/launch/extra.launch.xml',
        "PathJoinSubstitution([FindPackageShare('nav2_bringup'), 'launch', 'localization_launch.py'])",
        'standalone_source.launch.py',
    ]

    comment_only_py = (
        '#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n'
        '# Copyright 2026 Open Robotics\n# Licensed under the Apache License, Version 2.0\n\n'
        '# Starts the sensor driver pipeline.\n# Supports simulated and live hardware.\n'
        'from launch import LaunchDescription\n'
    )
    assert parse_launch_file('launch/sensors.launch.py', comment_only_py)['description'] == (
        'Starts the sensor driver pipeline.\nSupports simulated and live hardware.'
    )
    assert parse_launch_file(
        'launch/lic.launch.py', '# Copyright 2026 Example Corp.\n# All rights reserved.\nx = 1\n'
    )['description'] is None
    # Non-launch Python module without generate_launch_description or launch calls returns None
    assert parse_launch_file('launch/helper.py', 'def helper():\n    return 42\n') is None
    assert parse_launch_file(
        'launch/empty_launch.py', 'def generate_launch_description():\n    pass\n'
    )['format'] == 'python'

    long_summary = parse_launch_file(
        'launch/long.py',
        f'"""{"D" * 700}"""\nDeclareLaunchArgument("long_arg", default_value="{"x" * 300}")\n',
    )
    assert len(long_summary['description']) <= MAX_DESCRIPTION_LENGTH and long_summary['description'].endswith('...')
    assert len(long_summary['args'][0]['default']) <= MAX_EXPR_LENGTH and long_summary['args'][0]['default'].endswith('...')

    assert parse_launch_file('launch/broken.launch.py', 'def broken(:\n    pass\n') is None
    assert parse_launch_file('launch/nullbyte.py', 'x = "\x00"') is None


def test_parse_xml_launch_files_ros1_and_ros2():
    ros2_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<!-- Copyright 2026 Example Org. Licensed under the Apache License, Version 2.0 -->
<!-- Start ROS 2 perception pipeline with composable camera node. -->
<launch>
  <arg name="use_sim_time" default="false" description="Use sim clock"/>
  <arg name="camera_ns" value="front_cam"/>
  <arg name="empty_arg" default=""/>
  <arg name="required_arg"/>
  <group>
    <node pkg="image_proc" exec="rectify_node" name="rectifier"/>
    <node_container pkg="rclcpp_components" exec="component_container" name="cam_container">
      <composable_node pkg="usb_cam" plugin="usb_cam::UsbCamNode" name="usb_cam"/>
    </node_container>
  </group>
  <include file="$(find-pkg-share other_pkg)/launch/sub.launch.xml">
    <arg name="child_only_arg" value="should_not_appear"/>
  </include>
</launch>
'''
    s2 = parse_launch_file('launch/perception.launch.xml', ros2_xml)
    assert s2['format'] == 'xml'
    assert s2['description'] == 'Start ROS 2 perception pipeline with composable camera node.'
    assert s2['args'] == [
        {'name': 'camera_ns', 'default': 'front_cam', 'description': None},
        {'name': 'empty_arg', 'default': '', 'description': None},
        {'name': 'required_arg', 'default': None, 'description': None},
        {'name': 'use_sim_time', 'default': 'false', 'description': 'Use sim clock'},
    ]
    assert s2['nodes'] == [
        {'package': 'image_proc', 'executable': 'rectify_node', 'plugin': None, 'name': 'rectifier'},
        {'package': 'usb_cam', 'executable': None, 'plugin': 'usb_cam::UsbCamNode', 'name': 'usb_cam'},
    ]
    assert s2['includes'] == ['$(find-pkg-share other_pkg)/launch/sub.launch.xml']

    ros1_xml = '''<!-- Legacy ROS 1 navigation bringup -->
<launch>
  <arg name="map_file" default="$(find my_pkg)/maps/map.yaml" doc="Path to map YAML"/>
  <arg name="fixed_val" value="42" doc="Constant value"/>
  <node pkg="map_server" type="map_server" name="map_server"/>
  <include file="$(find my_pkg)/launch/amcl.launch"/>
</launch>
'''
    s1 = parse_launch_file('launch/move_base.launch', ros1_xml)
    assert s1['format'] == 'xml'
    assert s1['description'] == 'Legacy ROS 1 navigation bringup'
    assert s1['args'] == [
        {'name': 'fixed_val', 'default': '42', 'description': 'Constant value'},
        {'name': 'map_file', 'default': '$(find my_pkg)/maps/map.yaml', 'description': 'Path to map YAML'},
    ]
    assert s1['nodes'] == [{'package': 'map_server', 'executable': 'map_server', 'plugin': None, 'name': 'map_server'}]
    assert s1['includes'] == ['$(find my_pkg)/launch/amcl.launch']
    assert parse_launch_file('launch/bad.launch.xml', '<launch><node></launch>') is None
    assert parse_launch_file('launch/not_launch.xml', '<robot name="arm"/>') is None
    assert parse_launch_file(
        'launch/dtd.launch.xml', '<!DOCTYPE launch [<!ENTITY e "x">]><launch><arg name="&e;"/></launch>'
    ) is None
    assert parse_launch_file('launch/deep.launch.xml', '<launch>' + '<group>' * 130 + '</group>' * 130 + '</launch>') is None


def test_parse_yaml_launch_files():
    yaml_content = '''# Copyright 2026 Open Robotics. All rights reserved.

# Bring up YAML-defined robot controller stack.
launch:
  - arg:
      name: use_sim_time
      default: false
      description: Use simulation clock
      choices: [true, false]
  - arg:
      name: rate_hz
      default: 50
  - arg:
      name: release_date
      default: 2026-01-15
  - arg:
      name: required_arg
  - node:
      pkg: demo_nodes_cpp
      exec: talker
      name: my_talker
  - node_container:
      pkg: rclcpp_components
      exec: component_container
      name: my_container
      composable_node:
        - pkg: composition
          plugin: composition::Listener
          name: listener
  - group:
      children:
        - include:
            file: $(find-pkg-share demo_nodes_cpp)/launch/topics/talker_listener_launch.yaml
'''
    sy = parse_launch_file('launch/bringup.launch.yaml', yaml_content)
    assert sy['format'] == 'yaml'
    assert sy['description'] == 'Bring up YAML-defined robot controller stack.'
    assert sy['args'] == [
        {'name': 'rate_hz', 'default': '50', 'description': None},
        {'name': 'release_date', 'default': '2026-01-15', 'description': None},
        {'name': 'required_arg', 'default': None, 'description': None},
        {'name': 'use_sim_time', 'default': 'false', 'description': 'Use simulation clock', 'choices': ['true', 'false']},
    ]
    assert sy['nodes'] == [
        {'package': 'composition', 'executable': None, 'plugin': 'composition::Listener', 'name': 'listener'},
        {'package': 'demo_nodes_cpp', 'executable': 'talker', 'plugin': None, 'name': 'my_talker'},
    ]
    assert sy['includes'] == ['$(find-pkg-share demo_nodes_cpp)/launch/topics/talker_listener_launch.yaml']
    assert_all_dict_keys_str(sy)
    json.dumps(sy, allow_nan=False)

    # Non-launch parameter YAML returns None; valid empty launch list succeeds
    assert parse_launch_file('launch/params.yml', 'my_node:\n  ros__parameters:\n    gain: 1.5\n') is None
    assert parse_launch_file('launch/empty.launch.yaml', 'launch: []\n') == {
        'format': 'yaml', 'description': None, 'args': [], 'nodes': [], 'includes': [],
    }
    assert parse_launch_file('launch/broken.yaml', 'launch:\n  - [unclosed\n') is None
    assert parse_launch_file('launch/readme.txt', 'hello') is None
    assert parse_launch_file('launch/x.py', None) is None


def test_is_launch_file_filtering_and_yaml_launch_hardening():
    # Exact dir matching & exclusion of non-launch subdirs/modules (C040)
    for expected_false in (
        'launch_ros/actions/node.py',
        'launch_testing/runner.py',
        'launch_xml/parser.py',
        'launch_yaml/parser.py',
        'test/test_launch/test_node.py',
        'test/launch/helper.py',
        'tests/launch/foo.yaml',
        'launch/config/params.yaml',
        'launch/params/nav.yml',
    ):
        assert is_launch_file(expected_false) is False, expected_false
    for expected_true in (
        'launch/navigation_launch.py',
        'launch_files/robot.xml',
        'launch/topics/talker_listener_launch.yaml',
        'test/launch/integration.launch.py',
        'launch/config/demo.launch.yaml',
        'move_base.launch',
    ):
        assert is_launch_file(expected_true) is True, expected_true

    # Exponential YAML alias DAG bomb & cyclic anchors rejected cleanly (C041)
    dag_lines = ['launch:', '  - group: &g0', '      - arg: {name: x}']
    for i in range(1, 31):
        dag_lines.extend([f'  - group: &g{i}', f'      - group: *g{i - 1}', f'      - group: *g{i - 1}'])
    assert parse_launch_file('launch/bomb.launch.yaml', '\n'.join(dag_lines)) is None
    assert parse_launch_file('launch/cycle.launch.yaml', 'launch:\n  - &a\n    group: [*a]\n') is None
    assert parse_launch_file('launch/cycle_val.launch.yaml', 'launch:\n  - arg: {name: x, default: &a {k: *a}}\n') is None

    # Mixed-type keys, date keys, null keys, huge hex ints, and small valid anchors never crash (C041)
    tricky_yaml = (
        'defaults: &d\n  pkg: demo\n  exec: talker\n'
        'launch:\n'
        '  - node: *d\n'
        '  - arg:\n      name: mixed_dict\n      default: {1: a, b: 2}\n'
        '  - arg:\n      name: date_dict\n      default: {2026-01-01: a, null: b}\n'
        '  - arg:\n      name: huge_int\n      default: 0x' + 'f' * 4000 + '\n'
        '      choices: [ok, 0x' + 'f' * 4000 + ']\n'
    )
    sy = parse_launch_file('launch/tricky.launch.yaml', tricky_yaml)
    assert sy is not None
    args_by_name = {a['name']: a for a in sy['args']}
    assert args_by_name['mixed_dict']['default'] == '{"1": "a", "b": 2}'
    assert args_by_name['date_dict']['default'] == '{"2026-01-01": "a", "None": "b"}'
    assert args_by_name['huge_int']['default'] is None
    assert args_by_name['huge_int']['choices'] == ['ok']
    assert sy['nodes'] == [{'package': 'demo', 'executable': 'talker', 'plugin': None, 'name': None}]
    json.dumps(sy, allow_nan=False)


def test_engine_launch_summaries_prefetch_errors_and_release_query():
    files = {
        'pkg_a/package.xml': pkg_xml('pkg_a'),
        'pkg_a/launch/good.launch.py': '"""Good launch."""\nDeclareLaunchArgument("a", default_value="1")\n',
        'pkg_a/launch/broken.launch.py': 'def oops(:\n',
        'pkg_a/launch/bad_utf8.launch.xml': '<launch/>',
        'pkg_a/launch/missing.launch': None,
        'pkg_b/package.xml': pkg_xml('pkg_b'),
    }
    provider = MemoryProvider(
        files=files,
        read_errors={
            'pkg_a/launch/bad_utf8.launch.xml': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
        },
    )
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, src_repo(), filepaths=('launch_summaries',), metadata=())

    assert 'launch_files' not in cache.get_package_resources('pkg_a')
    assert list(cache.get_package_resources('pkg_a')['launch_summaries'].keys()) == ['launch/good.launch.py']
    assert cache.get_package_resources('pkg_a')['launch_summaries']['launch/good.launch.py']['args'] == [
        {'name': 'a', 'default': '1', 'description': None},
    ]
    assert cache.get_package_resources('pkg_b')['launch_summaries'] == {}
    assert any('pkg_a/launch/good.launch.py' in batch for batch in provider.prefetched)
    assert 'source:launch_summaries' in stream.getvalue()

    quiet_provider = MemoryProvider({
        'pkg_a/package.xml': pkg_xml('pkg_a'),
        'pkg_a/launch/good.launch.py': 'DeclareLaunchArgument("a")\n',
    })
    fetch_source_cache(quiet_provider, src_repo(), filepaths=('launch_files',), metadata=())
    assert quiet_provider.read_paths == ['pkg_a/package.xml']

    for err in (RuntimeError('timeout'), HostRateLimitError('example.com', 5.0, reason='429')):
        fail_provider = MemoryProvider(
            files={'pkg_a/package.xml': pkg_xml('pkg_a'), 'pkg_a/launch/good.launch.py': 'DeclareLaunchArgument("a")\n'},
            read_errors={'pkg_a/launch/good.launch.py': err},
        )
        with pytest.raises(type(err)):
            fetch_source_cache(fail_provider, src_repo(), filepaths=('launch_summaries',), metadata=())

    rel_repo = ReleaseRepositorySpecification('my_repo', {
        'url': 'https://example.com/my_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })
    assert ManifestQuery.for_release(rel_repo, 'pkg_a', filepaths=('launch_summaries',)).needs_tree is True


def test_launch_summaries_local_git_e2e_and_require_crawled(tmp_path, monkeypatch):
    repo_dir = init_git_repo(tmp_path / 'launch_e2e_repo', {
        'nav_demo/package.xml': pkg_xml('nav_demo'),
        'nav_demo/launch/bringup.launch.py': (
            '"""Bring up nav_demo."""\n'
            'DeclareLaunchArgument("use_sim_time", default_value="false", choices=["true", "false"])\n'
            'Node(package="nav_demo", executable="planner_node", name="planner")\n'
        ),
        'nav_demo/launch/broken.launch.py': 'def broken(:\n',
    })
    e2e_index = write_index_and_distros(tmp_path / 'e2e', {
        'rolling': {
            'nav_demo_repo': {'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'}},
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
    assert set(legacy_with_src['source_repo_package_xmls']['nav_demo_repo'].keys()) == {'_ref', 'nav_demo'}

    dist_e2e = get_cached_distribution(
        get_index(path_to_url(e2e_index)), 'rolling', cache=caches['rolling'], allow_lazy_load=False,
    )
    assert dist_e2e.get_source_resource('nav_demo', 'launch_files', require_crawled=True) == [
        'launch/bringup.launch.py',
        'launch/broken.launch.py',
    ]
    assert dist_e2e.get_source_resource('nav_demo', 'launch_summaries', require_crawled=True) == {
        'launch/bringup.launch.py': {
            'format': 'python',
            'description': 'Bring up nav_demo.',
            'args': [{
                'name': 'use_sim_time', 'default': 'false', 'description': None, 'choices': ['true', 'false'],
            }],
            'nodes': [{
                'package': 'nav_demo', 'executable': 'planner_node', 'plugin': None, 'name': 'planner',
            }],
            'includes': [],
        },
    }

    # Uncrawled minimal cache raises ResourceNotCrawledError
    min_cache = DistributionCache(
        'rolling', distribution_file_data=sample_dist_file_data(), config=CacheConfig.minimal(),
    )
    min_dist = Distribution(
        min_cache.distribution_file,
        [CachedManifestProvider(min_cache, None)],
        [CachedSourceManifestProvider(min_cache, None)],
    )
    assert min_dist.get_source_resource('my_pkg', 'launch_summaries') is None
    with pytest.raises(ResourceNotCrawledError):
        min_dist.get_source_resource('my_pkg', 'launch_summaries', require_crawled=True)
