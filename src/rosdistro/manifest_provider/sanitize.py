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

from xml.dom import DOMException, expatbuilder, minidom


TRUNCATION_KEY = '_truncation'
MAX_XML_DEPTH = 128


def get_truncation_entry(container, key):
    """Return a fresh ``{'kept_lines': int, 'total_lines': int}`` copy for *key*, or ``None``."""
    if not isinstance(container, dict):
        return None
    trunc_map = container.get(TRUNCATION_KEY)
    if not isinstance(trunc_map, dict):
        return None
    entry = trunc_map.get(str(key))
    if not isinstance(entry, dict) or 'kept_lines' not in entry or 'total_lines' not in entry:
        return None
    return {
        'kept_lines': int(entry['kept_lines']),
        'total_lines': int(entry['total_lines']),
    }


def set_truncation_entry(container, key, entry):
    """Store or remove a structured truncation entry for *key* inside *container*."""
    if not isinstance(container, dict):
        return
    norm_key = str(key)
    trunc_map = container.get(TRUNCATION_KEY)
    if entry is None:
        if isinstance(trunc_map, dict):
            trunc_map.pop(norm_key, None)
            if not trunc_map:
                container.pop(TRUNCATION_KEY, None)
        return
    if not isinstance(trunc_map, dict):
        trunc_map = {}
        container[TRUNCATION_KEY] = trunc_map
    trunc_map[norm_key] = {
        'kept_lines': int(entry['kept_lines']),
        'total_lines': int(entry['total_lines']),
    }


def truncate_doc_with_metadata(doc_string, max_length=100, existing_truncation=None):
    """Sanitize trailing whitespace and truncate *doc_string* to at most *max_length* lines.

    Returns ``(sanitized_text, truncation_entry)`` where ``truncation_entry`` is
    ``{'kept_lines': int, 'total_lines': int}`` if truncated (preserving original
    ``total_lines`` from *existing_truncation* when downsizing), or ``None`` otherwise.
    """
    if doc_string is None:
        return None, None
    lines = doc_string.rstrip().splitlines()
    existing = (
        {'kept_lines': len(lines), 'total_lines': int(existing_truncation['total_lines'])}
        if existing_truncation is not None
        else None
    )
    orig_total = existing['total_lines'] if existing is not None else len(lines)
    if max_length is not None:
        limit = max(0, int(max_length))
        if len(lines) > limit:
            kept_text = '\n'.join(lines[:limit]).rstrip()
            kept_lines = len(kept_text.splitlines()) if kept_text else 0
            return kept_text, {'kept_lines': kept_lines, 'total_lines': int(orig_total)}
    return '\n'.join(lines), existing


def sanitize_interface_definition(content):
    """Sanitize a ROS ``.msg``, ``.srv``, or ``.action`` definition without truncating lines.

    Normalizes ``\\r\\n`` and ``\\r`` line endings to ``\\n``, strips trailing whitespace on
    each line and trailing empty lines at EOF, and preserves all ``#`` comments, constants,
    default values, indentation, and ``---`` section separators.
    """
    if content is None:
        return None
    normalized = content.replace('\r\n', '\n').replace('\r', '\n')
    lines = [line.rstrip() for line in normalized.split('\n')]
    while lines and not lines[-1]:
        lines.pop()
    return '\n'.join(lines)


class _HardenedExpatBuilder(expatbuilder.ExpatBuilderNS):
    """Expat DOM builder rejecting DTD/entity declarations and bounding element depth."""

    def __init__(self, max_depth=MAX_XML_DEPTH):
        super().__init__()
        self._max_depth, self._depth = max_depth, 0

    @staticmethod
    def _forbid(*_args):
        raise ValueError('XML DTD and entity declarations are not permitted')

    def install(self, parser):
        super().install(parser)
        for attr in (
            'StartDoctypeDeclHandler', 'EntityDeclHandler',
            'UnparsedEntityDeclHandler', 'ExternalEntityRefHandler',
        ):
            setattr(parser, attr, self._forbid)

    def start_element_handler(self, name, attributes):
        self._depth += 1
        if self._depth > self._max_depth:
            raise ValueError('XML nesting depth exceeds maximum of %d' % self._max_depth)
        super().start_element_handler(name, attributes)

    def end_element_handler(self, name):
        self._depth -= 1
        super().end_element_handler(name)


def parse_xml_safe(xml_string, max_depth=MAX_XML_DEPTH):
    """Parse *xml_string* into a ``minidom.Document`` rejecting DTD/entities and deep nesting."""
    builder = _HardenedExpatBuilder(max_depth=max_depth)
    try:
        return builder.parseString(xml_string)
    except DOMException as e:
        raise ValueError('Invalid XML DOM: %s' % e) from e
    finally:
        builder.reset()
        builder._parser = None


def sanitize_xml(xml_string):
    """ Returns a version of the supplied XML string with comments and all whitespace stripped,
    including runs of spaces internal to text nodes. The returned value will be a str.
    """
    doc = parse_xml_safe(xml_string)
    stack = [doc]
    while stack:
        node = stack.pop()
        for child in list(node.childNodes):
            if child.nodeType is minidom.Node.COMMENT_NODE:
                node.removeChild(child)
            elif child.nodeType == minidom.Node.TEXT_NODE:
                if child.nodeValue:
                    child.nodeValue = ' '.join(child.nodeValue.strip().split())
                if not child.nodeValue:
                    node.removeChild(child)
            elif child.nodeType == minidom.Node.ELEMENT_NODE:
                stack.append(child)
    return doc.toxml()
