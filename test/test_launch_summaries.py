from contextlib import contextmanager
import copy
import datetime
import gzip
import io
import json
import os
import pkgutil
import subprocess
import tarfile
from unittest.mock import patch
from urllib.error import HTTPError

from jsonschema import Draft202012Validator, ValidationError
import pytest
import yaml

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
from rosdistro.distribution_cache_generator import (
    generate_distribution_cache,
    generate_distribution_caches,
)
from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider.engine import (
    ManifestProvider,
    ManifestQuery,
    ManifestSession,
    fetch_source_cache,
)
from rosdistro.manifest_provider.git import git_source_manifest_provider
from rosdistro.manifest_provider.github import github_source_manifest_provider
from rosdistro.manifest_provider.gitlab import gitlab_source_manifest_provider
from rosdistro.manifest_provider.tar import tar_source_manifest_provider
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.resource_scanners import get_resource_registry
from rosdistro.resource_scanners.launch_parser import (
    MAX_DESCRIPTION_LENGTH,
    MAX_EXPR_LENGTH,
    parse_launch_file,
)
from rosdistro.source_repository_cache import SourceRepositoryCache
from rosdistro.source_repository_specification import SourceRepositorySpecification

from . import path_to_url


def _load_schema():
    return json.loads(
        pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json').decode('utf-8')
    )


def _assert_all_dict_keys_str(obj, path='$'):
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str), f'Non-str dict key {k!r} ({type(k).__name__}) at {path}'
            _assert_all_dict_keys_str(v, f'{path}.{k}')
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _assert_all_dict_keys_str(item, f'{path}[{i}]')


def _pkg_xml(name, version='1.0.0'):
    return (
        '<?xml version="1.0"?>\n'
        '<package format="3">\n'
        f'  <name>{name}</name>\n'
        f'  <version>{version}</version>\n'
        '  <description>Test package</description>\n'
        '  <maintainer email="dev@example.com">Dev</maintainer>\n'
        '  <license>BSD</license>\n'
        '</package>\n'
    )


def _src_repo(url='https://example.com/my_repo.git', repo_type='git', version='main', name='my_repo'):
    data = {'type': repo_type, 'url': url}
    if version is not None:
        data['version'] = version
    return SourceRepositorySpecification(name, data)


def _mock_http_response(body):
    raw = body.encode('utf-8') if isinstance(body, str) else body

    class _Resp(io.BytesIO):
        def getheader(self, name, default=None):
            return default

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            self.close()
            return False

    return _Resp(raw)


def _build_tar_bytes(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for rel_path, content in sorted(files.items()):
            raw = content.encode('utf-8')
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class _MemorySession(ManifestSession):
    def __init__(self, provider):
        self._provider = provider
        self.ref = provider.resolved_ref

    def list_files(self):
        return list(self._provider.files.keys())

    def prefetch_files(self, paths):
        self._provider.prefetched.append(list(paths))

    def read_file(self, path):
        self._provider.read_paths.append(path)
        if path in self._provider.file_errors:
            raise self._provider.file_errors[path]
        return self._provider.files.get(path)


class _MemoryProvider(ManifestProvider):
    name = 'memory'

    def __init__(self, files, resolved_ref='a' * 40, file_errors=None):
        self.files = dict(files)
        self.resolved_ref = resolved_ref
        self.file_errors = dict(file_errors or {})
        self.read_paths = []
        self.prefetched = []

    def accepts(self, repo):
        return True

    def open(self, query):
        return _MemorySession(self)


def _sample_dist_file_data():
    return {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://github.com/org/my_repo.git',
                    'version': 'main',
                },
            },
        },
    }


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

    cfg = CacheConfig({
        'source_package_resources': {
            'launch_summaries': 20,
        },
    })
    assert cfg.to_dict()['source_package_resources']['launch_summaries'] == {'enabled': True}
    assert cfg.get_source_resource_max_lines('launch_summaries') is None


def test_launch_summaries_schema_validation_rejections_v2_isolation_and_json_roundtrip():
    schema = _load_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    cache = DistributionCache(
        'rolling',
        distribution_file_data=_sample_dist_file_data(),
        config=CacheConfig.extended(),
    )
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', 'src/my_pkg', _pkg_xml('my_pkg'), 'package.xml')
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
                    {
                        'name': 'params_file',
                        'default': None,
                        'description': None,
                    },
                ],
                'nodes': [
                    {
                        'package': 'nav2_planner',
                        'executable': 'planner_server',
                        'plugin': None,
                        'name': 'planner_server',
                    },
                ],
                'includes': ['$(find-pkg-share nav2_bringup)/launch/loc.launch.py'],
            },
        },
        'launch_summaries',
    )
    cache.source_repo_resources['my_repo'] = rc

    assert list(rc.launch_summaries('my_pkg').keys()) == ['launch/nav.launch.py']

    v3_data = cache.get_data(version=3)
    validator.validate(v3_data)
    dumped = json.dumps(v3_data, allow_nan=False)
    reloaded = json.loads(dumped)
    validator.validate(reloaded)
    _assert_all_dict_keys_str(reloaded)

    for empty_val in ({}, None):
        variant = copy.deepcopy(reloaded)
        variant['repositories']['my_repo']['packages']['my_pkg']['source']['launch_summaries'] = empty_val
        validator.validate(variant)

    # V2 legacy cache MUST NOT emit launch_summaries
    v2_data = cache.get_legacy_data(include_source=True)
    assert v2_data['source_repo_package_xmls']['my_repo'] == {
        '_ref': 'deadbeef',
        'my_pkg': ['src/my_pkg', _pkg_xml('my_pkg')],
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
        Node(
            package='nav2_planner',
            executable='planner_server',
            name='planner_server',
        ),
        LifecycleNode(
            package='nav2_controller',
            executable='controller_server',
            name=dynamic_arg_name,
        ),
        launch_ros.descriptions.ComposableNode(
            package='nav2_bt_navigator',
            plugin='nav2_bt_navigator::BtNavigator',
            name='bt_navigator',
        ),
        Node(**{{}}),
        IncludeLaunchDescription(loc_src),
        IncludeLaunchDescription(
            AnyLaunchDescriptionSource('/opt/ros/share/pkg/launch/extra.launch.xml')
        ),
        PythonLaunchDescriptionSource('standalone_source.launch.py'),
    ])
'''
    summary = parse_launch_file('launch/navigation_launch.py', py_content)
    assert not sentinel.exists()
    assert summary is not None
    assert summary['format'] == 'python'
    assert summary['description'] == 'Bring up the navigation stack with planner and controller servers.'

    args_by_name = {a['name']: a for a in summary['args']}
    assert [a['name'] for a in summary['args']] == sorted(args_by_name.keys())
    assert 'not_static' not in args_by_name
    assert args_by_name['use_sim_time'] == {
        'name': 'use_sim_time',
        'default': 'false',
        'description': 'Use simulation clock if true',
        'choices': ['true', 'false'],
    }
    assert args_by_name['params_file'] == {
        'name': 'params_file',
        'default': "PathJoinSubstitution([FindPackageShare('nav2_bringup'), 'params', 'nav2_params.yaml'])",
        'description': 'Full path to parameter YAML',
    }
    assert args_by_name['empty_default'] == {
        'name': 'empty_default',
        'default': '',
        'description': None,
    }
    assert args_by_name['required_arg'] == {
        'name': 'required_arg',
        'default': None,
        'description': None,
    }
    assert args_by_name['bool_num_arg'] == {
        'name': 'bool_num_arg',
        'default': 'false',
        'description': None,
        'choices': ['1', '2', 'true'],
    }
    assert 'choices' not in args_by_name['dyn_choices']

    assert summary['nodes'] == [
        {
            'package': 'nav2_bt_navigator',
            'executable': None,
            'plugin': 'nav2_bt_navigator::BtNavigator',
            'name': 'bt_navigator',
        },
        {
            'package': 'nav2_controller',
            'executable': 'controller_server',
            'plugin': None,
            'name': None,
        },
        {
            'package': 'nav2_planner',
            'executable': 'planner_server',
            'plugin': None,
            'name': 'planner_server',
        },
    ]
    assert summary['includes'] == [
        '/opt/ros/share/pkg/launch/extra.launch.xml',
        "PathJoinSubstitution([FindPackageShare('nav2_bringup'), 'launch', 'localization_launch.py'])",
        'standalone_source.launch.py',
    ]

    comment_only_py = (
        '#!/usr/bin/env python3\n'
        '# -*- coding: utf-8 -*-\n'
        '# Copyright 2026 Open Robotics\n'
        '# Licensed under the Apache License, Version 2.0\n'
        '\n'
        '# Starts the sensor driver pipeline.\n'
        '# Supports simulated and live hardware.\n'
        'from launch import LaunchDescription\n'
    )
    c_summary = parse_launch_file('launch/sensors.launch.py', comment_only_py)
    assert c_summary['description'] == (
        'Starts the sensor driver pipeline.\nSupports simulated and live hardware.'
    )

    license_only_py = (
        '# Copyright 2026 Example Corp.\n'
        '# All rights reserved.\n'
        'x = 1\n'
    )
    assert parse_launch_file('launch/lic.py', license_only_py)['description'] is None

    long_py = (
        f'"""{"D" * 700}"""\n'
        f'DeclareLaunchArgument("long_arg", default_value="{"x" * 300}")\n'
    )
    long_summary = parse_launch_file('launch/long.py', long_py)
    assert len(long_summary['description']) <= MAX_DESCRIPTION_LENGTH
    assert long_summary['description'].endswith('...')
    assert len(long_summary['args'][0]['default']) <= MAX_EXPR_LENGTH
    assert long_summary['args'][0]['default'].endswith('...')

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
    assert s1['nodes'] == [
        {'package': 'map_server', 'executable': 'map_server', 'plugin': None, 'name': 'map_server'},
    ]
    assert s1['includes'] == ['$(find my_pkg)/launch/amcl.launch']

    assert parse_launch_file('launch/bad.launch.xml', '<launch><node></launch>') is None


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
        {
            'name': 'use_sim_time',
            'default': 'false',
            'description': 'Use simulation clock',
            'choices': ['true', 'false'],
        },
    ]
    assert sy['nodes'] == [
        {'package': 'composition', 'executable': None, 'plugin': 'composition::Listener', 'name': 'listener'},
        {'package': 'demo_nodes_cpp', 'executable': 'talker', 'plugin': None, 'name': 'my_talker'},
    ]
    assert sy['includes'] == [
        '$(find-pkg-share demo_nodes_cpp)/launch/topics/talker_listener_launch.yaml',
    ]
    _assert_all_dict_keys_str(sy)
    json.dumps(sy, allow_nan=False)

    param_yaml = 'my_node:\n  ros__parameters:\n    gain: 1.5\n'
    sp = parse_launch_file('launch/params.yml', param_yaml)
    assert sp == {'format': 'yaml', 'description': None, 'args': [], 'nodes': [], 'includes': []}

    assert parse_launch_file('launch/broken.yaml', 'launch:\n  - [unclosed\n') is None
    assert parse_launch_file('launch/readme.txt', 'hello') is None
    assert parse_launch_file('launch/x.py', None) is None


def test_engine_launch_summaries_reuse_tree_paths_and_omit_broken():
    files = {
        'pkg_a/package.xml': _pkg_xml('pkg_a'),
        'pkg_a/launch/good.launch.py': '"""Good launch."""\nDeclareLaunchArgument("a", default_value="1")\n',
        'pkg_a/launch/broken.launch.py': 'def oops(:\n',
        'pkg_a/launch/bad_utf8.launch.xml': '<launch/>',
        'pkg_a/launch/flaky.launch.yaml': 'launch: []\n',
        'pkg_a/launch/missing.launch': None,
        'pkg_b/package.xml': _pkg_xml('pkg_b'),
    }
    provider = _MemoryProvider(
        files=files,
        file_errors={
            'pkg_a/launch/bad_utf8.launch.xml': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
            'pkg_a/launch/flaky.launch.yaml': RuntimeError('timeout'),
        },
    )
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, _src_repo(), filepaths=('launch_summaries',), metadata=())

    assert 'launch_files' not in cache['pkg_a']
    assert list(cache.launch_summaries('pkg_a').keys()) == ['launch/good.launch.py']
    assert cache.launch_summaries('pkg_a')['launch/good.launch.py']['args'] == [
        {'name': 'a', 'default': '1', 'description': None},
    ]
    assert cache.launch_summaries('pkg_b') == {}
    assert 'source:launch_summaries' in stream.getvalue()

    quiet_provider = _MemoryProvider({
        'pkg_a/package.xml': _pkg_xml('pkg_a'),
        'pkg_a/launch/good.launch.py': 'DeclareLaunchArgument("a")\n',
    })
    fetch_source_cache(quiet_provider, _src_repo(), filepaths=('launch_files',), metadata=())
    assert quiet_provider.read_paths == ['pkg_a/package.xml']

    rl_provider = _MemoryProvider(
        files={
            'pkg_a/package.xml': _pkg_xml('pkg_a'),
            'pkg_a/launch/good.launch.py': 'DeclareLaunchArgument("a")\n',
        },
        file_errors={'pkg_a/launch/good.launch.py': HostRateLimitError('example.com', 5.0, reason='429')},
    )
    with pytest.raises(HostRateLimitError):
        fetch_source_cache(rl_provider, _src_repo(), filepaths=('launch_summaries',), metadata=())

    rel_repo = ReleaseRepositorySpecification('my_repo', {
        'url': 'https://example.com/my_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })
    assert ManifestQuery.for_release(rel_repo, 'pkg_a', filepaths=('launch_summaries',)).needs_tree is True


def test_all_four_providers_and_graphql_prefetch_populate_launch_summaries(tmp_path, monkeypatch):
    commit_sha = '1' * 40
    files = {
        'pkg_a/package.xml': _pkg_xml('pkg_a'),
        'pkg_a/launch/demo.launch.py': (
            '"""Demo launch."""\n'
            'DeclareLaunchArgument("use_sim_time", default_value="false")\n'
            'Node(package="pkg_a", executable="demo_node", name="demo")\n'
        ),
        'pkg_a/launch/legacy.launch': (
            '<launch><arg name="rate" default="10" doc="Loop rate"/></launch>\n'
        ),
        'pkg_a/launch/stack.launch.yaml': (
            'launch:\n  - include:\n      file: $(find-pkg-share pkg_a)/launch/demo.launch.py\n'
        ),
    }
    requested = ('launch_files', 'launch_summaries')

    def _assert_populated(raw_cache, stream_text):
        assert raw_cache.launch_files('pkg_a') == [
            'launch/demo.launch.py',
            'launch/legacy.launch',
            'launch/stack.launch.yaml',
        ]
        summaries = raw_cache.launch_summaries('pkg_a')
        assert list(summaries.keys()) == [
            'launch/demo.launch.py',
            'launch/legacy.launch',
            'launch/stack.launch.yaml',
        ]
        assert summaries['launch/demo.launch.py']['format'] == 'python'
        assert summaries['launch/legacy.launch']['format'] == 'xml'
        assert summaries['launch/stack.launch.yaml']['format'] == 'yaml'
        assert 'source:launch_summaries' in stream_text

    # 1. GitHub
    def gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return _mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return _mock_http_response(json.dumps({
                'sha': '2' * 40,
                'truncated': False,
                'tree': [{'path': p, 'type': 'blob'} for p in sorted(files)],
            }))
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            if rel in files:
                return _mock_http_response(files[rel])
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    gh_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=gh_stream)), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=gh_urlopen):
        gh_cache = github_source_manifest_provider(
            _src_repo('https://github.com/org/my_repo.git'),
            filepaths=requested,
            metadata=(),
        )
    _assert_populated(gh_cache, gh_stream.getvalue())

    # 2. GitLab
    def gl_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/repository/commits?' in url:
            return _mock_http_response(json.dumps([{'id': commit_sha}]))
        if '/repository/tree?' in url:
            return _mock_http_response(json.dumps([{'path': p, 'type': 'blob'} for p in sorted(files)]))
        for path, content in files.items():
            encoded = path.replace('/', '%2F')
            if f'/repository/files/{encoded}/raw?' in url:
                return _mock_http_response(content)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    gl_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=gl_stream)), \
            patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_urlopen):
        gl_cache = gitlab_source_manifest_provider(
            _src_repo('https://gitlab.com/org/my_repo.git'),
            filepaths=requested,
            metadata=(),
        )
    _assert_populated(gl_cache, gl_stream.getvalue())

    # 3. Git
    git_dir = tmp_path / 'git_repo'
    for rel_path, content in files.items():
        full = git_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content.encode('utf-8'))

    @contextmanager
    def fake_clone(_url, _ref):
        yield str(git_dir)

    class FakeGit:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def command(self, *args):
            if args == ('rev-parse', 'HEAD'):
                return {'returncode': 0, 'output': commit_sha}
            return {'returncode': 0, 'output': ''}

    git_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=git_stream)), \
            patch('rosdistro.manifest_provider.git._temp_git_clone', fake_clone), \
            patch('rosdistro.manifest_provider.git.Git', FakeGit):
        git_cache = git_source_manifest_provider(
            _src_repo('https://example.com/my_repo.git'),
            filepaths=requested,
            metadata=(),
        )
    _assert_populated(git_cache, git_stream.getvalue())

    # 4. Tar
    tar_bytes = _build_tar_bytes(files)
    tar_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=tar_stream)), \
            patch('rosdistro.manifest_provider.tar.urlopen', return_value=_mock_http_response(tar_bytes)):
        tar_cache = tar_source_manifest_provider(
            _src_repo('https://example.com/my_repo.tar.gz', repo_type='tar', version=None),
            filepaths=requested,
            metadata=(),
        )
    _assert_populated(tar_cache, tar_stream.getvalue())

    # 5. GitHub & GitLab GraphQL prefetch batching when >= 10 launch files
    launch_paths = [f'pkg_a/launch/l{i:02d}.launch.py' for i in range(11)]
    tree_paths = ['pkg_a/package.xml'] + launch_paths
    gh_gql_calls = []
    gh_raw_calls = []

    def gh_batch_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return _mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return _mock_http_response(json.dumps({
                'sha': 'c' * 40,
                'truncated': False,
                'tree': [{'path': p, 'type': 'blob'} for p in tree_paths],
            }))
        if url == 'https://api.github.com/graphql':
            gh_gql_calls.append(json.loads(req.data.decode('utf-8'))['query'])
            repo_resp = {
                f'f{i}': {'text': f'DeclareLaunchArgument("arg_{i}")\n', 'isBinary': False}
                for i in range(11)
            }
            return _mock_http_response(json.dumps({
                'data': {
                    'repository': repo_resp,
                    'rateLimit': {'remaining': 4900, 'resetAt': '2026-12-03T18:00:00Z', 'cost': 1},
                },
            }))
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            gh_raw_calls.append(rel)
            if rel == 'pkg_a/package.xml':
                return _mock_http_response(_pkg_xml('pkg_a'))
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=gh_batch_urlopen):
        gh_batched = github_source_manifest_provider(
            _src_repo('https://github.com/org/my_repo.git'),
            filepaths=('launch_summaries',),
            metadata=(),
        )
    assert len(gh_gql_calls) == 1
    assert gh_raw_calls == ['pkg_a/package.xml']
    assert len(gh_batched.launch_summaries('pkg_a')) == 11

    gl_gql_calls = []
    gl_rest_calls = []

    def gl_batch_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/repository/commits?' in url:
            return _mock_http_response(json.dumps([{'id': commit_sha}]))
        if '/repository/tree?' in url:
            return _mock_http_response(json.dumps([{'path': p, 'type': 'blob'} for p in tree_paths]))
        if url == 'https://gitlab.com/api/v4/graphql':
            payload = json.loads(req.data.decode('utf-8'))
            gl_gql_calls.append(payload)
            nodes = [
                {'path': p, 'rawTextBlob': 'DeclareLaunchArgument("x")\n', 'binary': False}
                for p in payload['variables']['paths']
            ]
            return _mock_http_response(json.dumps({
                'data': {'project': {'repository': {'blobs': {'nodes': nodes}}}},
            }))
        gl_rest_calls.append(url)
        if 'pkg_a%2Fpackage.xml/raw?' in url:
            return _mock_http_response(_pkg_xml('pkg_a'))
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.delenv('ROSDISTRO_GITLAB_GRAPHQL', raising=False)
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_batch_urlopen):
        gl_batched = gitlab_source_manifest_provider(
            _src_repo('https://gitlab.com/org/my_repo.git'),
            filepaths=('launch_summaries',),
            metadata=(),
        )
    assert len(gl_gql_calls) == 1
    assert len(gl_rest_calls) == 1
    assert len(gl_batched.launch_summaries('pkg_a')) == 11


def test_launch_summaries_warm_upgrade_neighbor_pool_and_e2e(tmp_path, monkeypatch):
    dist_file_data = _sample_dist_file_data()
    old_data = {
        'type': 'cache',
        'version': 3,
        'name': 'rolling',
        'generated_at': '2026-12-01T00:00:00Z',
        'config': {
            'release_package_resources': {'package.xml': {'enabled': True}},
            'source_package_resources': {
                'package.xml': {'enabled': True},
                'launch_files': {'enabled': True},
            },
            'source_repo_metadata': {},
        },
        'repositories': {
            'my_repo': {
                'distribution': dist_file_data['repositories']['my_repo'],
                'metadata': {'ref': 'deadbeef'},
                'packages': {
                    'my_pkg': {
                        'release': {'version': '1.0.0-1', 'package.xml': _pkg_xml('my_pkg')},
                        'source': {
                            'package_path': 'src/my_pkg',
                            'package.xml': _pkg_xml('my_pkg'),
                            'launch_files': ['launch/run.launch.py'],
                        },
                    },
                },
            },
        },
    }
    cache = DistributionCache('rolling', data=old_data)
    dist = Distribution(
        cache.distribution_file,
        [CachedManifestProvider(cache, None)],
        [CachedSourceManifestProvider(cache, None)],
    )
    assert dist.get_source_launch_summaries('my_pkg') is None
    with pytest.raises(ResourceNotCrawledError):
        dist.get_source_launch_summaries('my_pkg', require_crawled=True)

    cache.apply_config(CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'launch_files': True,
            'launch_summaries': True,
        },
    }))
    assert 'my_pkg' in cache.release_resources
    assert cache.source_repo_resources == {}

    sample_summary = {
        'format': 'python',
        'description': 'Run node',
        'args': [{'name': 'use_sim_time', 'default': 'false', 'description': None}],
        'nodes': [],
        'includes': [],
    }

    def fake_src_provider(repo, filepaths=None, metadata=None):
        assert 'launch_summaries' in filepaths
        rc = SourceRepositoryCache.from_ref('deadbeef')
        rc.add('pkg_one', 'pkg_one', _pkg_xml('pkg_one'), 'package.xml')
        rc.add('pkg_one', 'pkg_one', ['launch/run.launch.py'], 'launch_files')
        rc.add('pkg_one', 'pkg_one', {'launch/run.launch.py': copy.deepcopy(sample_summary)}, 'launch_summaries')
        return rc

    src_repo = cache.distribution_file.repositories['my_repo'].source_repository
    fetched = CachedSourceManifestProvider(cache, [fake_src_provider])(src_repo)
    assert fetched.launch_summaries('pkg_one') == {'launch/run.launch.py': sample_summary}

    # Disabling strips only launch_summaries without dropping source_repo_resources
    cache.apply_config(CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'launch_files': True,
            'launch_summaries': False,
        },
    }))
    assert 'my_repo' in cache.source_repo_resources
    assert 'launch_summaries' not in cache.source_repo_resources['my_repo']['pkg_one']
    assert cache.source_repo_resources['my_repo'].launch_files('pkg_one') == ['launch/run.launch.py']

    # Neighbor cache pool completeness & deep-copy isolation
    sha = 'd' * 40
    repos = {
        'shared_repo': {
            'source': {'type': 'git', 'url': 'https://github.com/org/shared.git', 'version': 'main'},
        },
    }
    for d in ('distro_a', 'distro_b'):
        (tmp_path / d).mkdir()
        (tmp_path / d / 'distribution.yaml').write_text(
            yaml.safe_dump({'type': 'distribution', 'version': 2, 'repositories': repos}),
            encoding='utf-8',
        )
    index_path = tmp_path / 'index.yaml'
    index_path.write_text(
        yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {
                'distro_a': {'distribution': ['distro_a/distribution.yaml']},
                'distro_b': {'distribution': ['distro_b/distribution.yaml']},
            },
        }),
        encoding='utf-8',
    )
    index = get_index(path_to_url(str(index_path)))
    cfg = CacheConfig({
        'source_package_resources': {'package.xml': True, 'launch_summaries': True},
    })
    neighbor = DistributionCache(
        'distro_a',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=cfg,
    )
    nrc = SourceRepositoryCache.from_ref(sha)
    nrc.add('shared_pkg', 'shared_pkg', _pkg_xml('shared_pkg'), 'package.xml')
    nrc.add('shared_pkg', 'shared_pkg', {'launch/a.py': copy.deepcopy(sample_summary)}, 'launch_summaries')
    nrc.set_last_update_time(datetime.datetime.now())
    neighbor.source_repo_resources['shared_repo'] = nrc

    src_calls = []

    def fake_neighbor_src(repo, filepaths=None, metadata=None):
        src_calls.append(repo.name)
        refetched = SourceRepositoryCache.from_ref(sha)
        refetched.add('shared_pkg', 'shared_pkg', _pkg_xml('shared_pkg'), 'package.xml')
        refetched.add('shared_pkg', 'shared_pkg', {}, 'launch_summaries')
        return refetched

    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_neighbor_src]):
        cache_b = generate_distribution_cache(
            index, 'distro_b', preclean=False, ignore_local=True,
            config=cfg, neighbor_caches={'distro_a': neighbor},
        )
    assert src_calls == []
    assert 'launch/a.py' in cache_b.source_repo_resources['shared_repo'].launch_summaries('shared_pkg')
    cache_b.source_repo_resources['shared_repo'].launch_summaries('shared_pkg')['launch/mut.py'] = sample_summary
    assert 'launch/mut.py' not in neighbor.source_repo_resources['shared_repo'].launch_summaries('shared_pkg')

    incomplete = copy.deepcopy(neighbor)
    del incomplete.source_repo_resources['shared_repo']['shared_pkg']['launch_summaries']
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_neighbor_src]):
        cache_b2 = generate_distribution_cache(
            index, 'distro_b', preclean=False, ignore_local=True,
            config=cfg, neighbor_caches={'distro_a': incomplete},
        )
    assert src_calls == ['shared_repo']
    assert cache_b2.source_repo_resources['shared_repo'].launch_summaries('shared_pkg') == {}

    # Local git E2E
    repo_dir = tmp_path / 'launch_e2e_repo'
    pkg_dir = repo_dir / 'nav_demo'
    (pkg_dir / 'launch').mkdir(parents=True)
    (pkg_dir / 'package.xml').write_text(_pkg_xml('nav_demo'), encoding='utf-8')
    (pkg_dir / 'launch' / 'bringup.launch.py').write_text(
        '"""Bring up nav_demo."""\n'
        'DeclareLaunchArgument("use_sim_time", default_value="false", choices=["true", "false"])\n'
        'Node(package="nav_demo", executable="planner_node", name="planner")\n',
        encoding='utf-8',
    )
    (pkg_dir / 'launch' / 'broken.launch.py').write_text('def broken(:\n', encoding='utf-8')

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

    e2e_dir = tmp_path / 'e2e'
    (e2e_dir / 'rolling').mkdir(parents=True)
    (e2e_dir / 'rolling' / 'distribution.yaml').write_text(
        yaml.safe_dump({
            'type': 'distribution',
            'version': 2,
            'repositories': {
                'nav_demo_repo': {
                    'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'},
                },
            },
        }),
        encoding='utf-8',
    )
    e2e_index = e2e_dir / 'index.yaml'
    e2e_index.write_text(
        yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {'rolling': {'distribution': ['rolling/distribution.yaml']}},
        }),
        encoding='utf-8',
    )
    out_dir = tmp_path / 'e2e_out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    caches = generate_distribution_caches(
        str(e2e_index),
        dist_names=['rolling'],
        preclean=True,
        config='extended',
        output_dir=str(out_dir),
    )
    raw = load_cache_data(
        (out_dir / 'rolling-extended-cache.json.gz').read_bytes(),
        filename='rolling-extended-cache.json.gz',
    )
    Draft202012Validator(_load_schema()).validate(raw)
    _assert_all_dict_keys_str(raw)
    json.dumps(raw, allow_nan=False)

    with gzip.open(out_dir / 'rolling-cache.yaml.gz', 'rb') as f:
        legacy = load_cache_yaml(f.read().decode('utf-8'))
    assert legacy['version'] == 2
    assert 'source_repo_resources' not in legacy
    assert legacy['source_repo_package_xmls'] == {}
    legacy_with_src = caches['rolling'].get_legacy_data(include_source=True)
    assert set(legacy_with_src['source_repo_package_xmls']['nav_demo_repo'].keys()) == {'_ref', 'nav_demo'}
    assert isinstance(legacy_with_src['source_repo_package_xmls']['nav_demo_repo']['nav_demo'], list)

    dist_e2e = get_cached_distribution(
        get_index(path_to_url(str(e2e_index))),
        'rolling',
        cache=caches['rolling'],
        allow_lazy_load=False,
    )
    assert dist_e2e.get_source_launch_files('nav_demo', require_crawled=True) == [
        'launch/bringup.launch.py',
        'launch/broken.launch.py',
    ]
    summaries = dist_e2e.get_source_launch_summaries('nav_demo', require_crawled=True)
    assert list(summaries.keys()) == ['launch/bringup.launch.py']
    assert summaries['launch/bringup.launch.py'] == {
        'format': 'python',
        'description': 'Bring up nav_demo.',
        'args': [
            {
                'name': 'use_sim_time',
                'default': 'false',
                'description': None,
                'choices': ['true', 'false'],
            },
        ],
        'nodes': [
            {
                'package': 'nav_demo',
                'executable': 'planner_node',
                'plugin': None,
                'name': 'planner',
            },
        ],
        'includes': [],
    }
