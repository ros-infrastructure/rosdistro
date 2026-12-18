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

from collections.abc import ItemsView, KeysView, Mapping, ValuesView
import copy
import datetime
import gzip
import json
import re
import threading
import time

import yaml

from . import logger
from .cache_profiler import trace_fetch, trace_operation
from .common import format_utc_timestamp, parse_iso_timestamp
from .distribution_file import create_distribution_file
from .manifest_provider.sanitize import (
    TRUNCATION_KEY,
    get_truncation_entry,
    set_truncation_entry,
    truncate_doc_with_metadata,
)
from .package import Package
from .rate_limiter import (
    HostRateLimitError,
    _run_parallel,
    extract_host,
    run_git_with_backoff,
)
from .resource_scanners import get_resource_registry
from .source_repository_cache import SourceRepositoryCache, _register_dict_representer
from .vcs import Git, is_permanent_git_error, normalize_git_url

_COMMIT_SHA_RE = re.compile(r'^[0-9a-fA-F]{7,40}$')


# Backwards compatibility for legacy ROS 1 distribution caches (notably
# http://repositories.ros.org/rosdistro_cache/hydro-cache.yaml.gz) generated
# with Python 2 and older PyYAML, which emitted explicit ``!!python/str`` and
# ``!!python/unicode`` tags on some ``package.xml`` strings. Plain
# ``yaml.safe_load()`` rejects those tags, causing cache loading to fall back
# to a from-scratch build that cannot recover manifests for deleted or moved
# EOL release repositories.
#
# Only those two string scalar tags are mapped to ``construct_yaml_str`` on a
# dedicated SafeLoader subclass, so all other Python object tags remain
# rejected and PyYAML's global SafeLoader is left unmodified.
#
# Removal criteria: this backwards compatibility can be removed once all
# hosted/archived EOL ROS 1 cache files (such as hydro-cache.yaml.gz) have been
# regenerated with Python 3 / yaml.SafeDumper, or are no longer referenced or
# supported in rosdistro indexes.
_BaseSafeLoader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)


class _LegacyCacheSafeLoader(_BaseSafeLoader):
    pass


_LegacyCacheSafeLoader.add_constructor(
    'tag:yaml.org,2002:python/str',
    _LegacyCacheSafeLoader.construct_yaml_str,
)
_LegacyCacheSafeLoader.add_constructor(
    'tag:yaml.org,2002:python/unicode',
    _LegacyCacheSafeLoader.construct_yaml_str,
)


def load_cache_yaml(yaml_str):
    """Safely parse a distribution or release cache YAML payload, tolerating
    legacy Python 2 ``!!python/str`` and ``!!python/unicode`` string tags."""
    return yaml.load(yaml_str, Loader=_LegacyCacheSafeLoader)


def compress_gzip(data, level=9):
    """Compress *data* (bytes or UTF-8 str) into a standard gzip stream."""
    if isinstance(data, str):
        data = data.encode('utf-8')
    return gzip.compress(data, compresslevel=level)


def decompress_gzip(data):
    """Decompress gzip *data* into bytes."""
    return gzip.decompress(data)


def load_cache_data(payload, filename=None):
    """Load a distribution cache payload from JSON, gzip JSON, YAML, or gzip YAML."""
    fname = filename.lower() if filename else ''
    if isinstance(payload, bytes):
        if fname.endswith('.gz') or (not fname and payload[:2] == b'\x1f\x8b'):
            payload = decompress_gzip(payload)
        payload = payload.decode('utf-8')
    if fname.endswith('.json') or fname.endswith('.json.gz'):
        return json.loads(payload)
    if fname.endswith('.yaml') or fname.endswith('.yaml.gz'):
        return load_cache_yaml(payload)
    if payload.lstrip().startswith('{'):
        return json.loads(payload)
    return load_cache_yaml(payload)


def _is_commit_sha(ref):
    return isinstance(ref, str) and _COMMIT_SHA_RE.match(ref) is not None


def _matches_sha(cached_ref, version):
    return bool(cached_ref and version and cached_ref.lower().startswith(version.lower()))



def _utc_now():
    """Return the current timezone-aware UTC datetime."""
    return datetime.datetime.now(datetime.timezone.utc)


def _to_utc_datetime(timestamp):
    """Convert a datetime or ISO-8601 string (naive assumed local timezone) to UTC."""
    dt = parse_iso_timestamp(timestamp)
    return parse_iso_timestamp(format_utc_timestamp(dt)) if dt is not None else None


def _age_seconds(timestamp, now=None):
    """Return elapsed seconds since *timestamp*, handling naive and timezone-aware datetimes."""
    if now is None:
        current = (
            datetime.datetime.now(timestamp.tzinfo)
            if timestamp.tzinfo is not None
            else datetime.datetime.now()
        )
    elif (now.tzinfo is None) == (timestamp.tzinfo is None):
        current = now
    elif timestamp.tzinfo is not None:
        current = now.astimezone(timestamp.tzinfo)
    else:
        current = now.astimezone().replace(tzinfo=None)
    return (current - timestamp).total_seconds()


def _make_failure_entry(url, version, error=None, permanent=False, failed_at=None, tag=None):
    entry = {
        'url': str(url),
        'version': version,
        'failed_at': format_utc_timestamp(failed_at),
        'permanent': bool(permanent),
    }
    if tag is not None:
        entry['tag'] = str(tag)
    if error is not None:
        entry['error'] = _truncate_failure_error(error)
    return entry


def _entry_matches_failure(entry, url, version, tag=None):
    if not isinstance(entry, dict):
        return False
    if entry.get('url') != url or entry.get('version') != version:
        return False
    if tag is not None and entry.get('tag') is not None and entry.get('tag') != tag:
        return False
    return True


def _select_newest_failure(failure_maps, name, url, version, tag=None, max_age=None, now=None):
    """Pick the newest matching failure record for *name* across ``(priority, fmap)`` pairs."""
    best_key = None
    best_entry = None
    for priority, fmap in failure_maps:
        if not isinstance(fmap, dict):
            continue
        entry = fmap.get(name)
        if not _entry_matches_failure(entry, url, version, tag=tag):
            continue
        failed_at = parse_iso_timestamp(entry.get('failed_at'))
        if max_age is not None:
            entry_max_age = max_age(entry) if callable(max_age) else max_age
            if entry_max_age <= 0 or failed_at is None or _age_seconds(failed_at, now=now) >= entry_max_age:
                continue
            key = (_to_utc_datetime(failed_at).timestamp(), -priority)
        else:
            ts = _to_utc_datetime(failed_at)
            key = (1 if ts is not None else 0, ts.timestamp() if ts is not None else float('-inf'), -priority)
        if best_key is None or key > best_key:
            best_key = key
            best_entry = entry
    return copy.deepcopy(best_entry) if best_entry is not None else None


def _is_release_entry_complete(rel_entry, target_config):
    if not isinstance(rel_entry, dict):
        return False
    if target_config is None or not hasattr(target_config, 'enabled_release_resources'):
        return bool(rel_entry.get('package.xml'))
    for res_key in target_config.enabled_release_resources():
        if res_key == 'package.xml':
            if not (isinstance(rel_entry.get('package.xml'), str) and rel_entry['package.xml']):
                return False
        elif res_key not in rel_entry:
            return False
    return True


def _max_lines_decreased(old_max, new_max):
    return new_max is not None and (old_max is None or new_max < old_max)


def _max_lines_increased(old_max, new_max):
    return old_max is not None and (new_max is None or new_max > old_max)


def _prune_truncation_map(container):
    if not isinstance(container, dict):
        return
    trunc_map = container.get(TRUNCATION_KEY)
    if isinstance(trunc_map, dict):
        for t_key in list(trunc_map.keys()):
            if t_key not in container or container.get(t_key) is None:
                del trunc_map[t_key]
        if not trunc_map:
            del container[TRUNCATION_KEY]
    elif TRUNCATION_KEY in container:
        del container[TRUNCATION_KEY]


def _downsize_doc_entry(container, key, new_max):
    val = container.get(key)
    if isinstance(val, str):
        new_val, new_trunc = truncate_doc_with_metadata(
            val,
            max_length=new_max,
            existing_truncation=get_truncation_entry(container, key),
        )
        container[key] = new_val
        set_truncation_entry(container, key, new_trunc)


class ResourceNotCrawledError(KeyError):
    """Raised when a caller requests a resource or metadata key with require_crawled=True
    that was not enabled/crawled in the cache configuration.
    """


def _parse_non_negative_int(name, value, allow_none=False, strict=True):
    if value is None and allow_none:
        return None
    if isinstance(value, bool):
        raise ValueError('%s must be >= 0, got %r' % (name, value))
    val = int(value)
    if strict and val < 0:
        raise ValueError('%s must be >= 0, got %r' % (name, value))
    return val


def _normalize_resource_entry(name, raw_value, default_max_lines=100, strict=True):
    registry = get_resource_registry()
    supports_default = registry.resource_supports_max_lines(name, default_for_unregistered=strict)
    supports_explicit = registry.resource_supports_max_lines(name, default_for_unregistered=True)
    if isinstance(raw_value, bool):
        entry = {'enabled': raw_value}
        if supports_default and default_max_lines is not None:
            entry['max_lines'] = _parse_non_negative_int("max_lines for '%s'" % name, default_max_lines)
        return entry
    if isinstance(raw_value, int):
        val = _parse_non_negative_int("max_lines for '%s'" % name, raw_value)
        return {'enabled': True, 'max_lines': val} if supports_explicit else {'enabled': True}
    if isinstance(raw_value, dict):
        entry = {'enabled': bool(raw_value.get('enabled', True))}
        if 'max_lines' in raw_value:
            val = _parse_non_negative_int("max_lines for '%s'" % name, raw_value['max_lines'], allow_none=True)
            if supports_explicit:
                entry['max_lines'] = val
        elif supports_default and default_max_lines is not None:
            entry['max_lines'] = _parse_non_negative_int("max_lines for '%s'" % name, default_max_lines)
        return entry
    raise ValueError("Invalid resource configuration for '%s': %r" % (name, raw_value))


def _normalize_metadata_entry(name, raw_value):
    if isinstance(raw_value, bool):
        return {'enabled': raw_value}
    if isinstance(raw_value, int):
        return {'enabled': True, 'max_lines': _parse_non_negative_int("max_lines for '%s'" % name, raw_value)}
    if isinstance(raw_value, dict):
        entry = {'enabled': bool(raw_value.get('enabled', True))}
        if 'max_lines' in raw_value:
            entry['max_lines'] = _parse_non_negative_int("max_lines for '%s'" % name, raw_value['max_lines'], allow_none=True)
        return entry
    raise ValueError("Invalid metadata configuration for '%s': %r" % (name, raw_value))


def _normalize_rosdep_config(raw_value, strict=True):
    from .rosdep_cache import DEFAULT_ROSDEP_CONFIG
    cfg = copy.deepcopy(DEFAULT_ROSDEP_CONFIG)
    if raw_value is None or isinstance(raw_value, bool):
        cfg['enabled'] = bool(raw_value)
        return cfg
    if not isinstance(raw_value, dict):
        raise ValueError('Invalid rosdep configuration: %r' % (raw_value,))
    unknown = set(raw_value) - set(cfg)
    if strict and unknown:
        raise ValueError('Unknown rosdep configuration keys: %s' % ', '.join(sorted(unknown)))
    cfg['enabled'] = bool(raw_value.get('enabled', True))
    if raw_value.get('sources') is not None:
        cfg['sources'] = list(raw_value['sources'])
    if raw_value.get('platforms') is not None:
        p = raw_value['platforms']
        if isinstance(p, dict):
            cfg['platforms'] = {str(k): [str(v) for v in (vs or [])] for k, vs in p.items()}
        elif p in ('all', 'release_platforms'):
            cfg['platforms'] = p
        elif strict:
            raise ValueError('Invalid rosdep platforms setting: %r' % (p,))
    if 'limit' in raw_value:
        cfg['limit'] = None if raw_value['limit'] is None else int(raw_value['limit'])
    if raw_value.get('min_update_delta') is not None:
        cfg['min_update_delta'] = _parse_non_negative_int('rosdep.min_update_delta', raw_value['min_update_delta'], strict=strict)
    for k in ('debian_base_url', 'ubuntu_base_url', 'pypi_base_url', 'debian_fallback_release', 'ubuntu_fallback_release'):
        if raw_value.get(k) is not None:
            cfg[k] = str(raw_value[k])
        elif k in ('debian_fallback_release', 'ubuntu_fallback_release') and k in raw_value:
            cfg[k] = None
    return cfg


class CacheConfig(dict):
    """Configuration for rosdistro cache generation and self-documenting Cache Format 3."""

    DEFAULT_DOC_MAX_LINES = 100
    DEFAULT_FALLBACK_SRC_TO_DOC = True
    DEFAULT_MIN_UPDATE_DELTA = 3600
    DEFAULT_PERMANENT_FAILURE_RETRY_DELTA = 7 * 24 * 3600
    DEFAULT_PACKAGE_RESOURCES = ('package.xml', 'README.md', 'CHANGELOG.rst')
    VALID_CONFIG_KEYS = {
        'release_package_resources',
        'source_package_resources',
        'source_repo_metadata',
        'fallback_src_to_doc',
        'min_update_delta',
        'failure_retry_delta',
        'permanent_failure_retry_delta',
        'limit',
        'rosdep',
    }

    @classmethod
    def _build_resource_map(cls, raw_map, force_package_xml=False, default_resources=None, strict=True):
        defaults = default_resources if default_resources is not None else cls.DEFAULT_PACKAGE_RESOURCES
        res = {
            name: _normalize_resource_entry(name, False, cls.DEFAULT_DOC_MAX_LINES)
            for name in defaults
        }
        if isinstance(raw_map, (list, tuple, set)):
            raw_map = {k: True for k in raw_map}
        for k, v in (raw_map or {}).items():
            res[k] = _normalize_resource_entry(k, v, cls.DEFAULT_DOC_MAX_LINES, strict=strict)
        if force_package_xml or (any(v.get('enabled') for v in res.values()) and 'package.xml' not in (raw_map or {})):
            res['package.xml'] = {'enabled': True}
        return res

    def __init__(self, data=None, strict=True):
        super(CacheConfig, self).__init__()
        raw = copy.deepcopy(data) if data else {}
        if strict:
            unknown_keys = set(raw.keys()) - self.VALID_CONFIG_KEYS
            if unknown_keys:
                raise ValueError("Unknown cache configuration keys: %s" % ', '.join(sorted(unknown_keys)))

        registry = get_resource_registry()
        self['release_package_resources'] = self._build_resource_map(
            raw.get('release_package_resources'), force_package_xml=True,
            default_resources=self.DEFAULT_PACKAGE_RESOURCES, strict=strict,
        )
        self['source_package_resources'] = self._build_resource_map(
            raw.get('source_package_resources'), force_package_xml=False,
            default_resources=registry.default_source_package_resources(), strict=strict,
        )

        src_meta = {k: {'enabled': False} for k in registry.default_repo_metadata()}
        raw_meta = raw.get('source_repo_metadata', {})
        if isinstance(raw_meta, (list, tuple, set)):
            raw_meta = {k: True for k in raw_meta}
        for k, v in (raw_meta or {}).items():
            clean_key = k[1:] if k.startswith('_') else k
            src_meta[clean_key] = _normalize_metadata_entry(clean_key, v)

        self['source_repo_metadata'] = src_meta
        self['fallback_src_to_doc'] = bool(raw.get('fallback_src_to_doc', self.DEFAULT_FALLBACK_SRC_TO_DOC))
        self['min_update_delta'] = _parse_non_negative_int(
            'min_update_delta', raw.get('min_update_delta', self.DEFAULT_MIN_UPDATE_DELTA), strict=strict
        )
        self['failure_retry_delta'] = _parse_non_negative_int(
            'failure_retry_delta', raw.get('failure_retry_delta', None), allow_none=True, strict=strict
        )
        perm_raw = raw.get('permanent_failure_retry_delta')
        self['permanent_failure_retry_delta'] = (
            self.DEFAULT_PERMANENT_FAILURE_RETRY_DELTA if perm_raw is None
            else _parse_non_negative_int('permanent_failure_retry_delta', perm_raw, strict=strict)
        )
        limit_val = raw.get('limit', None)
        self['limit'] = int(limit_val) if limit_val is not None else None
        self['rosdep'] = _normalize_rosdep_config(raw.get('rosdep'), strict=strict)

    @property
    def release_package_resources(self):
        return self['release_package_resources']

    @property
    def source_package_resources(self):
        return self['source_package_resources']

    @property
    def source_repo_metadata(self):
        return self['source_repo_metadata']

    @property
    def fallback_src_to_doc(self):
        return self['fallback_src_to_doc']

    @property
    def min_update_delta(self):
        return self['min_update_delta']

    @property
    def failure_retry_delta(self):
        if self['failure_retry_delta'] is not None:
            return self['failure_retry_delta']
        return self['min_update_delta']

    @property
    def permanent_failure_retry_delta(self):
        if self['permanent_failure_retry_delta'] is not None:
            return self['permanent_failure_retry_delta']
        return self.DEFAULT_PERMANENT_FAILURE_RETRY_DELTA

    def get_failure_retry_delta(self, permanent=False):
        """Return the retry TTL in seconds for a cached failure entry."""
        if permanent:
            return self.permanent_failure_retry_delta
        return self.failure_retry_delta

    @property
    def limit(self):
        return self['limit']

    @property
    def rosdep(self):
        return self['rosdep']

    def to_dict(self):
        return copy.deepcopy(dict(self))

    def is_release_resource_enabled(self, filepath):
        return bool(self['release_package_resources'].get(filepath, {}).get('enabled', False))

    def _get_resource_max_lines(self, section, filepath, default):
        entry = self[section].get(filepath)
        default_unreg = entry is None or (isinstance(entry, dict) and 'max_lines' in entry)
        if not get_resource_registry().resource_supports_max_lines(filepath, default_for_unregistered=default_unreg):
            return None
        return entry.get('max_lines', default) if isinstance(entry, dict) else default

    def get_release_resource_max_lines(self, filepath, default=DEFAULT_DOC_MAX_LINES):
        return self._get_resource_max_lines('release_package_resources', filepath, default)

    def enabled_release_resources(self):
        enabled = [k for k, v in self['release_package_resources'].items() if v.get('enabled')]
        if 'package.xml' in enabled:
            enabled.remove('package.xml')
        return ['package.xml'] + enabled

    def is_source_resource_enabled(self, filepath):
        return bool(self['source_package_resources'].get(filepath, {}).get('enabled', False))

    def get_source_resource_max_lines(self, filepath, default=DEFAULT_DOC_MAX_LINES):
        return self._get_resource_max_lines('source_package_resources', filepath, default)

    def enabled_source_resources(self):
        enabled = [k for k, v in self['source_package_resources'].items() if v.get('enabled')]
        if 'package.xml' in enabled:
            enabled.remove('package.xml')
            return ['package.xml'] + enabled
        return enabled

    def is_source_metadata_enabled(self, key):
        clean_key = key[1:] if key.startswith('_') else key
        clean_key = get_resource_registry().companion_to_primary_metadata_key(clean_key)
        return bool(self['source_repo_metadata'].get(clean_key, {}).get('enabled', False))

    def get_source_metadata_max_lines(self, key, default=DEFAULT_DOC_MAX_LINES):
        clean_key = key[1:] if key.startswith('_') else key
        entry = self['source_repo_metadata'].get(clean_key, {})
        return entry.get('max_lines', default)

    def enabled_source_metadata(self):
        return [k for k, v in self['source_repo_metadata'].items() if v.get('enabled')]

    def has_any_source_enabled(self):
        return bool(self.enabled_source_resources() or self.enabled_source_metadata())

    @classmethod
    def minimal(cls):
        return cls()

    @classmethod
    def extended(cls):
        registry = get_resource_registry()
        return cls({
            'release_package_resources': {k: True for k in cls.DEFAULT_PACKAGE_RESOURCES},
            'source_package_resources': {
                k: True for k in registry.extended_source_package_resources()
            },
            'source_repo_metadata': {
                k: True for k in registry.extended_repo_metadata()
            },
            'rosdep': True,
        })

    @classmethod
    def from_file(cls, path):
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f.read()) or {}
        return cls(data)

    @classmethod
    def from_input(
        cls,
        config=None,
        include_source=False,
        limit=None,
        min_update_delta=None,
        failure_retry_delta=None,
        permanent_failure_retry_delta=None,
    ):
        if config is None:
            cfg = cls.minimal()
        elif isinstance(config, cls):
            cfg = cls(config.to_dict(), strict=False)
        elif isinstance(config, dict):
            cfg = cls(config)
        elif isinstance(config, str):
            if config == 'minimal':
                cfg = cls.minimal()
            elif config == 'extended':
                cfg = cls.extended()
            else:
                cfg = cls.from_file(config)
        else:
            raise TypeError("Unsupported cache config type: %r" % (type(config),))

        if include_source and not cfg.is_source_resource_enabled('package.xml'):
            cfg['source_package_resources']['package.xml'] = {'enabled': True}
        if limit is not None:
            cfg['limit'] = int(limit)
        for key, raw_val in (
            ('min_update_delta', min_update_delta),
            ('failure_retry_delta', failure_retry_delta),
            ('permanent_failure_retry_delta', permanent_failure_retry_delta),
        ):
            if raw_val is not None:
                cfg[key] = _parse_non_negative_int(key, raw_val)
        return cfg

    @classmethod
    def from_cache_data(cls, data, inbound_version=3):
        if data and 'config' in data and isinstance(data['config'], dict):
            return cls(data['config'], strict=False)
        cfg = cls.minimal()
        if not data:
            return cfg
        if inbound_version == 2:
            if data.get('source_repo_package_xmls'):
                cfg['source_package_resources']['package.xml'] = {'enabled': True}
            return cfg
        return cfg


_register_dict_representer(CacheConfig)

MINIMAL_CACHE_CONFIG = CacheConfig.minimal()
DEFAULT_EXTENDED_CONFIG = CacheConfig.extended()


class _ReleasePackageXmlsView(dict):
    """Live dict view over DistributionCache.release_resources[pkg]['package.xml']."""

    def __init__(self, release_resources):
        self._release_resources = release_resources

    def _iter_items(self):
        for pkg_name, pkg_data in self._release_resources.items():
            if isinstance(pkg_data, dict) and pkg_data.get('package.xml') is not None:
                yield pkg_name, pkg_data['package.xml']

    def get(self, pkg_name, default=None):
        pkg_data = self._release_resources.get(pkg_name)
        return pkg_data['package.xml'] if isinstance(pkg_data, dict) and pkg_data.get('package.xml') is not None else default

    def __contains__(self, pkg_name):
        return self.get(pkg_name, _UNSET) is not _UNSET

    def __getitem__(self, pkg_name):
        val = self.get(pkg_name, _UNSET)
        if val is _UNSET:
            raise KeyError(pkg_name)
        return val

    def __iter__(self):
        return (k for k, _ in self._iter_items())

    def __len__(self):
        return sum(1 for _ in self._iter_items())

    def __bool__(self):
        return next(iter(self), _UNSET) is not _UNSET

    def keys(self):
        return KeysView(self)

    def values(self):
        return ValuesView(self)

    def items(self):
        return ItemsView(self)

    def __setitem__(self, pkg_name, xml_str):
        if pkg_name not in self._release_resources or not isinstance(self._release_resources[pkg_name], dict):
            self._release_resources[pkg_name] = {}
        self._release_resources[pkg_name]['package.xml'] = xml_str

    def __delitem__(self, pkg_name):
        if pkg_name not in self:
            raise KeyError(pkg_name)
        del self._release_resources[pkg_name]['package.xml']
        if not self._release_resources[pkg_name]:
            del self._release_resources[pkg_name]

    def update(self, *args, **kwargs):
        for k, v in dict(*args, **kwargs).items():
            self[k] = v

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self.get(key)

    def pop(self, key, *args):
        if key in self:
            val = self[key]
            del self[key]
            return val
        if len(args) == 1:
            return args[0]
        if args:
            raise TypeError('pop expected at most 2 arguments, got %d' % (len(args) + 1))
        raise KeyError(key)

    def popitem(self):
        key = next(iter(self), _UNSET)
        if key is _UNSET:
            raise KeyError('popitem(): dictionary is empty')
        return key, self.pop(key)

    def clear(self):
        for key in list(self):
            del self[key]

    def copy(self):
        return dict(self._iter_items())

    def __ior__(self, other):
        self.update(other)
        return self

    def __or__(self, other):
        if not isinstance(other, dict):
            return NotImplemented
        return {**self.copy(), **other}

    def __ror__(self, other):
        if not isinstance(other, dict):
            return NotImplemented
        return {**dict(other), **self.copy()}

    def __eq__(self, other):
        return self.copy() == other if isinstance(other, Mapping) else NotImplemented

    def __ne__(self, other):
        return self.copy() != other if isinstance(other, Mapping) else NotImplemented

    def __repr__(self):
        return repr(self.copy())

    def __reduce_ex__(self, _protocol):
        return (dict, (self.copy(),))


_register_dict_representer(_ReleasePackageXmlsView)


_UNSET = object()


def _build_package_condition_context(dist_name, distribution_type=None, python_version=None):
    """Build a REP-149 ``package.xml`` condition context dict from distribution metadata."""
    condition_context = {
        'ROS_DISTRO': dist_name,
    }
    if python_version and not isinstance(python_version, bool):
        condition_context['ROS_PYTHON_VERSION'] = str(python_version)
    ros_version = {
        'ros1': '1',
        'ros2': '2',
    }.get(distribution_type)
    if ros_version:
        condition_context['ROS_VERSION'] = ros_version
    return condition_context


def _export_package_resources(pkg_dict):
    """Export an internal release or source package dict to Format 3 JSON (``truncation`` key)."""
    out = {}
    for k, v in pkg_dict.items():
        if k == TRUNCATION_KEY:
            if isinstance(v, dict) and v:
                out['truncation'] = copy.deepcopy(v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _hydrate_package_resources(pkg_dict):
    """Hydrate a Format 3 release or source package dict into internal representation."""
    out = {}
    for k, v in pkg_dict.items():
        if k == 'truncation':
            if isinstance(v, dict) and v:
                out[TRUNCATION_KEY] = copy.deepcopy(v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _export_repo_metadata(repo_cache):
    """Export ``SourceRepositoryCache`` underscore metadata into Format 3 ``metadata`` dict."""
    raw = repo_cache.get_data(version=3)
    meta = {}
    for k, v in raw.items():
        if not k.startswith('_'):
            continue
        if k == TRUNCATION_KEY:
            if isinstance(v, dict) and v:
                meta['truncation'] = {
                    (tk[1:] if tk.startswith('_') else tk): copy.deepcopy(tv)
                    for tk, tv in v.items()
                }
        else:
            meta[k[1:]] = copy.deepcopy(v)
    if 'ref' not in meta:
        meta['ref'] = repo_cache.ref()
    return meta


def _hydrate_source_repo_cache(repo_entry):
    """Hydrate a Format 3 ``repositories[repo]`` entry into ``SourceRepositoryCache``, or None."""
    meta = repo_entry.get('metadata')
    packages = repo_entry.get('packages')
    has_source_pkgs = isinstance(packages, dict) and any(
        isinstance(p, dict) and isinstance(p.get('source'), dict)
        for p in packages.values()
    )
    if not isinstance(meta, dict) and not has_source_pkgs:
        return None
    raw = {}
    if isinstance(meta, dict):
        for k, v in meta.items():
            if k == 'truncation':
                if isinstance(v, dict) and v:
                    raw[TRUNCATION_KEY] = {
                        (tk if tk.startswith('_') else '_' + tk): copy.deepcopy(tv)
                        for tk, tv in v.items()
                    }
            else:
                raw['_' + k] = copy.deepcopy(v)
    raw.setdefault('_ref', None)
    if isinstance(packages, dict):
        for pkg_name, pkg_entry in packages.items():
            if isinstance(pkg_entry, dict) and isinstance(pkg_entry.get('source'), dict):
                raw[pkg_name] = _hydrate_package_resources(pkg_entry['source'])
    return SourceRepositoryCache(raw)


def _export_rosdep_resources(rosdep_resources):
    """Normalize ``rosdep_resources`` for Format 3 JSON (string keys + UTC timestamps)."""
    from .rosdep_cache import _normalize_rosdep_timestamp, _stringify_dict_keys
    out = _normalize_rosdep_timestamp(_stringify_dict_keys(rosdep_resources))
    pstate = out.get('provider_state')
    if isinstance(pstate, dict):
        for k, v in pstate.items():
            if k == 'pip' and isinstance(v, dict):
                for pv in v.values():
                    if isinstance(pv, dict):
                        _normalize_rosdep_timestamp(pv)
            elif isinstance(v, dict):
                _normalize_rosdep_timestamp(v)
    return out



class DistributionCache(object):

    _type = 'cache'

    def __init__(
        self,
        name,
        data=None,
        distribution_file_data=None,
        config=None,
        distribution_type=None,
        distribution_status=None,
        python_version=None,
        generated_at=None,
    ):
        assert data or distribution_file_data

        inbound_version = 0
        if data:
            assert 'type' in data, "Expected file type is '%s'" % DistributionCache._type
            assert data['type'] == DistributionCache._type, "Expected file type is '%s', not '%s'" % (DistributionCache._type, data['type'])

            assert 'version' in data, "Distribution cache file for '%s' lacks required version information" % name
            inbound_version = int(data['version'])
            assert inbound_version > 1, "Unable to handle '%s' format version '%d' anymore, please update your '%s' file to version '2'" % (DistributionCache._type, inbound_version, DistributionCache._type)
            if inbound_version not in [2, 3]:
                from . import FormatVersionError
                raise FormatVersionError(DistributionCache._type, inbound_version, [2, 3], name)

            assert 'name' in data, "Distribution cache file for '%s' lacks required name information" % name
            assert data['name'] == name, "Distribution cache file for '%s' does not match the name '%s'" % (name, data['name'])

        # All data will be migrated forward on import, any re-export defaults to version 3
        self.version = 3

        raw_dist_type = data.get('distribution_type') if data and inbound_version >= 3 else None
        raw_dist_status = data.get('distribution_status') if data and inbound_version >= 3 else None
        raw_py_version = data.get('python_version') if data and inbound_version >= 3 else None
        raw_generated_at = data.get('generated_at') if data and inbound_version >= 3 else None
        self.distribution_type = (
            distribution_type if distribution_type is not None else raw_dist_type
        )
        self.distribution_status = (
            distribution_status if distribution_status is not None else raw_dist_status
        )
        self.python_version = (
            python_version if python_version is not None else raw_py_version
        )
        eff_generated_at = generated_at if generated_at is not None else raw_generated_at
        self.generated_at = (
            format_utc_timestamp(eff_generated_at, strip_microseconds=True)
            if eff_generated_at is not None else None
        )

        self.release_resources = {}
        raw_source_repos = {}
        self.failed_release_packages = {}
        self.failed_source_repos = {}

        if data and inbound_version == 3:
            raw_repos = data.get('repositories') or {}
            dist_repos = {}
            for repo_name, repo_entry in raw_repos.items():
                if not isinstance(repo_entry, dict):
                    continue
                if isinstance(repo_entry.get('distribution'), dict):
                    dist_repos[repo_name] = copy.deepcopy(repo_entry['distribution'])
                packages = repo_entry.get('packages')
                if isinstance(packages, dict):
                    for pkg_name, pkg_entry in packages.items():
                        if isinstance(pkg_entry, dict) and isinstance(pkg_entry.get('release'), dict):
                            self.release_resources[pkg_name] = _hydrate_package_resources(pkg_entry['release'])
                hydrated_src = _hydrate_source_repo_cache(repo_entry)
                if hydrated_src is not None:
                    raw_source_repos[repo_name] = hydrated_src
                if isinstance(repo_entry.get('source_failure'), dict):
                    self.failed_source_repos[repo_name] = copy.deepcopy(repo_entry['source_failure'])
                rel_failures = repo_entry.get('release_failures')
                if isinstance(rel_failures, dict):
                    for pkg_name, fail_entry in rel_failures.items():
                        if isinstance(fail_entry, dict):
                            self.failed_release_packages[pkg_name] = copy.deepcopy(fail_entry)
            reconstructed_dist = {
                'type': 'distribution',
                'version': 2,
                'repositories': dist_repos,
            }
            if data.get('release_platforms') is not None:
                reconstructed_dist['release_platforms'] = copy.deepcopy(data['release_platforms'])
            if data.get('tags') is not None:
                reconstructed_dist['tags'] = copy.deepcopy(data['tags'])
            self._distribution_file_data = [reconstructed_dist]
            self.distribution_file = create_distribution_file(name, self._distribution_file_data)
        else:
            self._distribution_file_data = data['distribution_file'] if data else distribution_file_data
            self.distribution_file = create_distribution_file(name, self._distribution_file_data)

            # Format 2 backwards compatibility without mutating caller's input data dict
            if inbound_version == 2 and data:
                for pkg_name, pkg_xml in (data.get('release_package_xmls') or {}).items():
                    if pkg_name not in self.release_resources:
                        self.release_resources[pkg_name] = {}
                    self.release_resources[pkg_name]['package.xml'] = pkg_xml
                    if 'version' not in self.release_resources[pkg_name] and pkg_name in self.distribution_file.release_packages:
                        pkg = self.distribution_file.release_packages[pkg_name]
                        rel_repo = self.distribution_file.repositories[pkg.repository_name].release_repository
                        if rel_repo and rel_repo.version:
                            self.release_resources[pkg_name]['version'] = rel_repo.version
                for repo_name, repo_data in (data.get('source_repo_package_xmls') or {}).items():
                    if repo_name not in raw_source_repos:
                        raw_source_repos[repo_name] = copy.deepcopy(repo_data)

        self.source_repo_resources = {}
        for repo_name, repo_data in raw_source_repos.items():
            self.source_repo_resources[repo_name] = (
                repo_data if isinstance(repo_data, SourceRepositoryCache)
                else SourceRepositoryCache(repo_data)
            )
        self.rosdep_resources = (
            copy.deepcopy(data['rosdep_resources'])
            if data and isinstance(data.get('rosdep_resources'), dict) else {}
        )
        self._rosdep_merge_candidates = None
        self._release_package_xmls_view = None
        self._session_failed_release_packages = set()
        self._session_failed_source_repos = set()
        self._lock = threading.RLock()
        self.distribution_file.source_packages = self.get_source_packages()

        if config is not None:
            self.config = CacheConfig.from_input(config)
        elif data is not None:
            self.config = CacheConfig.from_cache_data(data, inbound_version=inbound_version)
        else:
            self.config = CacheConfig.minimal()

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop('_lock', None)
        state.pop('_rosdep_merge_candidates', None)
        state.pop('_release_package_xmls_view', None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._rosdep_merge_candidates = None
        self._lock = threading.RLock()

    def set_distribution_metadata(
        self,
        distribution_type=_UNSET,
        distribution_status=_UNSET,
        python_version=_UNSET,
    ):
        """Update REP-153 distribution metadata stored on this cache.

        Only arguments that are explicitly passed (including ``None`` to clear a
        field) are modified.
        """
        if distribution_type is not _UNSET:
            self.distribution_type = distribution_type
        if distribution_status is not _UNSET:
            self.distribution_status = distribution_status
        if python_version is not _UNSET:
            self.python_version = python_version

    def get_package_condition_context(self):
        """Return REP-149 ``package.xml`` condition context derived from this cache's metadata."""
        return _build_package_condition_context(
            self.distribution_file.name,
            distribution_type=self.distribution_type,
            python_version=self.python_version,
        )

    @staticmethod
    def _parse_timestamp(value):
        return parse_iso_timestamp(value)

    @staticmethod
    def _release_failure_session_key(pkg_name, url, version=None, tag=None):
        if tag is not None:
            return (url, version, tag)
        return (pkg_name, url, version, None)

    def record_release_package_failure(
        self, pkg_name, url, version=None, tag=None, error=None, permanent=False, failed_at=None
    ):
        """Record a failed release package fetch for within-run and cross-run negative caching."""
        entry = _make_failure_entry(url, version, error=error, permanent=permanent, failed_at=failed_at, tag=tag)
        session_key = self._release_failure_session_key(pkg_name, url, version, tag)
        with self._lock:
            self._session_failed_release_packages.add(session_key)
            self.failed_release_packages[pkg_name] = entry

    def clear_release_package_failure(self, pkg_name, url=None, version=None, tag=None):
        """Clear any cached release failure record for *pkg_name*."""
        with self._lock:
            self.failed_release_packages.pop(pkg_name, None)
            if url is not None:
                self._session_failed_release_packages.discard(
                    self._release_failure_session_key(pkg_name, url, version, tag)
                )

    def _is_entry_failed(self, session_set, session_key, failure_map, name, url, version, tag=None, now=None):
        with self._lock:
            if session_key in session_set:
                return True
            entry = failure_map.get(name)
        if not _entry_matches_failure(entry, url, version, tag=tag):
            return False
        retry_delta = self.config.get_failure_retry_delta(permanent=bool(entry.get('permanent')))
        if retry_delta <= 0:
            return False
        failed_at = self._parse_timestamp(entry.get('failed_at'))
        return failed_at is not None and _age_seconds(failed_at, now=now) < retry_delta

    def is_release_package_failed(self, pkg_name, url, version=None, tag=None, now=None):
        """Return True if *(pkg_name, url, version, tag)* failed earlier in this run or within TTL."""
        session_key = self._release_failure_session_key(pkg_name, url, version, tag)
        return self._is_entry_failed(
            self._session_failed_release_packages, session_key, self.failed_release_packages,
            pkg_name, url, version, tag=tag, now=now,
        )

    def record_source_repo_failure(
        self, repo_name, url, version=None, error=None, permanent=False, failed_at=None
    ):
        """Record a failed source repository fetch for within-run and cross-run negative caching."""
        entry = _make_failure_entry(url, version, error=error, permanent=permanent, failed_at=failed_at)
        with self._lock:
            self._session_failed_source_repos.add((url, version))
            self.failed_source_repos[repo_name] = entry

    def clear_source_repo_failure(self, repo_name, url=None, version=None):
        """Clear any cached failure record for *repo_name*."""
        with self._lock:
            self.failed_source_repos.pop(repo_name, None)
            if url is not None:
                self._session_failed_source_repos.discard((url, version))

    def is_source_repo_failed(self, repo_name, url, version=None, now=None):
        """Return True if *(repo_name, url, version)* failed earlier in this run or within TTL."""
        return self._is_entry_failed(
            self._session_failed_source_repos, (url, version), self.failed_source_repos,
            repo_name, url, version, now=now,
        )

    @staticmethod
    def _should_record_ls_remote_failure(source_repository, result):
        """Return True when a failed git ls-remote should suppress retrying in the same run."""
        if result.get('rate_limited'):
            return False
        if result.get('timed_out'):
            return True
        if result.get('returncode', 0) == 0 and not (result.get('output') or '').strip():
            return not _is_commit_sha(getattr(source_repository, 'version', None))
        from .manifest_provider.git import has_host_api_credentials
        return not has_host_api_credentials(getattr(source_repository, 'url', None))

    @staticmethod
    def _source_repo_needs_recrawl(repo_cache, increased_res, increased_meta):
        for m in increased_meta:
            meta_key = '_' + m
            val = repo_cache._data.get(meta_key)
            if isinstance(val, str) and get_truncation_entry(repo_cache._data, meta_key) is not None:
                return True
        for pkg_name, pkg_entry in repo_cache._data.items():
            if pkg_name.startswith('_') or not isinstance(pkg_entry, dict):
                continue
            for r in increased_res:
                val = pkg_entry.get(r)
                if isinstance(val, str) and get_truncation_entry(pkg_entry, r) is not None:
                    return True
        return False

    def apply_config(self, new_config):
        """Apply a new CacheConfig to an existing (warm) cache, invalidating or stripping
        entries whose configuration changed so subsequent generation fetches newly enabled
        or resized resources cleanly.
        """
        new_cfg = CacheConfig.from_input(new_config)
        old_cfg = self.config
        registry = get_resource_registry()

        # Reconcile release_resources
        enabled_rel = set(new_cfg.enabled_release_resources())
        for pkg_data in self.release_resources.values():
            if not isinstance(pkg_data, dict):
                continue
            for key in list(pkg_data.keys()):
                if key in ('version', TRUNCATION_KEY):
                    continue
                if key not in enabled_rel:
                    del pkg_data[key]
                    set_truncation_entry(pkg_data, key, None)
                    continue
                if not registry.resource_supports_max_lines(key):
                    continue
                if not old_cfg.is_release_resource_enabled(key):
                    del pkg_data[key]
                    set_truncation_entry(pkg_data, key, None)
                    continue
                old_max = old_cfg.get_release_resource_max_lines(key)
                new_max = new_cfg.get_release_resource_max_lines(key)
                if _max_lines_decreased(old_max, new_max):
                    _downsize_doc_entry(pkg_data, key, new_max)
                elif _max_lines_increased(old_max, new_max):
                    if isinstance(pkg_data[key], str) and get_truncation_entry(pkg_data, key) is not None:
                        del pkg_data[key]
                        set_truncation_entry(pkg_data, key, None)
            _prune_truncation_map(pkg_data)
        if 'package.xml' not in enabled_rel:
            self.failed_release_packages = {}
        else:
            for pkg_name in list(self.failed_release_packages.keys()):
                if _is_release_entry_complete(self.release_resources.get(pkg_name), new_cfg):
                    del self.failed_release_packages[pkg_name]

        # Reconcile source_repo_resources
        if not new_cfg.has_any_source_enabled():
            self.source_repo_resources = {}
            self.failed_source_repos = {}
        else:
            enabled_src_res = set(new_cfg.enabled_source_resources())
            enabled_src_meta = set(new_cfg.enabled_source_metadata())
            has_newly_enabled = any(
                not old_cfg.is_source_resource_enabled(r) for r in enabled_src_res
            ) or any(
                not old_cfg.is_source_metadata_enabled(m) for m in enabled_src_meta
            )
            if not new_cfg.fallback_src_to_doc:
                for repo_name in list(self.failed_source_repos.keys()):
                    repo_entry = self.distribution_file.repositories.get(repo_name)
                    if repo_entry is None or repo_entry.source_repository is None:
                        del self.failed_source_repos[repo_name]
            if has_newly_enabled:
                self.source_repo_resources = {}
            else:
                if not new_cfg.fallback_src_to_doc:
                    for repo_name in list(self.source_repo_resources.keys()):
                        repo_entry = self.distribution_file.repositories.get(repo_name)
                        if repo_entry is None or repo_entry.source_repository is None:
                            del self.source_repo_resources[repo_name]

                decreased_res = {}
                increased_res = set()
                for r in enabled_src_res:
                    if not registry.resource_supports_max_lines(r):
                        continue
                    old_max = old_cfg.get_source_resource_max_lines(r)
                    new_max = new_cfg.get_source_resource_max_lines(r)
                    if _max_lines_decreased(old_max, new_max):
                        decreased_res[r] = new_max
                    elif _max_lines_increased(old_max, new_max):
                        increased_res.add(r)

                decreased_meta = {}
                increased_meta = set()
                for m in enabled_src_meta:
                    if not registry.metadata_supports_max_lines(m):
                        continue
                    old_max = old_cfg.get_source_metadata_max_lines(m)
                    new_max = new_cfg.get_source_metadata_max_lines(m)
                    if _max_lines_decreased(old_max, new_max):
                        decreased_meta[m] = new_max
                    elif _max_lines_increased(old_max, new_max):
                        increased_meta.add(m)

                for repo_name in list(self.source_repo_resources.keys()):
                    repo_cache = self.source_repo_resources[repo_name]
                    if self._source_repo_needs_recrawl(repo_cache, increased_res, increased_meta):
                        del self.source_repo_resources[repo_name]
                        continue

                    for m, new_max in decreased_meta.items():
                        _downsize_doc_entry(repo_cache._data, '_' + m, new_max)

                    for key in list(repo_cache._data.keys()):
                        if key.startswith('_'):
                            meta_name = key[1:]
                            effective_meta = registry.companion_to_primary_metadata_key(meta_name)
                            if key not in ('_ref', '_last_update_time', TRUNCATION_KEY) and effective_meta not in enabled_src_meta:
                                del repo_cache._data[key]
                                set_truncation_entry(repo_cache._data, key, None)
                        elif isinstance(repo_cache._data[key], dict):
                            pkg_entry = repo_cache._data[key]
                            for res_key in list(pkg_entry.keys()):
                                if res_key in ('package_path', TRUNCATION_KEY):
                                    continue
                                if res_key not in enabled_src_res:
                                    del pkg_entry[res_key]
                                    set_truncation_entry(pkg_entry, res_key, None)
                                elif res_key in decreased_res:
                                    _downsize_doc_entry(pkg_entry, res_key, decreased_res[res_key])
                            _prune_truncation_map(pkg_entry)
                    _prune_truncation_map(repo_cache._data)

        if not new_cfg['rosdep']['enabled'] or (
            old_cfg['rosdep'].get('sources') != new_cfg['rosdep'].get('sources')
        ):
            self.rosdep_resources = {}

        self.distribution_file.source_packages = self.get_source_packages()
        self.config = new_cfg

    @property
    def release_package_xmls(self):
        view = getattr(self, '_release_package_xmls_view', None)
        if view is None or view._release_resources is not self.release_resources:
            view = _ReleasePackageXmlsView(self.release_resources)
            self._release_package_xmls_view = view
        return view

    @release_package_xmls.setter
    def release_package_xmls(self, mapping):
        if isinstance(mapping, _ReleasePackageXmlsView) and mapping._release_resources is self.release_resources:
            return
        for pkg_name in list(self.release_resources.keys()):
            if 'package.xml' in self.release_resources[pkg_name]:
                del self.release_resources[pkg_name]['package.xml']
                if not self.release_resources[pkg_name]:
                    del self.release_resources[pkg_name]
        for pkg_name, xml_str in (mapping or {}).items():
            if pkg_name not in self.release_resources:
                self.release_resources[pkg_name] = {}
            self.release_resources[pkg_name]['package.xml'] = xml_str

    @property
    def source_repo_package_xmls(self):
        return self.source_repo_resources

    @source_repo_package_xmls.setter
    def source_repo_package_xmls(self, value):
        converted = {}
        for repo_name, repo_data in (value or {}).items():
            converted[repo_name] = (
                repo_data if isinstance(repo_data, SourceRepositoryCache)
                else SourceRepositoryCache(repo_data)
            )
        self.source_repo_resources = converted
        self.distribution_file.source_packages = self.get_source_packages()

    def is_release_resource_crawled(self, filepath, pkg_name=None):
        if pkg_name is not None:
            pkg_data = self.release_resources.get(pkg_name)
            if isinstance(pkg_data, dict):
                return filepath in pkg_data
            if pkg_name in self.distribution_file.release_packages:
                pkg = self.distribution_file.release_packages[pkg_name]
                rel_repo = self.distribution_file.repositories[pkg.repository_name].release_repository
                if rel_repo is not None and rel_repo.version is not None:
                    return False
        if self.config.is_release_resource_enabled(filepath):
            return True
        return any(
            isinstance(pkg_data, dict) and filepath in pkg_data
            for pkg_data in self.release_resources.values()
        )

    def is_source_resource_crawled(self, filepath, pkg_name=None):
        if pkg_name is not None:
            for repo_cache in self.source_repo_resources.values():
                if pkg_name in repo_cache:
                    return filepath in repo_cache.get_package_resources(pkg_name) or self.config.is_source_resource_enabled(filepath)
            repo_name = None
            if pkg_name in self.distribution_file.source_packages:
                repo_name = self.distribution_file.source_packages[pkg_name].repository_name
            elif pkg_name in self.distribution_file.release_packages:
                repo_name = self.distribution_file.release_packages[pkg_name].repository_name
            elif pkg_name in self.distribution_file.repositories:
                repo_name = pkg_name
            if repo_name is not None:
                if repo_name in self.source_repo_resources:
                    return self.config.is_source_resource_enabled(filepath)
                repo = self.distribution_file.repositories.get(repo_name)
                if repo is not None and (
                    repo.source_repository is not None or
                    (self.config.fallback_src_to_doc and repo.doc_repository is not None)
                ):
                    return False
        if self.config.is_source_resource_enabled(filepath):
            return True
        for repo_cache in self.source_repo_resources.values():
            for _, pkg_data in repo_cache.resource_items():
                if filepath in pkg_data:
                    return True
        return False

    def is_source_metadata_crawled(self, key, repo_name=None):
        clean_key = key[1:] if key.startswith('_') else key
        meta_key = '_' + clean_key
        if repo_name is not None:
            if repo_name not in self.distribution_file.repositories:
                if repo_name in self.distribution_file.source_packages:
                    repo_name = self.distribution_file.source_packages[repo_name].repository_name
                elif repo_name in self.distribution_file.release_packages:
                    repo_name = self.distribution_file.release_packages[repo_name].repository_name
            repo_cache = self.source_repo_resources.get(repo_name)
            if repo_cache is not None:
                return meta_key in repo_cache._data or self.config.is_source_metadata_enabled(clean_key)
            repo = self.distribution_file.repositories.get(repo_name)
            if repo is not None and (
                repo.source_repository is not None or
                (self.config.fallback_src_to_doc and repo.doc_repository is not None)
            ):
                return False
        if self.config.is_source_metadata_enabled(clean_key):
            return True
        return any(meta_key in repo_cache._data for repo_cache in self.source_repo_resources.values())

    def get_legacy_data(self, include_source=False):
        data = {}
        data['type'] = 'cache'
        data['version'] = 2
        data['name'] = self.distribution_file.name
        data['distribution_file'] = self._distribution_file_data
        data['release_package_xmls'] = self.release_package_xmls.copy()
        if include_source:
            data['source_repo_package_xmls'] = dict([
                (repo_name, repo_cache.get_data(version=2))
                for repo_name, repo_cache in self.source_repo_resources.items()
            ])
        else:
            data['source_repo_package_xmls'] = {}
        return data

    def get_data(self, version=2, include_source=None):
        if version not in (2, 3):
            raise ValueError('Unsupported distribution cache version: %r' % (version,))
        if version == 2:
            if include_source is None:
                include_source = bool(self.source_repo_resources)
            return self.get_legacy_data(include_source=include_source)
        data = {}
        data['type'] = 'cache'
        data['version'] = 3
        data['name'] = self.distribution_file.name
        data['generated_at'] = (
            format_utc_timestamp(self.generated_at, strip_microseconds=True)
            if self.generated_at is not None else format_utc_timestamp(strip_microseconds=True)
        )
        if self.distribution_type is not None:
            data['distribution_type'] = self.distribution_type
        if self.distribution_status is not None:
            data['distribution_status'] = self.distribution_status
        if self.python_version is not None:
            data['python_version'] = self.python_version
        if self.distribution_file.release_platforms:
            data['release_platforms'] = copy.deepcopy(self.distribution_file.release_platforms)
        if self.distribution_file.tags:
            data['tags'] = list(self.distribution_file.tags)
        data['config'] = self.config.to_dict()

        raw_dist_list = (
            self._distribution_file_data
            if isinstance(self._distribution_file_data, list)
            else [self._distribution_file_data]
        )
        dist_repos_map = {}
        for d in raw_dist_list:
            if isinstance(d, dict) and isinstance(d.get('repositories'), dict):
                for rname, rspec in d['repositories'].items():
                    dist_repos_map[rname] = copy.deepcopy(rspec)

        # Map each release package to its owning repository (falling back to source repo or pkg name)
        source_pkg_to_repo = {}
        for rname, repo_cache in self.source_repo_resources.items():
            for pkg_name in repo_cache:
                source_pkg_to_repo.setdefault(pkg_name, rname)

        def _owner_repo(pkg_name):
            rel_pkg = self.distribution_file.release_packages.get(pkg_name)
            if rel_pkg is not None:
                return rel_pkg.repository_name
            return source_pkg_to_repo.get(pkg_name, pkg_name)

        release_pkgs_by_repo = {}
        for pkg_name, pkg_data in self.release_resources.items():
            if not isinstance(pkg_data, dict):
                continue
            if isinstance(pkg_data.get(TRUNCATION_KEY), dict) and not pkg_data[TRUNCATION_KEY]:
                del pkg_data[TRUNCATION_KEY]
            release_pkgs_by_repo.setdefault(_owner_repo(pkg_name), {})[pkg_name] = pkg_data

        failed_release_pkgs_by_repo = {}
        for pkg_name, fail_entry in self.failed_release_packages.items():
            if isinstance(fail_entry, dict):
                failed_release_pkgs_by_repo.setdefault(_owner_repo(pkg_name), {})[pkg_name] = fail_entry

        all_repo_names = sorted(
            set(dist_repos_map.keys())
            | set(self.source_repo_resources.keys())
            | set(self.failed_source_repos.keys())
            | set(release_pkgs_by_repo.keys())
            | set(failed_release_pkgs_by_repo.keys())
        )
        repositories = {}
        for repo_name in all_repo_names:
            repo_entry = {}
            if repo_name in dist_repos_map:
                repo_entry['distribution'] = dist_repos_map[repo_name]
            if repo_name in self.source_repo_resources:
                repo_entry['metadata'] = _export_repo_metadata(self.source_repo_resources[repo_name])

            packages = {}
            for pkg_name, pkg_data in sorted(release_pkgs_by_repo.get(repo_name, {}).items()):
                packages.setdefault(pkg_name, {})['release'] = _export_package_resources(pkg_data)
            if repo_name in self.source_repo_resources:
                repo_cache = self.source_repo_resources[repo_name]
                for pkg_name in sorted(repo_cache):
                    packages.setdefault(pkg_name, {})['source'] = _export_package_resources(repo_cache.get_package_resources(pkg_name))
            repo_entry['packages'] = packages

            if repo_name in self.failed_source_repos:
                repo_entry['source_failure'] = copy.deepcopy(self.failed_source_repos[repo_name])
            if repo_name in failed_release_pkgs_by_repo:
                repo_entry['release_failures'] = {
                    pkg_name: copy.deepcopy(fail_entry)
                    for pkg_name, fail_entry in sorted(failed_release_pkgs_by_repo[repo_name].items())
                }
            repositories[repo_name] = repo_entry

        data['repositories'] = repositories
        if self.rosdep_resources:
            data['rosdep_resources'] = _export_rosdep_resources(self.rosdep_resources)
        return data

    def _merge_and_prune_failed_release_packages(
        self, dist_file, existing_local_failures, prepared_secondaries
    ):
        """Merge and prune historical release negative-cache entries after release validation."""
        all_failure_maps = [(0, existing_local_failures)] + [
            (idx + 1, getattr(sec_cache, 'failed_release_packages', None) or {})
            for idx, (_, sec_cache) in enumerate(prepared_secondaries)
        ]
        all_pkg_names = set().union(*(fmap.keys() for _, fmap in all_failure_maps if isinstance(fmap, dict)))
        if not all_pkg_names:
            return
        with trace_operation('cache:prune_failed_release', target=self.distribution_file.name):
            if (
                self.config.failure_retry_delta <= 0
                and self.config.permanent_failure_retry_delta <= 0
            ):
                return
            now = _utc_now()
            max_age_fn = lambda e: self.config.get_failure_retry_delta(permanent=bool(e.get('permanent')))
            for pkg_name in sorted(all_pkg_names):
                rel_entry = self.release_resources.get(pkg_name)
                if (
                    _is_release_entry_complete(rel_entry, self.config)
                    or pkg_name in self.failed_release_packages
                ):
                    continue
                target_identity = self._get_release_identity(dist_file, pkg_name)
                if target_identity is None or target_identity[2] is None:
                    continue
                _, target_url, target_version, target_tag = target_identity
                best = _select_newest_failure(
                    all_failure_maps, pkg_name, target_url, target_version,
                    tag=target_tag, max_age=max_age_fn, now=now,
                )
                if best is not None:
                    self.failed_release_packages[pkg_name] = best

    def _merge_and_prune_failed_source_repos(
        self, dist_file, existing_local_failures, prepared_secondaries, shared_refs
    ):
        """Merge and prune historical negative-cache entries after source validation."""
        all_failure_maps = [(0, existing_local_failures)] + [
            (idx + 1, getattr(sec_cache, 'failed_source_repos', None) or {})
            for idx, (_, sec_cache) in enumerate(prepared_secondaries)
        ]
        all_repo_names = set().union(*(fmap.keys() for _, fmap in all_failure_maps if isinstance(fmap, dict)))
        if not all_repo_names:
            return
        with trace_operation('cache:prune_failed_source', target=self.distribution_file.name):
            if (
                self.config.failure_retry_delta <= 0
                and self.config.permanent_failure_retry_delta <= 0
            ):
                return
            now = _utc_now()
            max_age_fn = lambda e: self.config.get_failure_retry_delta(permanent=bool(e.get('permanent')))
            for repo in sorted(all_repo_names):
                if repo in self.source_repo_resources or repo in self.failed_source_repos:
                    continue
                source_repository = _effective_source_repo(dist_file, repo, self.config.fallback_src_to_doc)
                if not source_repository:
                    continue
                ref_key = (source_repository.url, source_repository.version)
                if shared_refs is not None and shared_refs.get(ref_key) is not None:
                    logger.debug('Skipping cached failure for repo "%s" because remote ref resolved cleanly.' % repo)
                    continue
                best = _select_newest_failure(
                    all_failure_maps, repo, source_repository.url, source_repository.version,
                    max_age=max_age_fn, now=now,
                )
                if best is not None:
                    self.failed_source_repos[repo] = best

    def update_distribution(self, distribution_file_data):
        self._remove_obsolete_entries()
        self._distribution_file_data = distribution_file_data
        dist_file = create_distribution_file(self.distribution_file.name, self._distribution_file_data)
        for pkg_name in sorted(dist_file.release_packages.keys()):
            if pkg_name not in self.distribution_file.release_packages:
                self.release_resources.pop(pkg_name, None)
                continue
            if pkg_name in self.release_resources and self._get_repo_info(dist_file, pkg_name) != self._get_repo_info(self.distribution_file, pkg_name):
                del self.release_resources[pkg_name]
        self.distribution_file = dist_file
        self.distribution_file.source_packages = self.get_source_packages()
        self._remove_obsolete_entries()

    def get_source_packages(self):
        """ Returns dictionary mapping source package names to Package() objects. """
        package_dict = {}
        for source_repo_name, source_repo in self.source_repo_resources.items():
            for pkg_name in source_repo:
                package_dict[pkg_name] = Package(pkg_name, source_repo_name)
        return package_dict

    def _get_repo_info(self, dist_file, pkg_name):
        pkg = dist_file.release_packages[pkg_name]
        repo = dist_file.repositories[pkg.repository_name].release_repository
        return (repo.version, repo.url)

    def _remove_obsolete_entries(self):
        for pkg_name in list(self.release_resources.keys()):
            if pkg_name not in self.distribution_file.release_packages:
                logger.debug('Removing obsolete release resources for "%s"' % pkg_name)
                del self.release_resources[pkg_name]
        for pkg_name in list(self.failed_release_packages.keys()):
            if pkg_name not in self.distribution_file.release_packages:
                logger.debug('Removing obsolete release failure for "%s"' % pkg_name)
                del self.failed_release_packages[pkg_name]
