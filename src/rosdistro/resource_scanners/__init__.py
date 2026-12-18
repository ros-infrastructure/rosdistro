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

"""Pluggable source-tree resource scanner extensions for ``rosdistro``."""

from rosdistro.resource_scanners.base import (
    ExactPackageFileScanner,
    PatternGroup,
    PatternPackageResourceScanner,
    ResourceSpec,
    ScanPlan,
    ScannedPackage,
    SourceResourceScanner,
    TreeScanContext,
    VALID_RESOURCE_SCOPES,
    VALID_VALUE_KINDS,
)
from rosdistro.resource_scanners.interfaces import InterfaceResourceScanner
from rosdistro.resource_scanners.launch import LaunchResourceScanner, is_launch_file
from rosdistro.resource_scanners.package_docs import PackageDocResourceScanner
from rosdistro.resource_scanners.plugins import (
    PluginResourceScanner,
    discover_plugin_xml_paths,
    find_package_cmake_plugin_candidates,
)
from rosdistro.resource_scanners.registry import (
    FALLBACK_PACKAGE_FILE_SCANNER,
    PROVIDER_REPO_METADATA,
    RESOURCE_SCANNER_ENTRY_POINT_GROUP,
    ResourceRegistry,
    discover_resource_scanners,
    get_active_resource_registry_override,
    get_resource_registry,
    reset_resource_registry,
    use_resource_registry,
)
from rosdistro.resource_scanners.repo_docs import (
    ROOT_DOC_CANDIDATES,
    ROOT_DOC_FILENAME_MAP,
    RepoDocResourceScanner,
)

__all__ = (
    'ExactPackageFileScanner',
    'FALLBACK_PACKAGE_FILE_SCANNER',
    'InterfaceResourceScanner',
    'LaunchResourceScanner',
    'PROVIDER_REPO_METADATA',
    'PackageDocResourceScanner',
    'PatternGroup',
    'PatternPackageResourceScanner',
    'PluginResourceScanner',
    'RESOURCE_SCANNER_ENTRY_POINT_GROUP',
    'ROOT_DOC_CANDIDATES',
    'ROOT_DOC_FILENAME_MAP',
    'RepoDocResourceScanner',
    'ResourceRegistry',
    'ResourceSpec',
    'ScanPlan',
    'ScannedPackage',
    'SourceResourceScanner',
    'TreeScanContext',
    'VALID_RESOURCE_SCOPES',
    'VALID_VALUE_KINDS',
    'discover_plugin_xml_paths',
    'discover_resource_scanners',
    'find_package_cmake_plugin_candidates',
    'get_active_resource_registry_override',
    'get_resource_registry',
    'is_launch_file',
    'reset_resource_registry',
    'use_resource_registry',
)
