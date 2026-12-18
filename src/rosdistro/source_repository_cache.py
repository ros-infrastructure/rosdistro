# Software License Agreement (BSD License)
#
# Copyright (c) 2018, Open Source Robotics Foundation, Inc.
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

from datetime import datetime, timezone
import posixpath
import re

import yaml

from .common import format_utc_timestamp, parse_iso_timestamp
from .manifest_provider.sanitize import (
    TRUNCATION_KEY,
    get_truncation_entry,
    set_truncation_entry,
)
from .resource_scanners import get_resource_registry


PACKAGE_NAME_PATTERN = r'^[a-zA-Z0-9][a-zA-Z0-9._-]*$'
_PACKAGE_NAME_RE = re.compile(PACKAGE_NAME_PATTERN)


def _normalize_posix_path(path):
    if isinstance(path, str):
        return path.replace('\\', '/')
    return path


def _normalize_package_path(path):
    if not isinstance(path, str):
        raise TypeError('package_path must be a str, got %s' % type(path).__name__)
    normalized = path.replace('\\', '/').strip('/')
    if not normalized or normalized == '.':
        return ''
    normalized = posixpath.normpath(normalized)
    return '' if normalized == '.' else normalized


def _normalize_resource_value(key, value):
    if key == 'package_path':
        return _normalize_package_path(value)
    registry = get_resource_registry()
    if key in registry.path_list_resources() and isinstance(value, (list, tuple)):
        return [_normalize_posix_path(p) for p in value]
    if key in registry.path_map_resources() and isinstance(value, dict):
        items = [(_normalize_posix_path(k if isinstance(k, str) else str(k)), v) for k, v in value.items()]
        items.sort(key=lambda kv: kv[0])
        return dict(items)
    return value


def _register_dict_representer(cls):
    for name in ('Dumper', 'SafeDumper', 'CDumper', 'CSafeDumper'):
        dumper = getattr(yaml, name, None)
        if dumper is not None:
            dumper.add_representer(cls, lambda d, v: d.represent_dict(dict(v.items())))


class _PackageResourceDict(dict):
    """Package resource dict normalizing ``package_path`` and relative asset paths to POSIX."""

    def _normalize_existing(self):
        registry = get_resource_registry()
        path_keys = registry.path_list_resources() | registry.path_map_resources()
        for key in list(self.keys()):
            if key == 'package_path' or key in path_keys:
                super(_PackageResourceDict, self).__setitem__(
                    key,
                    _normalize_resource_value(key, super(_PackageResourceDict, self).__getitem__(key)),
                )

    def __init__(self, *args, **kwargs):
        super(_PackageResourceDict, self).__init__(*args, **kwargs)
        self._normalize_existing()

    def __setitem__(self, key, value):
        super(_PackageResourceDict, self).__setitem__(key, _normalize_resource_value(key, value))

    def update(self, *args, **kwargs):
        super(_PackageResourceDict, self).update(*args, **kwargs)
        self._normalize_existing()

    def setdefault(self, key, default=None):
        return super(_PackageResourceDict, self).setdefault(key, _normalize_resource_value(key, default))


_register_dict_representer(_PackageResourceDict)


class SourceRepositoryCache(object):
    """
    This class represents a cache of the resource strings for all packages in a single
    repo at a particular moment in time. A dictionary of many of these (one for each repo)
    keyed to the repo name represents the totality of the source package resources cache.
    """

    def __init__(self, data):
        assert data
        self._ref = data['_ref']
        self._data = data
        self._last_update_time = data.get('_last_update_time')

        self._package_names = set([name for name in data.keys() if not name.startswith('_')])
        for pkg_name in self._package_names:
            if isinstance(self._data[pkg_name], (list, tuple)) and len(self._data[pkg_name]) == 2:
                package_path, package_xml = self._data[pkg_name]
                self._data[pkg_name] = _PackageResourceDict({
                    'package_path': package_path or '',
                    'package.xml': package_xml,
                })
            elif isinstance(self._data[pkg_name], dict):
                if not isinstance(self._data[pkg_name], _PackageResourceDict):
                    self._data[pkg_name] = _PackageResourceDict(self._data[pkg_name])

    @property
    def _last_update_time(self):
        val = self._data.get('_last_update_time')
        if val is None:
            return None
        if isinstance(val, datetime):
            return val
        parsed = parse_iso_timestamp(val)
        if parsed is None:
            raise ValueError('Invalid ISO-8601 timestamp: %r' % (val,))
        return parsed

    @_last_update_time.setter
    def _last_update_time(self, value):
        if value is None:
            self._data.pop('_last_update_time', None)
        elif isinstance(value, (datetime, str)):
            self._data['_last_update_time'] = format_utc_timestamp(value)
        else:
            raise TypeError("Expected datetime, ISO-8601 str, or None for _last_update_time")

    def get_data(self, version=2):
        """Return a bare data dict suitable for serializing without mutating internal state."""
        if version not in (2, 3):
            raise ValueError('Unsupported SourceRepositoryCache version: %r' % (version,))
        if version == 2:
            return {
                '_ref': self._ref,
                **{
                    pkg_name: [_normalize_package_path(self._data[pkg_name].get('package_path') or ''), self._data[pkg_name].get('package.xml')]
                    for pkg_name in sorted(self._package_names)
                },
            }
        data = {}
        for k, v in self._data.items():
            if k == '_last_update_time' and v is not None:
                data[k] = format_utc_timestamp(v)
            elif k == TRUNCATION_KEY:
                if isinstance(v, dict) and v:
                    data[k] = dict(v)
            elif k in self._package_names and isinstance(v, dict):
                pkg_out = dict(v)
                if isinstance(pkg_out.get(TRUNCATION_KEY), dict) and not pkg_out[TRUNCATION_KEY]:
                    del pkg_out[TRUNCATION_KEY]
                data[k] = pkg_out
            else:
                data[k] = v
        return data

    @classmethod
    def from_ref(cls, ref):
        """Create a new empty cache instance from just the version control reference hash."""
        return cls({'_ref': ref})

    def get_metadata(self, key, default=None):
        """Return the value of a repository metadata field (e.g., 'stars', 'description', 'tags')."""
        return self._data.get(key if key.startswith('_') else '_' + key, default)

    def set_metadata(self, key, value):
        """Set the value of a repository metadata field (e.g., 'stars', 'description', 'tags')."""
        self._data[key if key.startswith('_') else '_' + key] = value

    def pop_metadata(self, key, default=None):
        """Remove and return a repository metadata field if present, else *default*."""
        return self._data.pop(key if key.startswith('_') else '_' + key, default)

    def get_all_metadata(self):
        """Return a dict of all repository metadata fields (excluding internal underscore keys)."""
        return {
            k[1:]: v for k, v in self._data.items()
            if k.startswith('_') and k not in ('_ref', '_last_update_time', TRUNCATION_KEY)
        }

    def get_metadata_truncation(self, key):
        """Return truncation metadata for repository metadata *key*, or None."""
        return get_truncation_entry(self._data, key if key.startswith('_') else '_' + key)

    def set_metadata_truncation(self, key, entry):
        """Set or clear structured truncation metadata for repository metadata *key*."""
        set_truncation_entry(self._data, key if key.startswith('_') else '_' + key, entry)

    def get_resource_truncation(self, package_name, filepath):
        """Return truncation metadata for package resource *filepath*, or None."""
        if package_name not in self._package_names:
            return None
        return get_truncation_entry(self._data[package_name], filepath)

    def set_resource_truncation(self, package_name, filepath, entry):
        """Set or clear structured truncation metadata for package resource *filepath*."""
        if package_name in self._package_names:
            set_truncation_entry(self._data[package_name], filepath, entry)

    def set_last_update_time(self, update_time):
        """Set the repository last update time."""
        self._last_update_time = update_time

    def last_update_time(self):
        """Return the last update time as a datetime object, or None."""
        return self._last_update_time

    def add(self, package_name, package_path, payload_string, payload_type='package.xml', increment_update_time=True):
        """
        Add a package resource to the cache.
        """
        if not isinstance(package_name, str) or not _PACKAGE_NAME_RE.match(package_name):
            raise ValueError(
                'Invalid package name %r: expected match for %s' % (package_name, PACKAGE_NAME_PATTERN)
            )
        normalized_path = _normalize_package_path(package_path)
        if package_name not in self._data or not isinstance(self._data[package_name], _PackageResourceDict):
            existing = self._data.get(package_name)
            self._data[package_name] = _PackageResourceDict(existing if isinstance(existing, dict) else {})

        self._data[package_name]['package_path'] = normalized_path
        self._data[package_name][payload_type] = payload_string
        self._package_names.add(package_name)
        if increment_update_time:
            self._last_update_time = datetime.now(timezone.utc)

    def __iter__(self):
        """Iterate package names in this cached repo."""
        return iter(self._package_names)

    def get_package_resources(self, package_name):
        """Return the normalized Format 3 resource dict for *package_name*."""
        if package_name not in self._package_names:
            raise KeyError("Package '%s' not present in SourceRepositoryCache." % package_name)
        return self._data[package_name]

    def resource_items(self):
        """Yield ``(package_name, resources_dict)`` pairs for all cached packages."""
        for package_name in self._package_names:
            yield package_name, self._data[package_name]

    def __getitem__(self, package_name):
        """Return ``(package_path, package_xml)`` for *package_name* (Format 2 contract)."""
        pkg_data = self.get_package_resources(package_name)
        return (pkg_data.get('package_path', ''), pkg_data.get('package.xml'))

    def items(self):
        """Yield ``(package_name, package_path, package_xml)`` tuples (Format 2 contract)."""
        for package_name in self._package_names:
            pkg_data = self._data[package_name]
            yield package_name, pkg_data.get('package_path', ''), pkg_data.get('package.xml')

    def __len__(self):
        """Return the number of packages in this repo."""
        return len(self._package_names)

    def keys(self):
        """Return the set of package names in the repo cache."""
        return self._package_names

    def ref(self):
        """Return the version control hash."""
        return self._ref
