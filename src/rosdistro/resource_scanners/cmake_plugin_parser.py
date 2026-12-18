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

"""Static parser for ROS 2 ``ament_cmake`` pluginlib description exports.

Extracts relative pluginlib XML file paths registered via
``pluginlib_export_plugin_description_file(<category> <relative_filename>)``
in ``CMakeLists.txt`` files without executing CMake.
"""

import posixpath
import re

from rosdistro import logger

_VAR_REF_RE = re.compile(r'\$\{([A-Za-z0-9_.-]+)\}')
_IDENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_BRACKET_OPEN_RE = re.compile(r'\[(=*)\[')
_MAX_CMAKE_VAR_LEN = 4096
_MAX_CMAKE_VARS = 1024

_PKG_ROOT_PREFIXES = (
    '${PROJECT_SOURCE_DIR}/',
    '${CMAKE_SOURCE_DIR}/',
)
_CMAKE_DIR_PREFIXES = (
    '${CMAKE_CURRENT_SOURCE_DIR}/',
    '${CMAKE_CURRENT_LIST_DIR}/',
)
_PRESERVED_DIR_VARS = frozenset((
    'PROJECT_SOURCE_DIR',
    'CMAKE_SOURCE_DIR',
    'CMAKE_CURRENT_SOURCE_DIR',
    'CMAKE_CURRENT_LIST_DIR',
))


def _read_bracket_content(text, pos):
    """If *text* at *pos* starts a CMake bracket argument ``[=[...]=]``, return
    ``(content, next_pos)``; otherwise return ``(None, pos)``.
    """
    match = _BRACKET_OPEN_RE.match(text, pos)
    if not match:
        return None, pos
    eqs = match.group(1)
    closing = ']%s]' % eqs
    start = match.end()
    end = text.find(closing, start)
    if end == -1:
        content = text[start:]
        next_pos = len(text)
    else:
        content = text[start:end]
        next_pos = end + len(closing)
    if content.startswith('\r\n'):
        content = content[2:]
    elif content.startswith('\n'):
        content = content[1:]
    return content, next_pos


def _skip_comment(text, pos):
    """Advance *pos* past a CMake line comment ``#...`` or bracket comment ``#[=[...]=]``."""
    if pos + 1 < len(text) and text[pos + 1] == '[':
        content, next_pos = _read_bracket_content(text, pos + 1)
        if content is not None:
            return next_pos
    newline = text.find('\n', pos + 1)
    return len(text) if newline == -1 else newline + 1


def _read_quoted_arg(text, pos):
    """Read a CMake double-quoted argument starting at ``"`` and return ``(value, next_pos)``."""
    out = []
    i = pos + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '\\' and i + 1 < n:
            nxt = text[i + 1]
            if nxt == '\n':
                i += 2
                continue
            if nxt == '\r' and i + 2 < n and text[i + 2] == '\n':
                i += 3
                continue
            if nxt == 'n':
                out.append('\n')
            elif nxt == 't':
                out.append('\t')
            elif nxt == 'r':
                out.append('\r')
            else:
                out.append(nxt)
            i += 2
            continue
        if ch == '"':
            return ''.join(out), i + 1
        out.append(ch)
        i += 1
    return ''.join(out), n


def _parse_cmake_commands(cmake_content):
    """Yield ``(command_name_lower, args)`` tuples from *cmake_content*."""
    text = cmake_content.replace('\r\n', '\n').replace('\r', '\n')
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]
        if ch in ' \t\n':
            i += 1
            continue
        if ch == '#':
            i = _skip_comment(text, i)
            continue
        if ch.isalpha() or ch == '_':
            cmd_start = i
            i += 1
            while i < n and (text[i].isalnum() or text[i] == '_'):
                i += 1
            cmd_name = text[cmd_start:i].lower()
            while i < n and text[i] in ' \t\n':
                i += 1
            if i < n and text[i] == '(':
                i += 1
                args = []
                depth = 1
                while i < n and depth > 0:
                    c = text[i]
                    if c in ' \t\n;':
                        i += 1
                        continue
                    if c == '#':
                        i = _skip_comment(text, i)
                        continue
                    if c == '(':
                        depth += 1
                        i += 1
                        continue
                    if c == ')':
                        depth -= 1
                        i += 1
                        continue
                    if c == '"':
                        val, i = _read_quoted_arg(text, i)
                        if depth == 1:
                            args.append(val)
                        continue
                    if c == '[':
                        val, next_i = _read_bracket_content(text, i)
                        if val is not None:
                            if depth == 1:
                                args.append(val)
                            i = next_i
                            continue
                    tok_start = i
                    while i < n and text[i] not in ' \t\n()#";':
                        if text[i] == '\\' and i + 1 < n:
                            i += 2
                            continue
                        i += 1
                    tok = text[tok_start:i]
                    if depth == 1 and tok:
                        args.append(tok)
                yield cmd_name, args
            continue
        # Skip unexpected characters safely
        i += 1


def _expand_cmake_vars(value, variables):
    """Expand static ``${VAR}`` references in *value* up to bounded depth and length."""
    if len(value) > _MAX_CMAKE_VAR_LEN:
        return None
    current = value
    for _ in range(4):
        total, pos, changed, out = 0, 0, False, []
        for match in _VAR_REF_RE.finditer(current):
            var_name = match.group(1)
            if var_name not in _PRESERVED_DIR_VARS and var_name in variables:
                rep, changed = variables[var_name], True
            else:
                rep = match.group(0)
            lit = current[pos:match.start()]
            total += len(lit) + len(rep)
            if total > _MAX_CMAKE_VAR_LEN:
                return None
            out.extend((lit, rep))
            pos = match.end()
        if not changed:
            break
        tail = current[pos:]
        if total + len(tail) > _MAX_CMAKE_VAR_LEN:
            return None
        current = ''.join(out) + tail
    return current


def extract_cmake_plugin_exports(cmake_content, default_project_name=None):
    """Extract raw plugin XML path arguments from ``pluginlib_export_plugin_description_file()``
    calls in *cmake_content*.
    """
    if not isinstance(cmake_content, str) or not cmake_content:
        return []
    if 'pluginlib_export_plugin_description_file' not in cmake_content.lower():
        return []

    variables = {}
    if default_project_name and len(default_project_name) <= _MAX_CMAKE_VAR_LEN:
        variables['PROJECT_NAME'] = default_project_name
        variables['CMAKE_PROJECT_NAME'] = default_project_name

    extracted = []
    for cmd_name, args in _parse_cmake_commands(cmake_content):
        if cmd_name == 'project' and args:
            proj = _expand_cmake_vars(args[0], variables)
            proj = proj.strip() if proj is not None else ''
            if proj and '${' not in proj:
                variables['PROJECT_NAME'] = proj
                variables.setdefault('CMAKE_PROJECT_NAME', proj)
        elif cmd_name == 'set' and args:
            var_name = args[0]
            if not _IDENT_RE.match(var_name):
                continue
            if len(args) == 1:
                variables.pop(var_name, None)
            elif len(args) == 2 or (
                len(args) == 3 and args[2].upper() == 'PARENT_SCOPE'
            ) or (
                len(args) >= 4 and args[2].upper() == 'CACHE'
            ):
                expanded = _expand_cmake_vars(args[1], variables)
                if expanded is None:
                    variables.pop(var_name, None)
                elif var_name in variables or len(variables) < _MAX_CMAKE_VARS:
                    variables[var_name] = expanded
            else:
                # Multi-value list variable: drop any previous scalar binding
                variables.pop(var_name, None)
        elif cmd_name == 'unset' and args:
            variables.pop(args[0], None)
        elif cmd_name == 'pluginlib_export_plugin_description_file' and len(args) >= 2:
            raw_path = (_expand_cmake_vars(args[1], variables) or '').strip()
            if raw_path:
                extracted.append(raw_path)

    return extracted


def resolve_cmake_plugin_xml_path(
    raw_plugin_path, package_path, cmake_rel_path, pkg_name, blob_path_set
):
    """Resolve a CMake ``pluginlib_export_plugin_description_file()`` path argument to a safe
    package-relative POSIX path inside *blob_path_set*, or return ``None``.
    """
    norm = raw_plugin_path.replace('\\', '/').strip()
    cmake_dir = posixpath.dirname(cmake_rel_path.replace('\\', '/').strip('/'))

    base_dir = cmake_dir
    rel = norm
    for prefix in _PKG_ROOT_PREFIXES:
        if norm.startswith(prefix):
            rel = norm[len(prefix):]
            base_dir = ''
            break
    else:
        for prefix in _CMAKE_DIR_PREFIXES:
            if norm.startswith(prefix):
                rel = norm[len(prefix):]
                base_dir = cmake_dir
                break

    if not rel or '${' in rel or '$<' in rel:
        return None
    if rel.startswith('/'):
        logger.debug(
            'Ignoring absolute CMake plugin path "%s" in package "%s"' % (raw_plugin_path, pkg_name)
        )
        return None
    raw_segments = rel.split('/')
    if any(seg == '..' for seg in raw_segments):
        logger.debug(
            'Rejecting CMake plugin path with parent traversal "%s" in package "%s"'
            % (raw_plugin_path, pkg_name)
        )
        return None
    if len(raw_segments[0]) >= 2 and raw_segments[0][1] == ':':
        logger.debug(
            'Rejecting drive-qualified CMake plugin path "%s" in package "%s"'
            % (raw_plugin_path, pkg_name)
        )
        return None
    clean_segments = [seg for seg in raw_segments if seg not in ('', '.')]
    if not clean_segments:
        return None

    rel_from_base = '/'.join(clean_segments)
    candidate_rel = posixpath.join(base_dir, rel_from_base) if base_dir else rel_from_base

    pkg_prefix = package_path.replace('\\', '/').strip('/')
    repo_rel = posixpath.join(pkg_prefix, candidate_rel) if pkg_prefix else candidate_rel
    if repo_rel in blob_path_set:
        return candidate_rel

    logger.debug(
        'Referenced CMake plugin XML "%s" for package "%s" was not found in repository tree'
        % (raw_plugin_path, pkg_name)
    )
    return None


def discover_cmake_plugin_xml_paths(
    cmake_content, package_path, cmake_rel_path, pkg_name, blob_path_set
):
    """Discover, validate, deduplicate, and sort package-relative pluginlib XML paths declared
    in *cmake_content* via ``pluginlib_export_plugin_description_file()``.
    """
    resolved = set()
    for raw_path in extract_cmake_plugin_exports(cmake_content, default_project_name=pkg_name):
        rel_path = resolve_cmake_plugin_xml_path(
            raw_path, package_path, cmake_rel_path, pkg_name, blob_path_set
        )
        if rel_path is not None:
            resolved.add(rel_path)
    return sorted(resolved)
