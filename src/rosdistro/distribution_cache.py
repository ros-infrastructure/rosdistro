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

import copy
import datetime
import gzip
import json
import os
import threading
import time
import sys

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
from .source_repository_cache import SourceRepositoryCache
from .vcs import Git, is_permanent_git_error, normalize_git_url, ref_is_hash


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


def _ensure_str_keys(obj):
    """Convert non-string dict keys to strings recursively without mutating *obj*."""
    if isinstance(obj, dict):
        out = None
        for idx, (k, v) in enumerate(obj.items()):
            nv = _ensure_str_keys(v)
            if isinstance(k, str):
                sk = k
            elif isinstance(k, bool):
                sk = 'true' if k else 'false'
            else:
                sk = str(k)
            if out is None and (sk is not k or nv is not v):
                out = {ik: iv for ik, iv in list(obj.items())[:idx]}
            if out is not None and sk not in out:
                out[sk] = nv
        return out if out is not None else obj
    if isinstance(obj, list):
        out = None
        for idx, item in enumerate(obj):
            nitem = _ensure_str_keys(item)
            if out is None and nitem is not item:
                out = list(obj[:idx])
            if out is not None:
                out.append(nitem)
        return out if out is not None else obj
    return obj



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


def _normalize_resource_entry(name, raw_value, default_max_lines=100):
    supports_max_lines = get_resource_registry().resource_supports_max_lines(name)
    if isinstance(raw_value, bool):
        entry = {'enabled': raw_value}
        if supports_max_lines and default_max_lines is not None:
            entry['max_lines'] = default_max_lines
        return entry
    if isinstance(raw_value, int):
        entry = {'enabled': True}
        if supports_max_lines:
            entry['max_lines'] = raw_value
        return entry
    if isinstance(raw_value, dict):
        entry = {'enabled': bool(raw_value.get('enabled', True))}
        if supports_max_lines:
            if 'max_lines' in raw_value:
                entry['max_lines'] = int(raw_value['max_lines']) if raw_value['max_lines'] is not None else None
            elif default_max_lines is not None:
                entry['max_lines'] = default_max_lines
        return entry
    raise ValueError("Invalid resource configuration for '%s': %r" % (name, raw_value))


def _normalize_metadata_entry(name, raw_value):
    if isinstance(raw_value, bool):
        return {'enabled': raw_value}
    if isinstance(raw_value, int):
        return {'enabled': True, 'max_lines': raw_value}
    if isinstance(raw_value, dict):
        entry = {'enabled': bool(raw_value.get('enabled', True))}
        if 'max_lines' in raw_value:
            entry['max_lines'] = int(raw_value['max_lines']) if raw_value['max_lines'] is not None else None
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
    for k in ('limit', 'min_update_delta'):
        if raw_value.get(k) is not None:
            cfg[k] = int(raw_value[k])
        elif k == 'limit' and k in raw_value:
            cfg[k] = None
    if strict and cfg['min_update_delta'] < 0:
        raise ValueError('rosdep.min_update_delta must be >= 0, got %r' % (cfg['min_update_delta'],))
    for k in ('debian_base_url', 'ubuntu_base_url', 'pypi_base_url', 'debian_fallback_release'):
        if raw_value.get(k) is not None:
            cfg[k] = str(raw_value[k])
        elif k == 'debian_fallback_release' and k in raw_value:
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
    def _build_resource_map(cls, raw_map, force_package_xml=False, default_resources=None):
        defaults = default_resources if default_resources is not None else cls.DEFAULT_PACKAGE_RESOURCES
        res = {
            name: _normalize_resource_entry(name, False, cls.DEFAULT_DOC_MAX_LINES)
            for name in defaults
        }
        if isinstance(raw_map, (list, tuple, set)):
            raw_map = {k: True for k in raw_map}
        for k, v in (raw_map or {}).items():
            res[k] = _normalize_resource_entry(k, v, cls.DEFAULT_DOC_MAX_LINES)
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
        rel_res = self._build_resource_map(
            raw.get('release_package_resources'),
            force_package_xml=True,
            default_resources=self.DEFAULT_PACKAGE_RESOURCES,
        )
        src_res = self._build_resource_map(
            raw.get('source_package_resources'),
            force_package_xml=False,
            default_resources=registry.default_source_package_resources(),
        )

        src_meta = {k: {'enabled': False} for k in registry.default_repo_metadata()}
        raw_meta = raw.get('source_repo_metadata', {})
        if isinstance(raw_meta, (list, tuple, set)):
            raw_meta = {k: True for k in raw_meta}
        for k, v in (raw_meta or {}).items():
            clean_key = k[1:] if k.startswith('_') else k
            src_meta[clean_key] = _normalize_metadata_entry(clean_key, v)

        self['release_package_resources'] = rel_res
        self['source_package_resources'] = src_res
        self['source_repo_metadata'] = src_meta
        self['fallback_src_to_doc'] = bool(
            raw.get('fallback_src_to_doc', self.DEFAULT_FALLBACK_SRC_TO_DOC)
        )
        min_update_delta_val = int(raw.get('min_update_delta', self.DEFAULT_MIN_UPDATE_DELTA))
        if strict and min_update_delta_val < 0:
            raise ValueError('min_update_delta must be >= 0, got %r' % (min_update_delta_val,))
        self['min_update_delta'] = min_update_delta_val
        failure_delta_val = raw.get('failure_retry_delta', None)
        if failure_delta_val is not None:
            failure_delta_val = int(failure_delta_val)
            if strict and failure_delta_val < 0:
                raise ValueError('failure_retry_delta must be >= 0, got %r' % (failure_delta_val,))
        self['failure_retry_delta'] = failure_delta_val
        perm_failure_delta_val = raw.get(
            'permanent_failure_retry_delta', self.DEFAULT_PERMANENT_FAILURE_RETRY_DELTA
        )
        if perm_failure_delta_val is None:
            perm_failure_delta_val = self.DEFAULT_PERMANENT_FAILURE_RETRY_DELTA
        else:
            perm_failure_delta_val = int(perm_failure_delta_val)
            if strict and perm_failure_delta_val < 0:
                raise ValueError(
                    'permanent_failure_retry_delta must be >= 0, got %r'
                    % (perm_failure_delta_val,)
                )
        self['permanent_failure_retry_delta'] = perm_failure_delta_val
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

    def get_release_resource_max_lines(self, filepath, default=DEFAULT_DOC_MAX_LINES):
        if not get_resource_registry().resource_supports_max_lines(filepath):
            return None
        entry = self['release_package_resources'].get(filepath, {})
        return entry.get('max_lines', default)

    def enabled_release_resources(self):
        enabled = [k for k, v in self['release_package_resources'].items() if v.get('enabled')]
        if 'package.xml' in enabled:
            enabled.remove('package.xml')
        return ['package.xml'] + enabled

    def is_source_resource_enabled(self, filepath):
        return bool(self['source_package_resources'].get(filepath, {}).get('enabled', False))

    def get_source_resource_max_lines(self, filepath, default=DEFAULT_DOC_MAX_LINES):
        if not get_resource_registry().resource_supports_max_lines(filepath):
            return None
        entry = self['source_package_resources'].get(filepath, {})
        return entry.get('max_lines', default)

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
            cfg = cls.extended() if include_source else cls.minimal()
        elif isinstance(config, cls):
            cfg = cls(config.to_dict())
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
        if min_update_delta is not None:
            min_update_delta_val = int(min_update_delta)
            if min_update_delta_val < 0:
                raise ValueError('min_update_delta must be >= 0, got %r' % (min_update_delta,))
            cfg['min_update_delta'] = min_update_delta_val
        if failure_retry_delta is not None:
            failure_retry_delta_val = int(failure_retry_delta)
            if failure_retry_delta_val < 0:
                raise ValueError(
                    'failure_retry_delta must be >= 0, got %r' % (failure_retry_delta,)
                )
            cfg['failure_retry_delta'] = failure_retry_delta_val
        if permanent_failure_retry_delta is not None:
            perm_delta_val = int(permanent_failure_retry_delta)
            if perm_delta_val < 0:
                raise ValueError(
                    'permanent_failure_retry_delta must be >= 0, got %r'
                    % (permanent_failure_retry_delta,)
                )
            cfg['permanent_failure_retry_delta'] = perm_delta_val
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


yaml.SafeDumper.add_representer(CacheConfig, yaml.SafeDumper.represent_dict)

MINIMAL_CACHE_CONFIG = CacheConfig.minimal()
DEFAULT_EXTENDED_CONFIG = CacheConfig.extended()



class DistributionCache(object):

    _type = 'cache'

    def __init__(self, name, data=None, distribution_file_data=None):
        assert data or distribution_file_data
        if data:
            assert 'type' in data, "Expected file type is '%s'" % DistributionCache._type
            assert data['type'] == DistributionCache._type, "Expected file type is '%s', not '%s'" % (DistributionCache._type, data['type'])

            assert 'version' in data, "Distribution cache file for '%s' lacks required version information" % name
            self.version = int(data['version'])
            assert self.version > 1, "Unable to handle '%s' format version '%d' anymore, please update your '%s' file to version '2'" % (DistributionCache._type, self.version, DistributionCache._type)
            if self.version != 2:
                from . import FormatVersionError
                raise FormatVersionError(DistributionCache._type, self.version, [2], name)

            assert 'name' in data, "Distribution cache file for '%s' lacks required name information" % name
            assert data['name'] == name, "Distribution cache file for '%s' does not match the name '%s'" % (name, data['name'])
        else:
            self.version = 2

        self._distribution_file_data = data['distribution_file'] if data else distribution_file_data
        self.distribution_file = create_distribution_file(name, self._distribution_file_data)
        self.release_package_xmls = data['release_package_xmls'] if data else {}
        self.source_repo_package_xmls = {}
        if data and 'source_repo_package_xmls' in data:
            for repo_name, repo_data in data['source_repo_package_xmls'].items():
                self.source_repo_package_xmls[repo_name] = SourceRepositoryCache(repo_data)
        self.distribution_file.source_packages = self.get_source_packages()

    def get_data(self):
        data = {}
        data['type'] = 'cache'
        data['version'] = 2
        data['name'] = self.distribution_file.name
        data['distribution_file'] = self._distribution_file_data
        data['release_package_xmls'] = self.release_package_xmls
        data['source_repo_package_xmls'] = dict([(repo_name, repo_cache.get_data())
            for repo_name, repo_cache in self.source_repo_package_xmls.items()])
        return data

    def update_distribution(self, distribution_file_data):
        # remove packages which are not in the old distribution file
        self._remove_obsolete_entries()

        # determine differences in doc and source entries
        if len(distribution_file_data) == len(self._distribution_file_data):
            for old_data, new_data in zip(self._distribution_file_data, distribution_file_data):
                if not new_data['repositories']:
                    continue
                for repo_name in sorted(new_data['repositories'].keys()):
                    repo = new_data['repositories'][repo_name]
                    for section in ['doc', 'source']:
                        if section not in repo:
                            continue
                        if repo_name in (old_data['repositories'] or []) and \
                                section in old_data['repositories'][repo_name] and \
                                old_data['repositories'][repo_name][section] == repo[section]:
                            continue
                        # section is either different or does't exist before
                        print("  - updated '%s' entry for repository '%s'" % (section, repo_name))

        self._distribution_file_data = distribution_file_data
        dist_file = create_distribution_file(self.distribution_file.name, self._distribution_file_data)

        # remove all release package xmls where the package version has changed.
        print("- removing invalid release package cache entries.")
        for pkg_name in sorted(dist_file.release_packages.keys()):
            if pkg_name not in self.distribution_file.release_packages:
                continue
            if pkg_name in self.release_package_xmls and self._get_repo_info(dist_file, pkg_name) != self._get_repo_info(self.distribution_file, pkg_name):
                logger.debug("Dropping release package XML cache for %s" % pkg_name)
                del self.release_package_xmls[pkg_name]

        # Remove all source package xmls where the devel branch is pointing to a different commit than
        # the one we have associated with our cache. This requires calling git ls-remote on all affected repos.
        if self.source_repo_package_xmls:
            print("- checking invalid source repo cache entries.")
            for repo in sorted(self.source_repo_package_xmls.keys()):
                sys.stdout.write('.')
                sys.stdout.flush()
                try:
                    source_repository = dist_file.repositories[repo].source_repository
                except (KeyError, AttributeError):
                    # The repo entry has been dropped, or the source stanza from it has been dropped,
                    # either way, remove the cache entries associated with this repository.
                    logger.debug('Unable to find source repository info for repo "%s".' % repo)
                    del self.source_repo_package_xmls[repo]
                    continue

                if ref_is_hash(source_repository.version):
                    source_hash = source_repository.version
                else:
                    result = Git().command('ls-remote', source_repository.url, source_repository.version)
                    if result['returncode'] != 0 or not result['output']:
                        # Error checking remote, or unable to find remote reference. Drop the cache entry.
                        logger.debug("Unable to check hash for branch %s of %s, dropping cache entry." % (source_repository.version, source_repository.url))
                        del self.source_repo_package_xmls[repo]
                        continue
                    # Split by line first and take the last line, to squelch any preamble output, for example
                    # a known host key validation notice.
                    source_hash = result['output'].split('\n')[-1].split('\t')[0]

                cached_hash = self.source_repo_package_xmls[repo].ref()
                if source_hash != cached_hash:
                    logger.debug('Repo "%s" has moved from %s to %s, dropping cache.' % (repo, cached_hash, source_hash))
                    del self.source_repo_package_xmls[repo]
            sys.stdout.write('\n')

        self.distribution_file = dist_file
        self.distribution_file.source_packages = self.get_source_packages()

        # remove packages which are not in the new distribution file
        self._remove_obsolete_entries()

    def get_source_packages(self):
        """ Returns dictionary mapping source package names to Package() objects. """
        package_dict = {}
        for source_repo_name, source_repo in self.source_repo_package_xmls.items():
            for pkg_name in source_repo:
                package_dict[pkg_name] = Package(pkg_name, source_repo_name)
        return package_dict

    def _get_repo_info(self, dist_file, pkg_name):
        pkg = dist_file.release_packages[pkg_name]
        repo = dist_file.repositories[pkg.repository_name].release_repository
        return (repo.version, repo.url)

    def _remove_obsolete_entries(self):
        for pkg_name in list(self.release_package_xmls.keys()):
            if pkg_name not in self.distribution_file.release_packages:
                print('- REMOVE', pkg_name)
                del self.release_package_xmls[pkg_name]
