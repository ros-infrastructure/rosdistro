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

"""Built-in scanner for package-level documentation files (``CHANGELOG.rst``, ``README.md``)."""

from rosdistro.resource_scanners.base import ExactPackageFileScanner, ResourceSpec


class PackageDocResourceScanner(ExactPackageFileScanner):
    """Scans package directories for ``CHANGELOG.rst`` and ``README.md``."""

    name = 'package_docs'
    resources = (
        ResourceSpec(
            name='CHANGELOG.rst',
            scope='package',
            value_kind='text',
            supports_max_lines=True,
            needs_tree=False,
            in_default_source=True,
            in_extended=True,
            description='Contents of the CHANGELOG.rst if it is available',
        ),
        ResourceSpec(
            name='README.md',
            scope='package',
            value_kind='text',
            supports_max_lines=True,
            needs_tree=False,
            in_default_source=True,
            in_extended=True,
            description='Contents of the README.md if it is available',
        ),
    )
