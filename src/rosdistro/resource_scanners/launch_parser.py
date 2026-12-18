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

"""Static parsers for ROS 1 and ROS 2 launch files (Python, XML, and YAML).

Python launch files are inspected exclusively via :func:`ast.parse` and never
executed or imported.
"""

import ast
import datetime
import json
import re
from xml.parsers import expat

import yaml

from rosdistro.manifest_provider.sanitize import parse_xml_safe

MAX_DESCRIPTION_LENGTH = 500
MAX_EXPR_LENGTH = 200
_MAX_YAML_DEPTH = 32
_MAX_YAML_NODES = 10000
_MAX_YAML_ALIASES = 64
_MAX_YAML_STEPS = 10000
_MAX_INT_BITS = 1024

_ENCODING_COMMENT_RE = re.compile(r'^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)')
_XML_PROLOG_RE = re.compile(r'^\s*(?:<\?xml[^?]*\?>\s*)*', re.IGNORECASE)
_XML_COMMENT_RE = re.compile(r'<!--(.*?)-->\s*', re.DOTALL)

_LICENSE_MARKERS = (
    'copyright',
    'spdx-license-identifier',
    'licensed under',
    'apache license',
    'software license agreement',
    'redistribution and use in source',
    'permission is hereby granted',
    'this program is free software',
    'all rights reserved',
    'without warranties or conditions',
    'gnu general public license',
    'gnu lesser general public license',
    'bsd license',
    'mit license',
)

_NODE_CALL_NAMES = frozenset(('Node', 'LifecycleNode', 'ComposableNode'))
_LAUNCH_SOURCE_CALL_NAMES = frozenset((
    'PythonLaunchDescriptionSource',
    'AnyLaunchDescriptionSource',
    'XMLLaunchDescriptionSource',
    'YAMLLaunchDescriptionSource',
    'FrontendLaunchDescriptionSource',
))


def detect_launch_format(rel_path):
    """Return ``'python'``, ``'xml'``, or ``'yaml'`` for *rel_path*, or ``None`` if unsupported."""
    if not isinstance(rel_path, str):
        return None
    lower = rel_path.lower()
    if lower.endswith('.py'):
        return 'python'
    if lower.endswith(('.xml', '.launch')):
        return 'xml'
    if lower.endswith(('.yaml', '.yml')):
        return 'yaml'
    return None


def _is_license_boilerplate(text):
    lower = text.lower()
    return any(marker in lower for marker in _LICENSE_MARKERS)


def _truncate_text(text, max_length=MAX_DESCRIPTION_LENGTH):
    if text is None:
        return None
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    lines = [line.rstrip() for line in normalized.split('\n')]
    cleaned = '\n'.join(lines).strip()
    if not cleaned:
        return None
    if max_length is not None and len(cleaned) > max_length:
        if max_length <= 3:
            return cleaned[:max_length]
        return cleaned[:max_length - 3].rstrip() + '...'
    return cleaned


def _truncate_expr(text, max_length=MAX_EXPR_LENGTH, collapse_ws=False):
    if text is None:
        return None
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    if collapse_ws:
        normalized = ' '.join(normalized.split())
    if max_length is not None and len(normalized) > max_length:
        if max_length <= 3:
            return normalized[:max_length]
        return normalized[:max_length - 3].rstrip() + '...'
    return normalized


def _bound_json_value(val, seen, budget, depth=0):
    if depth > 8 or budget[0] <= 0:
        raise ValueError('value too complex')
    budget[0] -= 1
    if val is None or isinstance(val, (bool, str, float)):
        return val
    if isinstance(val, int):
        if val.bit_length() > _MAX_INT_BITS:
            raise ValueError('integer too large')
        return val
    if isinstance(val, (datetime.datetime, datetime.date, bytes)):
        return _scalar_to_str(val)
    if not isinstance(val, (list, tuple, dict)) or id(val) in seen:
        raise ValueError('unsupported or cyclic value')
    seen.add(id(val))
    try:
        if isinstance(val, dict):
            return {
                str(_bound_json_value(k, seen, budget, depth + 1)): _bound_json_value(v, seen, budget, depth + 1)
                for k, v in val.items()
            }
        return [_bound_json_value(v, seen, budget, depth + 1) for v in val]
    finally:
        seen.discard(id(val))


def _scalar_to_str(value, max_length=None):
    """Normalize any YAML/Python scalar value into a JSON-safe ``str`` or ``None``."""
    if value is None:
        return None
    if isinstance(value, bool):
        text = 'true' if value else 'false'
    elif isinstance(value, str):
        text = value
    elif isinstance(value, int):
        if value.bit_length() > _MAX_INT_BITS:
            return None
        text = str(value)
    elif isinstance(value, float):
        text = str(value)
    elif isinstance(value, (datetime.datetime, datetime.date)):
        text = value.isoformat()
    elif isinstance(value, bytes):
        text = value.decode('utf-8', errors='replace')
    else:
        try:
            text = json.dumps(_bound_json_value(value, set(), [64]), sort_keys=True)
        except (ValueError, TypeError, RecursionError):
            return None
    return _truncate_expr(text, max_length=max_length, collapse_ws=False)


def _nonempty_str(value, max_length=None):
    if value is None:
        return None
    text = _scalar_to_str(value, max_length=max_length)
    if text is None:
        return None
    stripped = text.strip()
    return stripped if stripped else None


def _extract_leading_hash_comment(content, skip_shebang_and_encoding=False):
    """Extract the first non-boilerplate leading ``#`` comment block before code begins."""
    lines = content.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    blocks = []
    current = []

    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if skip_shebang_and_encoding:
            if idx == 0 and stripped.startswith('#!'):
                continue
            if idx in (0, 1) and _ENCODING_COMMENT_RE.match(line):
                continue
        if not stripped:
            if current:
                blocks.append('\n'.join(current))
                current = []
            continue
        if stripped.startswith('#'):
            comment_text = stripped[1:]
            if comment_text.startswith(' '):
                comment_text = comment_text[1:]
            current.append(comment_text.rstrip())
            continue
        break

    if current:
        blocks.append('\n'.join(current))

    for block in blocks:
        cleaned = _truncate_text(block, MAX_DESCRIPTION_LENGTH)
        if cleaned and not _is_license_boilerplate(cleaned):
            return cleaned
    return None


def _extract_leading_xml_comment(content):
    """Extract the first non-boilerplate top-level XML comment block before the root element."""
    normalized = content.replace('\r\n', '\n').replace('\r', '\n')
    prolog_match = _XML_PROLOG_RE.match(normalized)
    pos = prolog_match.end() if prolog_match else 0

    while pos < len(normalized):
        match = _XML_COMMENT_RE.match(normalized, pos)
        if not match:
            break
        pos = match.end()
        cleaned = _truncate_text(match.group(1), MAX_DESCRIPTION_LENGTH)
        if cleaned and not _is_license_boilerplate(cleaned):
            return cleaned
    return None


def _finalize_summary(fmt, description, args, nodes, includes):
    dedup_args = {}
    for arg in args:
        choices = arg.get('choices')
        key = (
            arg['name'],
            arg.get('default'),
            arg.get('description'),
            tuple(choices) if choices is not None else None,
        )
        dedup_args[key] = arg
    sorted_args = sorted(
        dedup_args.values(),
        key=lambda a: (
            a['name'],
            '' if a.get('default') is None else a['default'],
            '' if a.get('description') is None else a['description'],
        ),
    )

    dedup_nodes = {}
    for node in nodes:
        key = (
            node.get('package'),
            node.get('executable'),
            node.get('plugin'),
            node.get('name'),
        )
        dedup_nodes[key] = node
    sorted_nodes = sorted(
        dedup_nodes.values(),
        key=lambda n: (
            n.get('package') or '',
            n.get('executable') or '',
            n.get('plugin') or '',
            n.get('name') or '',
        ),
    )

    sorted_includes = sorted(set(inc for inc in includes if inc))

    return {
        'format': fmt,
        'description': description,
        'args': sorted_args,
        'nodes': sorted_nodes,
        'includes': sorted_includes,
    }


def _call_name(func_node):
    if isinstance(func_node, ast.Name):
        return func_node.id
    if isinstance(func_node, ast.Attribute):
        return func_node.attr
    return None


def _extract_static_str(node):
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _extract_static_str(node.left)
        right = _extract_static_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _extract_py_expr_str(node, max_length=MAX_EXPR_LENGTH):
    if node is None:
        return None
    static_str = _extract_static_str(node)
    if static_str is not None:
        return _truncate_expr(static_str, max_length=max_length, collapse_ws=False)
    if isinstance(node, ast.Constant):
        if node.value is None:
            return None
        return _scalar_to_str(node.value, max_length=max_length)
    try:
        unparsed = ast.unparse(node)
    except Exception:
        return None
    return _truncate_expr(unparsed, max_length=max_length, collapse_ws=True)


def _extract_py_choices(node):
    if node is None:
        return None
    if isinstance(node, ast.Constant) and node.value is None:
        return None
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    values = []
    for elt in node.elts:
        static_str = _extract_static_str(elt)
        if static_str is not None:
            values.append(static_str)
        elif isinstance(elt, ast.Constant) and isinstance(elt.value, (str, int, float, bool)):
            choice_str = _scalar_to_str(elt.value)
            if choice_str is None:
                return None
            values.append(choice_str)
        else:
            return None
    if isinstance(node, ast.Set):
        values.sort()
    return values


def _kw_map(call_node):
    return {kw.arg: kw.value for kw in call_node.keywords if kw.arg is not None}


def _extract_launch_source_target(call_node):
    kws = _kw_map(call_node)
    target_node = call_node.args[0] if call_node.args else kws.get('launch_file_path')
    if target_node is None:
        return None
    expr = _extract_py_expr_str(target_node, max_length=MAX_EXPR_LENGTH)
    return expr.strip() if expr and expr.strip() else None


def _parse_python_launch(content, is_explicit_launch=False):
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return None

    has_generate_fn = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == 'generate_launch_description'
        for n in tree.body
    )

    docstring = ast.get_docstring(tree)
    description = _truncate_text(docstring, MAX_DESCRIPTION_LENGTH) if docstring else None
    if description is None:
        description = _extract_leading_hash_comment(content, skip_shebang_and_encoding=True)

    # Track simple `var = *LaunchDescriptionSource(...)` bindings so IncludeLaunchDescription(var)
    # resolves to the underlying target without double-emitting `var`.
    source_vars = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Call) and _call_name(node.value.func) in _LAUNCH_SOURCE_CALL_NAMES:
                target = _extract_launch_source_target(node.value)
                if target is not None:
                    source_vars[node.targets[0].id] = (id(node.value), target)

    args = []
    nodes = []
    includes = []
    consumed_source_calls = set()

    # First pass for IncludeLaunchDescription so wrapped *LaunchDescriptionSource calls are marked consumed.
    all_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    for call in all_calls:
        name = _call_name(call.func)
        if name == 'IncludeLaunchDescription':
            kws = _kw_map(call)
            src_node = call.args[0] if call.args else kws.get('launch_description_source')
            if isinstance(src_node, ast.Call) and _call_name(src_node.func) in _LAUNCH_SOURCE_CALL_NAMES:
                consumed_source_calls.add(id(src_node))
                target = _extract_launch_source_target(src_node)
                if target:
                    includes.append(target)
            elif isinstance(src_node, ast.Name) and src_node.id in source_vars:
                call_id, target = source_vars[src_node.id]
                consumed_source_calls.add(call_id)
                includes.append(target)
            elif src_node is not None:
                target = _extract_py_expr_str(src_node, max_length=MAX_EXPR_LENGTH)
                if target and target.strip():
                    includes.append(target.strip())

    for call in all_calls:
        name = _call_name(call.func)
        if name == 'DeclareLaunchArgument':
            kws = _kw_map(call)
            arg_name_node = call.args[0] if len(call.args) >= 1 else kws.get('name')
            arg_name = _extract_static_str(arg_name_node)
            if not arg_name:
                continue
            default_node = call.args[1] if len(call.args) >= 2 else kws.get('default_value')
            desc_node = call.args[2] if len(call.args) >= 3 else kws.get('description')
            choices_node = kws.get('choices')

            default_val = _extract_py_expr_str(default_node, max_length=MAX_EXPR_LENGTH)
            raw_desc = _extract_static_str(desc_node)
            desc_val = _truncate_text(raw_desc, MAX_DESCRIPTION_LENGTH) if raw_desc is not None else None
            choices_val = _extract_py_choices(choices_node)

            entry = {
                'name': arg_name,
                'default': default_val,
                'description': desc_val,
            }
            if choices_val is not None:
                entry['choices'] = choices_val
            args.append(entry)
        elif name in _NODE_CALL_NAMES:
            kws = _kw_map(call)
            pkg = _nonempty_str(_extract_static_str(kws.get('package')))
            exe = _nonempty_str(
                _extract_static_str(kws.get('executable'))
                or _extract_static_str(kws.get('node_executable'))
            )
            plugin = _nonempty_str(_extract_static_str(kws.get('plugin')))
            node_name = _nonempty_str(
                _extract_static_str(kws.get('name'))
                or _extract_static_str(kws.get('node_name'))
            )
            if pkg is None and exe is None and plugin is None and node_name is None:
                continue
            nodes.append({
                'package': pkg,
                'executable': exe,
                'plugin': plugin,
                'name': node_name,
            })
        elif name in _LAUNCH_SOURCE_CALL_NAMES and id(call) not in consumed_source_calls:
            target = _extract_launch_source_target(call)
            if target:
                includes.append(target)

    if not is_explicit_launch and not has_generate_fn and not (args or nodes or includes):
        return None

    return _finalize_summary('python', description, args, nodes, includes)


def _parse_xml_launch(content):
    try:
        doc = parse_xml_safe(content)
    except (expat.ExpatError, ValueError, TypeError):
        return None
    root = doc.documentElement
    if root is None or (root.localName or root.tagName) != 'launch':
        return None

    description = _extract_leading_xml_comment(content)
    args = []
    nodes = []
    includes = []

    def _walk(elem, inside_include=False):
        tag = elem.localName or elem.tagName
        attrs = dict(elem.attributes.items()) if elem.attributes else {}
        if tag == 'arg' and not inside_include:
            arg_name = _nonempty_str(attrs.get('name'))
            if arg_name:
                raw_default = attrs['default'] if 'default' in attrs else attrs.get('value')
                raw_desc = attrs['description'] if 'description' in attrs else attrs.get('doc')
                args.append({
                    'name': arg_name,
                    'default': _truncate_expr(raw_default, MAX_EXPR_LENGTH),
                    'description': _truncate_text(raw_desc, MAX_DESCRIPTION_LENGTH),
                })
        elif tag == 'node':
            pkg = _nonempty_str(attrs.get('pkg'))
            exe = _nonempty_str(attrs.get('exec')) or _nonempty_str(attrs.get('type'))
            node_name = _nonempty_str(attrs.get('name'))
            if pkg is not None or exe is not None or node_name is not None:
                nodes.append({
                    'package': pkg,
                    'executable': exe,
                    'plugin': None,
                    'name': node_name,
                })
        elif tag == 'composable_node':
            pkg = _nonempty_str(attrs.get('pkg'))
            plugin = _nonempty_str(attrs.get('plugin'))
            node_name = _nonempty_str(attrs.get('name'))
            if pkg is not None or plugin is not None or node_name is not None:
                nodes.append({
                    'package': pkg,
                    'executable': None,
                    'plugin': plugin,
                    'name': node_name,
                })
        elif tag == 'include':
            inc_file = _nonempty_str(attrs.get('file'), max_length=MAX_EXPR_LENGTH)
            if inc_file:
                includes.append(inc_file)
            inside_include = True

        for child in elem.childNodes:
            if child.nodeType == child.ELEMENT_NODE:
                _walk(child, inside_include=inside_include)

    _walk(root)
    return _finalize_summary('xml', description, args, nodes, includes)


class _BoundedSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader bounding expanded nodes and aliases and rejecting cyclic anchors."""

    def __init__(self, stream):
        super().__init__(stream)
        self._aliases = self._nodes = 0
        self._active, self._weights = set(), {}

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            anchor = self.peek_event().anchor
            if anchor in self._active:
                raise yaml.YAMLError('Recursive YAML anchor %r is not permitted' % (anchor,))
            self._aliases += 1
            self._nodes += self._weights.get(anchor, 1)
            if self._aliases > _MAX_YAML_ALIASES or self._nodes > _MAX_YAML_NODES:
                raise yaml.YAMLError('YAML alias/node limit exceeded')
            return super().compose_node(parent, index)
        self._nodes += 1
        if self._nodes > _MAX_YAML_NODES:
            raise yaml.YAMLError('YAML node limit exceeded')
        anchor, before = self.peek_event().anchor, self._nodes - 1
        if anchor is not None:
            self._active.add(anchor)
        try:
            return super().compose_node(parent, index)
        finally:
            if anchor is not None:
                self._active.discard(anchor)
                self._weights[anchor] = self._nodes - before


def _extract_yaml_composable_nodes(raw_composable, nodes):
    if isinstance(raw_composable, dict):
        items = [raw_composable]
    elif isinstance(raw_composable, list):
        items = raw_composable
    else:
        return
    for cn in items:
        if not isinstance(cn, dict):
            continue
        pkg = _nonempty_str(cn.get('pkg'))
        plugin = _nonempty_str(cn.get('plugin'))
        node_name = _nonempty_str(cn.get('name'))
        if pkg is not None or plugin is not None or node_name is not None:
            nodes.append({
                'package': pkg,
                'executable': None,
                'plugin': plugin,
                'name': node_name,
            })


def _parse_yaml_launch(content):
    try:
        data = yaml.load(content, Loader=_BoundedSafeLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('launch'), list):
        return None

    description = _extract_leading_hash_comment(content, skip_shebang_and_encoding=False)
    args = []
    nodes = []
    includes = []
    visited = set()
    steps = [0]

    def _walk_actions(actions, depth=0):
        if depth > _MAX_YAML_DEPTH or not isinstance(actions, list) or id(actions) in visited:
            return
        visited.add(id(actions))
        for item in actions:
            steps[0] += 1
            if steps[0] > _MAX_YAML_STEPS:
                return
            if not isinstance(item, dict) or id(item) in visited:
                continue
            visited.add(id(item))
            arg_cfg = item.get('arg')
            if isinstance(arg_cfg, dict):
                arg_name = _nonempty_str(arg_cfg.get('name'))
                if arg_name:
                    raw_default = arg_cfg.get('default') if 'default' in arg_cfg else arg_cfg.get('value')
                    raw_desc = arg_cfg.get('description') if 'description' in arg_cfg else arg_cfg.get('doc')
                    entry = {
                        'name': arg_name,
                        'default': _scalar_to_str(raw_default, max_length=MAX_EXPR_LENGTH),
                        'description': _truncate_text(_scalar_to_str(raw_desc), MAX_DESCRIPTION_LENGTH),
                    }
                    if isinstance(arg_cfg.get('choices'), list):
                        entry['choices'] = [
                            s for c in arg_cfg['choices'] if c is not None
                            for s in (_scalar_to_str(c),) if s is not None
                        ]
                    elif isinstance(arg_cfg.get('choice'), list):
                        parsed_choices = [
                            s for c in arg_cfg['choice']
                            for raw_val in (
                                c.get('value') if isinstance(c, dict)
                                else (None if isinstance(c, (dict, list)) else c),
                            )
                            if raw_val is not None
                            for s in (_scalar_to_str(raw_val),) if s is not None
                        ]
                        if parsed_choices:
                            entry['choices'] = parsed_choices
                    args.append(entry)

            node_cfg = item.get('node')
            if isinstance(node_cfg, dict):
                pkg = _nonempty_str(node_cfg.get('pkg'))
                exe = _nonempty_str(node_cfg.get('exec')) or _nonempty_str(node_cfg.get('type'))
                node_name = _nonempty_str(node_cfg.get('name'))
                if pkg is not None or exe is not None or node_name is not None:
                    nodes.append({
                        'package': pkg,
                        'executable': exe,
                        'plugin': None,
                        'name': node_name,
                    })

            for container_key in ('node_container', 'load_composable_node'):
                container_cfg = item.get(container_key)
                if isinstance(container_cfg, dict):
                    _extract_yaml_composable_nodes(container_cfg.get('composable_node'), nodes)

            if 'composable_node' in item:
                _extract_yaml_composable_nodes(item.get('composable_node'), nodes)

            inc_cfg = item.get('include')
            if isinstance(inc_cfg, dict):
                inc_file = _nonempty_str(inc_cfg.get('file'), max_length=MAX_EXPR_LENGTH)
                if inc_file:
                    includes.append(inc_file)

            group_cfg = item.get('group')
            if isinstance(group_cfg, list):
                _walk_actions(group_cfg, depth=depth + 1)
            elif isinstance(group_cfg, dict):
                for nested_key in ('children', 'action'):
                    if isinstance(group_cfg.get(nested_key), list):
                        _walk_actions(group_cfg[nested_key], depth=depth + 1)

    _walk_actions(data['launch'])
    return _finalize_summary('yaml', description, args, nodes, includes)


def parse_launch_file(rel_path, content):
    """Statically parse a ROS 1 or ROS 2 launch file into a JSON-safe summary dict.

    Returns a dictionary matching ``$defs/launch_summary`` in
    ``rosdistro_cache_3.schema.json``, or ``None`` if *rel_path* has an
    unsupported extension, *content* is not a ``str``, or the file cannot be
    parsed cleanly (unreadable, non-UTF-8, or syntactically invalid files are
    omitted from ``launch_summaries`` by the manifest engine).
    """
    if not isinstance(content, str):
        return None
    fmt = detect_launch_format(rel_path)
    if fmt == 'python':
        return _parse_python_launch(content, is_explicit_launch=rel_path.lower().endswith('.launch.py'))
    if fmt == 'xml':
        return _parse_xml_launch(content)
    if fmt == 'yaml':
        return _parse_yaml_launch(content)
    return None
