# Software License Agreement (BSD License)
#
# Copyright (c) 2026, Open Source Robotics Foundation, Inc.
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
#
#  * Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
#  * Redistributions in binary form must reproduce the above
#    copyright notice, this list of conditions and the following
#    disclaimer in the documentation and/or other materials provided
#    with the distribution.
#  * Neither the name of Open Source Robotics Foundation, Inc. nor
#    the names of its contributors may be used to endorse or promote
#    products derived from this software without specific prior
#    written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS
# FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
# COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT,
# INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
# BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
# LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN
# ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""Built-in scanner for ROS launch files and statically parsed launch summaries."""

from rosdistro.resource_scanners.base import (
    PatternGroup,
    PatternPackageResourceScanner,
    ResourceSpec,
)
from rosdistro.resource_scanners.launch_parser import parse_launch_file


_LAUNCH_DIR_NAMES = frozenset(('launch', 'launch_files'))
_EXCLUDED_DIR_NAMES = frozenset(('test', 'tests', 'config', 'configs', 'param', 'params'))
_EXPLICIT_LAUNCH_SUFFIXES = ('.launch', '.launch.xml', '.launch.py', '.launch.yaml', '.launch.yml')


def is_launch_file(rel_path):
    """Return True if *rel_path* (relative to a package directory) is a launch file."""
    parts = rel_path.replace('\\', '/').strip('/').split('/')
    if not parts or not parts[-1]:
        return False
    filename = parts[-1].lower()
    if filename in ('package.xml', '__init__.py'):
        return False
    if filename.endswith(_EXPLICIT_LAUNCH_SUFFIXES):
        return True
    dir_parts = [p.lower() for p in parts[:-1]]
    if any(d in _EXCLUDED_DIR_NAMES for d in dir_parts):
        return False
    if any(d in _LAUNCH_DIR_NAMES for d in dir_parts) and filename.endswith(('.xml', '.py', '.yaml', '.yml')):
        return True
    return False


_NULLABLE_STR = {'type': ['string', 'null']}

LAUNCH_SUMMARIES_JSON_SCHEMA = {
    'type': ['object', 'null'],
    'description': 'Mapping of relative launch file paths within the package to statically parsed launch summaries',
    'additionalProperties': {
        'type': 'object',
        'properties': {
            'format': {'type': 'string', 'enum': ['python', 'xml', 'yaml']},
            'description': _NULLABLE_STR,
            'args': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'name': {'type': 'string'},
                        'default': _NULLABLE_STR,
                        'description': _NULLABLE_STR,
                        'choices': {'type': ['array', 'null'], 'items': {'type': 'string'}},
                    },
                    'required': ['name'],
                    'additionalProperties': False,
                },
            },
            'nodes': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'package': _NULLABLE_STR,
                        'executable': _NULLABLE_STR,
                        'plugin': _NULLABLE_STR,
                        'name': _NULLABLE_STR,
                    },
                    'additionalProperties': False,
                },
            },
            'includes': {'type': 'array', 'items': {'type': 'string'}},
        },
        'required': ['format', 'args', 'nodes', 'includes'],
        'additionalProperties': False,
    },
}


class LaunchResourceScanner(PatternPackageResourceScanner):
    """Scans package trees for ROS launch file paths and static launch summaries."""

    name = 'launch'
    resources = (
        ResourceSpec(
            name='launch_files',
            scope='package',
            value_kind='path_list',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=True,
            in_extended=True,
            description='Relative paths of launch files within the package',
        ),
        ResourceSpec(
            name='launch_summaries',
            scope='package',
            value_kind='path_map',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            description='Mapping of relative launch file paths within the package to statically parsed launch summaries',
            json_schema=LAUNCH_SUMMARIES_JSON_SCHEMA,
        ),
    )
    pattern_groups = (
        PatternGroup(
            matcher=is_launch_file,
            list_resource='launch_files',
            content_resource='launch_summaries',
            file_label='launch file',
            record_none_on_error=False,
            transform=parse_launch_file,
            omit_none_transformed=True,
            report_parsed_count=True,
        ),
    )
