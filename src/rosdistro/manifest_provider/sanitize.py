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

from xml.dom import minidom


TRUNCATION_KEY = '_truncation'
DOC_METADATA_KEYS = ('contributing', 'readme')
DOC_METADATA_FILENAME_MAP = {
    'contributing': 'contributing_filename',
    'readme': 'readme_filename',
}
DOC_FILENAME_TO_METADATA_KEY = {
    v: k for k, v in DOC_METADATA_FILENAME_MAP.items()
}
DOC_FILENAME_METADATA_KEYS = tuple(DOC_METADATA_FILENAME_MAP.values())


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
    if existing_truncation is not None:
        existing = {
            'kept_lines': int(existing_truncation['kept_lines']),
            'total_lines': int(existing_truncation['total_lines']),
        }
        orig_total = existing['total_lines']
    else:
        existing = None
        orig_total = len(lines)
    if max_length is not None and len(lines) > max_length:
        kept = max(0, int(max_length))
        return '\n'.join(lines[:kept]), {'kept_lines': kept, 'total_lines': int(orig_total)}
    return '\n'.join(lines), existing


def sanitize_and_truncate_docs(doc_string, max_length=100):
    return truncate_doc_with_metadata(doc_string, max_length=max_length)[0]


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


def sanitize_xml(xml_string):
    """ Returns a version of the supplied XML string with comments and all whitespace stripped,
    including runs of spaces internal to text nodes. The returned value will be a str.
    """
    def _squash(node):
        # remove comment nodes
        for x in list(node.childNodes):
            if x.nodeType is minidom.Node.COMMENT_NODE:
                node.removeChild(x)
        # minimize whitespaces, remove empty text nodes
        for x in list(node.childNodes):
            if x.nodeType == minidom.Node.TEXT_NODE:
                if x.nodeValue:
                    x.nodeValue = ' '.join(x.nodeValue.strip().split())
                if not x.nodeValue:
                    node.removeChild(x)
        # process all tags recursively
        for x in node.childNodes:
            if x.nodeType == minidom.Node.ELEMENT_NODE:
                _squash(x)
        return node

    xml_node = _squash(minidom.parseString(xml_string))
    return xml_node.toxml()
