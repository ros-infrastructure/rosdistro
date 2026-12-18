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

"""Built-in scanner for ROS interface files and definitions (``.msg``, ``.srv``, ``.action``)."""

from rosdistro.cache_profiler import trace_operation
from rosdistro.manifest_provider.sanitize import sanitize_interface_definition
from rosdistro.resource_scanners.base import (
    PatternGroup,
    PatternPackageResourceScanner,
    ResourceSpec,
    normalize_posix_rel_path,
)


_DEFINITION_RESOURCES = frozenset(('msg_definitions', 'srv_definitions', 'action_definitions'))


def _is_msg_file(rel_path):
    return rel_path.endswith('.msg')


def _is_srv_file(rel_path):
    return rel_path.endswith('.srv')


def _is_action_file(rel_path):
    return rel_path.endswith('.action')


class InterfaceResourceScanner(PatternPackageResourceScanner):
    """Scans package trees for ROS ``.msg``, ``.srv``, and ``.action`` file paths and definitions."""

    name = 'interfaces'
    resources = (
        ResourceSpec(
            name='msg_files',
            scope='package',
            value_kind='path_list',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=True,
            in_extended=True,
            description='Relative paths of .msg files within the package',
        ),
        ResourceSpec(
            name='srv_files',
            scope='package',
            value_kind='path_list',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=True,
            in_extended=True,
            description='Relative paths of .srv files within the package',
        ),
        ResourceSpec(
            name='action_files',
            scope='package',
            value_kind='path_list',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=True,
            in_extended=True,
            description='Relative paths of .action files within the package',
        ),
        ResourceSpec(
            name='msg_definitions',
            scope='package',
            value_kind='path_map',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            description='Mapping of relative .msg file paths within the package to their full sanitized contents',
        ),
        ResourceSpec(
            name='srv_definitions',
            scope='package',
            value_kind='path_map',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            description='Mapping of relative .srv file paths within the package to their full sanitized contents',
        ),
        ResourceSpec(
            name='action_definitions',
            scope='package',
            value_kind='path_map',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            description='Mapping of relative .action file paths within the package to their full sanitized contents',
        ),
    )
    pattern_groups = (
        PatternGroup(
            matcher=_is_msg_file,
            list_resource='msg_files',
            content_resource='msg_definitions',
            file_label='interface file',
            record_none_on_error=True,
        ),
        PatternGroup(
            matcher=_is_srv_file,
            list_resource='srv_files',
            content_resource='srv_definitions',
            file_label='interface file',
            record_none_on_error=True,
        ),
        PatternGroup(
            matcher=_is_action_file,
            list_resource='action_files',
            content_resource='action_definitions',
            file_label='interface file',
            record_none_on_error=True,
        ),
    )

    def sanitize(self, resource_name, value, max_lines=None, existing_truncation=None):
        if value is None:
            return None, None
        if resource_name in _DEFINITION_RESOURCES and isinstance(value, dict):
            with trace_operation('sanitize:interface', target=resource_name):
                normalized_items = [
                    (
                        normalize_posix_rel_path(k if isinstance(k, str) else str(k)),
                        sanitize_interface_definition(v) if isinstance(v, str) else v,
                    )
                    for k, v in value.items()
                ]
                normalized_items.sort(key=lambda kv: kv[0])
                return dict(normalized_items), None
        return super(InterfaceResourceScanner, self).sanitize(
            resource_name,
            value,
            max_lines=max_lines,
            existing_truncation=existing_truncation,
        )
