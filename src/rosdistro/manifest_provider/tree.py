# Software License Agreement (BSD License)
#
# Copyright (c) 2013, Open Source Robotics Foundation, Inc.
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

import os
import posixpath

from catkin_pkg.packages import DEFAULT_IGNORE_MARKERS

IGNORE_MARKERS = frozenset(DEFAULT_IGNORE_MARKERS) | frozenset(('.rosindex_ignore',))


def partition_package_tree(blob_paths):
    """Analyze *blob_paths* respecting ignore markers and nested package boundaries.

    Returns ``(package_xml_paths, root_files, owned_files)`` where ``owned_files``
    maps each top-level ``package_xml_path`` to its non-ignored, non-hidden
    package-relative POSIX file paths.
    """
    normalized = [p.replace('\\', '/').strip('/') for p in blob_paths if p and p.strip('/')]
    root_files = {p for p in normalized if '/' not in p}

    # Check if repository root itself contains an ignore marker
    if IGNORE_MARKERS.intersection(root_files):
        return [], root_files, {}

    ignored_dirs = set()
    for p in normalized:
        parts = p.split('/')
        if parts[-1] in IGNORE_MARKERS and len(parts) > 1:
            ignored_dirs.add('/'.join(parts[:-1]))

    def _is_ignored(path_or_dir):
        if not ignored_dirs or not path_or_dir:
            return False
        for ig in ignored_dirs:
            if path_or_dir == ig or path_or_dir.startswith(ig + '/'):
                return True
        return False

    all_pkg_dirs_list = []
    all_pkg_dirs_set = set()
    for p in normalized:
        parts = p.split('/')
        if parts[-1] != 'package.xml':
            continue
        parent_dir = '/'.join(parts[:-1])
        if _is_ignored(parent_dir):
            continue
        if any(part.startswith('.') for part in parts[:-1]):
            continue
        if parent_dir not in all_pkg_dirs_set:
            all_pkg_dirs_list.append(parent_dir)
            all_pkg_dirs_set.add(parent_dir)

    # Filter out nested packages inside other packages (matching find_package_paths)
    def _package_xml_in_parent(pkg_dir):
        if pkg_dir == '':
            return True
        parent = pkg_dir
        while True:
            parent = posixpath.dirname(parent)
            if parent in all_pkg_dirs_set:
                return False
            if parent == '':
                return True

    package_xml_paths = [d for d in all_pkg_dirs_list if _package_xml_in_parent(d)]

    # Sort all package dirs (including nested ones) deepest-first so nested package
    # directories claim their own files and prevent them from leaking into parent packages.
    sorted_all_pkg_dirs = sorted(
        all_pkg_dirs_list,
        key=lambda d: (len(d.split('/')) if d else 0, len(d)),
        reverse=True,
    )
    owned_files = {pkg_dir: [] for pkg_dir in package_xml_paths}

    if sorted_all_pkg_dirs:
        for p in normalized:
            if _is_ignored(p):
                continue
            owning_pkg_dir = None
            rel_path = None
            for pkg_dir in sorted_all_pkg_dirs:
                if pkg_dir == '':
                    owning_pkg_dir = ''
                    rel_path = p
                    break
                if p.startswith(pkg_dir + '/'):
                    owning_pkg_dir = pkg_dir
                    rel_path = p[len(pkg_dir) + 1:]
                    break
            if owning_pkg_dir is None or owning_pkg_dir not in owned_files or not rel_path:
                continue
            if any(part.startswith('.') for part in rel_path.split('/')):
                continue
            owned_files[owning_pkg_dir].append(rel_path)

    return package_xml_paths, root_files, owned_files


def resolve_safe_repo_path(repo_root, rel_path, real_root=None):
    """Resolve *rel_path* inside *repo_root*, rejecting traversal, symlinks, and hidden paths.

    Returns the verified real file path inside *repo_root*, or ``None`` if unsafe or not a file.
    """
    if not isinstance(rel_path, str) or not rel_path or any(ord(c) < 32 or ord(c) == 127 for c in rel_path):
        return None
    norm = rel_path.replace('\\', '/')
    if norm.startswith('/') or ':' in norm.split('/', 1)[0]:
        return None
    parts = [p for p in norm.split('/') if p]
    if not parts or any(
        p in ('.', '..') or (p.startswith('.') and (i < len(parts) - 1 or p not in IGNORE_MARKERS))
        for i, p in enumerate(parts)
    ):
        return None
    root_real = os.path.realpath(repo_root) if real_root is None else real_root
    cur = repo_root
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return None
    target_real = os.path.realpath(cur)
    try:
        if os.path.commonpath((root_real, target_real)) != root_real or not os.path.isfile(target_real):
            return None
    except ValueError:
        return None
    real_parts = os.path.relpath(target_real, root_real).replace('\\', '/').split('/')
    if (
        real_parts == ['.']
        or any(p.startswith('.') for p in real_parts[:-1])
        or (real_parts[-1].startswith('.') and real_parts[-1] not in IGNORE_MARKERS)
    ):
        return None
    return target_real


def list_local_repo_files(repo_root):
    """Walk *repo_root* on disk (excluding symlinks and hidden directories like ``.git``)
    and return a list of repository-relative POSIX file paths.
    """
    real_root = os.path.realpath(repo_root)
    rel_files = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith('.') and not os.path.islink(os.path.join(root, d))
        )
        rel_dir = os.path.relpath(root, repo_root)
        rel_dir = '' if rel_dir == '.' else rel_dir.replace(os.sep, '/')
        seen_markers = False
        for fname in sorted(files):
            rel_path = f'{rel_dir}/{fname}' if rel_dir else fname
            if resolve_safe_repo_path(repo_root, rel_path, real_root=real_root) is None:
                continue
            rel_files.append(rel_path)
            seen_markers = seen_markers or (fname in IGNORE_MARKERS)
        if seen_markers:
            dirs[:] = []
    return rel_files
