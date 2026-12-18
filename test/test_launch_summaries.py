import json

from rosdistro.resource_scanners.launch import is_launch_file
from rosdistro.resource_scanners.launch_parser import (
    MAX_DESCRIPTION_LENGTH,
    MAX_EXPR_LENGTH,
    parse_launch_file,
)

from .helpers import assert_all_dict_keys_str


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

