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
import shutil
import subprocess
import threading
import time

import yaml

from . import logger
from .cache_profiler import trace_operation, trace_span
from .common import format_utc_timestamp, parse_iso_timestamp
from .distribution_file import create_distribution_file
from .fetch_reporter import report_fetch
from .manifest_provider.sanitize import (
    DOC_FILENAME_METADATA_KEYS,
    DOC_FILENAME_TO_METADATA_KEY,
    DOC_METADATA_KEYS,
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
from .source_repository_cache import SourceRepositoryCache
from .vcs import Git, normalize_git_url, ref_is_hash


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


PIGZ_COMPRESSION_LEVEL = 11


def _pigz_enabled():
    raw = os.getenv('ROSDISTRO_USE_PIGZ')
    if raw is None or raw == '':
        return True
    return raw.strip().lower() not in ('0', 'false', 'no', 'off')


def _resolve_pigz_level(pigz_level=None):
    if pigz_level is not None:
        level = int(pigz_level)
        if not (1 <= level <= 11):
            raise ValueError('pigz_level must be between 1 and 11, got %r' % (pigz_level,))
        return level
    raw = os.getenv('ROSDISTRO_PIGZ_LEVEL')
    if raw is None or raw.strip() == '':
        return PIGZ_COMPRESSION_LEVEL
    try:
        level = int(raw.strip())
    except ValueError:
        logger.warning('Invalid ROSDISTRO_PIGZ_LEVEL=%r; using default %d', raw, PIGZ_COMPRESSION_LEVEL)
        return PIGZ_COMPRESSION_LEVEL
    if not (1 <= level <= 11):
        logger.warning(
            'ROSDISTRO_PIGZ_LEVEL=%r out of range 1..11; using default %d',
            raw,
            PIGZ_COMPRESSION_LEVEL,
        )
        return PIGZ_COMPRESSION_LEVEL
    return level


def compress_gzip(data, level=9, use_pigz=None, pigz_level=None):
    """Compress *data* (bytes or UTF-8 str) into a standard gzip stream.

    When *use_pigz* is enabled (default: True unless ``ROSDISTRO_USE_PIGZ`` is
    falsey) and ``pigz`` is found on ``PATH``, runs ``pigz -<pigz_level>``
    (default ``ROSDISTRO_PIGZ_LEVEL`` or ``11``, Zopfli) for extra compression
    while producing standard RFC 1952 ``.gz`` output. Falls back seamlessly to
    stdlib ``gzip`` when ``pigz`` is unavailable or fails.
    """
    if isinstance(data, str):
        data = data.encode('utf-8')
    should_use_pigz = _pigz_enabled() if use_pigz is None else bool(use_pigz)
    if should_use_pigz:
        effective_pigz_level = _resolve_pigz_level(pigz_level)
        pigz_bin = shutil.which('pigz')
        if pigz_bin:
            try:
                proc = subprocess.run(
                    [pigz_bin, '-%d' % effective_pigz_level, '-n', '-c'],
                    input=data,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    return proc.stdout
                err_msg = proc.stderr.decode('utf-8', errors='replace').strip() if proc.stderr else ''
                logger.warning(
                    'pigz -%d failed (exit=%d%s); falling back to Python gzip',
                    effective_pigz_level,
                    proc.returncode,
                    (': ' + err_msg) if err_msg else '',
                )
            except (OSError, ValueError) as e:
                logger.warning('pigz execution failed (%s); falling back to Python gzip', e)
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


def _resolve_git_remote_ref_details(url, version):
    clone_url = normalize_git_url(url)
    try:
        result = run_git_with_backoff(
            lambda: Git().command('ls-remote', clone_url, version),
            url,
            sleep_fn=time.sleep,
        )
    except HostRateLimitError as e:
        return None, str(e), {'returncode': 1, 'output': '', 'error': str(e), 'rate_limited': True}
    output = result.get('output') or ''
    if result['returncode'] != 0 or not output.strip():
        error_msg = result.get('error') if result['returncode'] != 0 else None
        return None, error_msg, result
    # Split by line first and take the last line, to squelch any preamble output, for example
    # a known host key validation notice.
    return output.rstrip().split('\n')[-1].split('\t')[0], None, result


def resolve_git_remote_ref(url, version):
    """Resolve a git remote branch or tag reference to its commit hash via ``git ls-remote``.

    Returns ``(remote_hash, error_msg)`` where ``remote_hash`` is a non-empty string on success,
    or ``None`` on failure.
    """
    remote_hash, error_msg, _ = _resolve_git_remote_ref_details(url, version)
    return remote_hash, error_msg


def _utc_now():
    """Return the current timezone-aware UTC datetime."""
    return datetime.datetime.now(datetime.timezone.utc)


def _to_utc_datetime(timestamp):
    """Convert a naive (assumed local timezone) or aware datetime to UTC."""
    if timestamp is None:
        return None
    if timestamp.tzinfo is not None:
        return timestamp.astimezone(datetime.timezone.utc)
    try:
        return timestamp.astimezone(datetime.timezone.utc)
    except (OSError, OverflowError, ValueError):
        return timestamp.replace(tzinfo=datetime.timezone.utc)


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


def _effective_source_repo(dist_file, repo_name, fallback_src_to_doc):
    repo_entry = dist_file.repositories.get(repo_name)
    if repo_entry is None:
        return None
    if repo_entry.source_repository is not None or not fallback_src_to_doc:
        return repo_entry.source_repository
    return repo_entry.doc_repository


def _is_source_entry_complete(repo_cache, target_config):
    from .manifest_provider.tree import PACKAGE_ASSET_LIST_RESOURCES, PACKAGE_DICT_RESOURCES
    enabled_resources = target_config.enabled_source_resources()
    required_assets = [r for r in enabled_resources if r in PACKAGE_ASSET_LIST_RESOURCES]
    required_defs = [r for r in enabled_resources if r in PACKAGE_DICT_RESOURCES]
    require_pkg_xml = target_config.is_source_resource_enabled('package.xml')
    for pkg_name in repo_cache:
        pkg_data = repo_cache[pkg_name]
        if not isinstance(pkg_data, dict):
            return False
        if require_pkg_xml and not (isinstance(pkg_data.get('package.xml'), str) and pkg_data['package.xml']):
            return False
        for asset_key in required_assets:
            if asset_key not in pkg_data or not isinstance(pkg_data[asset_key], list):
                return False
        for def_key in required_defs:
            if def_key not in pkg_data or not isinstance(pkg_data[def_key], dict):
                return False
    return True


class _SourceCandidate(object):
    __slots__ = ('source', 'priority', 'repo_cache', 'branch_matches', 'complete')

    def __init__(self, source, priority, repo_cache, branch_matches, complete=True):
        self.source = source
        self.priority = priority
        self.repo_cache = repo_cache
        self.branch_matches = branch_matches
        self.complete = complete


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


NO_MAX_LINES_RESOURCES = (
    'package.xml',
    'launch_files',
    'msg_files',
    'srv_files',
    'action_files',
    'msg_definitions',
    'srv_definitions',
    'action_definitions',
    'plugin_definitions',
    'launch_summaries',
)


def _normalize_resource_entry(name, raw_value, default_max_lines=100):
    if isinstance(raw_value, bool):
        entry = {'enabled': raw_value}
        if name not in NO_MAX_LINES_RESOURCES and default_max_lines is not None:
            entry['max_lines'] = default_max_lines
        return entry
    if isinstance(raw_value, int):
        entry = {'enabled': True}
        if name not in NO_MAX_LINES_RESOURCES:
            entry['max_lines'] = raw_value
        return entry
    if isinstance(raw_value, dict):
        entry = {'enabled': bool(raw_value.get('enabled', True))}
        if name not in NO_MAX_LINES_RESOURCES:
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
    DEFAULT_PACKAGE_RESOURCES = ('package.xml', 'README.md', 'CHANGELOG.rst')
    DEFAULT_SOURCE_PACKAGE_RESOURCES = (
        'package.xml',
        'README.md',
        'CHANGELOG.rst',
        'launch_files',
        'msg_files',
        'srv_files',
        'action_files',
        'msg_definitions',
        'srv_definitions',
        'action_definitions',
        'plugin_definitions',
        'launch_summaries',
    )
    DEFAULT_REPO_METADATA = (
        'stars',
        'description',
        'tags',
        'last_commit_time',
        'contributing',
        'readme',
    )
    VALID_CONFIG_KEYS = {
        'release_package_resources',
        'source_package_resources',
        'source_repo_metadata',
        'fallback_src_to_doc',
        'min_update_delta',
        'failure_retry_delta',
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

        rel_res = self._build_resource_map(
            raw.get('release_package_resources'),
            force_package_xml=True,
            default_resources=self.DEFAULT_PACKAGE_RESOURCES,
        )
        src_res = self._build_resource_map(
            raw.get('source_package_resources'),
            force_package_xml=False,
            default_resources=self.DEFAULT_SOURCE_PACKAGE_RESOURCES,
        )

        src_meta = {k: {'enabled': False} for k in self.DEFAULT_REPO_METADATA}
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
        self['failure_retry_delta'] = (
            int(failure_delta_val) if failure_delta_val is not None else None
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
        if filepath in NO_MAX_LINES_RESOURCES:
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
        if filepath in NO_MAX_LINES_RESOURCES:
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
        clean_key = DOC_FILENAME_TO_METADATA_KEY.get(clean_key, clean_key)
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
        return cls({
            'release_package_resources': {k: True for k in cls.DEFAULT_PACKAGE_RESOURCES},
            'source_package_resources': {k: True for k in cls.DEFAULT_SOURCE_PACKAGE_RESOURCES},
            'source_repo_metadata': {k: True for k in cls.DEFAULT_REPO_METADATA},
            'rosdep': True,
        })

    @classmethod
    def from_file(cls, path):
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f.read()) or {}
        return cls(data)

    @classmethod
    def from_input(cls, config=None, include_source=False, limit=None, min_update_delta=None):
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
        # Infer crawled resources from Format 3 data when 'config' was omitted
        if isinstance(data.get('repositories'), dict):
            for repo_entry in data['repositories'].values():
                if not isinstance(repo_entry, dict):
                    continue
                meta = repo_entry.get('metadata')
                if isinstance(meta, dict):
                    for k in meta:
                        if k not in ('ref', 'last_update_time', 'truncation') and k not in DOC_FILENAME_METADATA_KEYS:
                            cfg['source_repo_metadata'][k] = {'enabled': True}
                packages = repo_entry.get('packages')
                if isinstance(packages, dict):
                    for pkg_entry in packages.values():
                        if not isinstance(pkg_entry, dict):
                            continue
                        rel_pkg = pkg_entry.get('release')
                        if isinstance(rel_pkg, dict):
                            for res_key in rel_pkg:
                                if res_key not in ('version', 'truncation', TRUNCATION_KEY):
                                    cfg['release_package_resources'][res_key] = _normalize_resource_entry(
                                        res_key, True, cls.DEFAULT_DOC_MAX_LINES
                                    )
                        src_pkg = pkg_entry.get('source')
                        if isinstance(src_pkg, dict):
                            for res_key in src_pkg:
                                if res_key not in ('package_path', 'truncation', TRUNCATION_KEY):
                                    cfg['source_package_resources'][res_key] = _normalize_resource_entry(
                                        res_key, True, cls.DEFAULT_DOC_MAX_LINES
                                    )
        if data.get('rosdep_resources'):
            cfg['rosdep']['enabled'] = True
        return cfg


yaml.SafeDumper.add_representer(CacheConfig, yaml.SafeDumper.represent_dict)

MINIMAL_CACHE_CONFIG = CacheConfig.minimal()
DEFAULT_EXTENDED_CONFIG = CacheConfig.extended()


class _ReleasePackageXmlsView(dict):
    """Live dict view over DistributionCache.release_resources[pkg]['package.xml']
    preserving backwards compatibility for callers accessing cache.release_package_xmls.
    """

    def __init__(self, release_resources):
        self._release_resources = release_resources
        super(_ReleasePackageXmlsView, self).__init__(
            (pkg_name, pkg_data['package.xml'])
            for pkg_name, pkg_data in release_resources.items()
            if isinstance(pkg_data, dict) and pkg_data.get('package.xml') is not None
        )

    def __setitem__(self, pkg_name, xml_str):
        super(_ReleasePackageXmlsView, self).__setitem__(pkg_name, xml_str)
        if pkg_name not in self._release_resources or not isinstance(self._release_resources[pkg_name], dict):
            self._release_resources[pkg_name] = {}
        self._release_resources[pkg_name]['package.xml'] = xml_str

    def __delitem__(self, pkg_name):
        super(_ReleasePackageXmlsView, self).__delitem__(pkg_name)
        if pkg_name in self._release_resources and 'package.xml' in self._release_resources[pkg_name]:
            del self._release_resources[pkg_name]['package.xml']
            if not self._release_resources[pkg_name]:
                del self._release_resources[pkg_name]

    def update(self, *args, **kwargs):
        for k, v in dict(*args, **kwargs).items():
            self[k] = v

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def pop(self, key, *args):
        if key in self:
            val = self[key]
            del self[key]
            return val
        if args:
            return args[0]
        raise KeyError(key)

    def popitem(self):
        key, val = super(_ReleasePackageXmlsView, self).popitem()
        if key in self._release_resources and 'package.xml' in self._release_resources[key]:
            del self._release_resources[key]['package.xml']
            if not self._release_resources[key]:
                del self._release_resources[key]
        return key, val

    def clear(self):
        for key in list(self.keys()):
            del self[key]


yaml.SafeDumper.add_representer(_ReleasePackageXmlsView, yaml.SafeDumper.represent_dict)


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
        if k in (TRUNCATION_KEY, 'truncation'):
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
    """Normalize ``rosdep_resources`` for Format 3 JSON (string keys + ``last_update_time``)."""
    out = _ensure_str_keys(copy.deepcopy(rosdep_resources))
    if '_last_update_time' in out:
        legacy_ts = out.pop('_last_update_time')
        out.setdefault('last_update_time', legacy_ts)
    ts = out.get('last_update_time')
    if isinstance(ts, str) and parse_iso_timestamp(ts) is not None:
        out['last_update_time'] = format_utc_timestamp(ts, strip_microseconds=True)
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
        if '_last_update_time' in self.rosdep_resources and 'last_update_time' not in self.rosdep_resources:
            self.rosdep_resources['last_update_time'] = self.rosdep_resources.pop('_last_update_time')
        self._session_failed_release_packages = set()
        self._session_failed_source_repos = set()
        self._lock = threading.RLock()
        self.distribution_file.source_packages = self.get_source_packages()

        self._config_inferred = (
            inbound_version == 3
            and config is None
            and data is not None
            and not isinstance(data.get('config'), dict)
        )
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
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.__dict__.setdefault('distribution_type', None)
        self.__dict__.setdefault('distribution_status', None)
        self.__dict__.setdefault('python_version', None)
        self.__dict__.setdefault('generated_at', None)
        self.__dict__.setdefault('_config_inferred', False)
        self.__dict__.setdefault('_rosdep_merge_candidates', None)
        self.__dict__.setdefault('failed_release_packages', {})
        self.__dict__.setdefault('_session_failed_release_packages', set())
        self.__dict__.setdefault('failed_source_repos', {})
        self.__dict__.setdefault('_session_failed_source_repos', set())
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
        ts = format_utc_timestamp(failed_at)
        entry = {
            'url': str(url),
            'version': version,
            'failed_at': ts,
            'permanent': bool(permanent),
        }
        if tag is not None:
            entry['tag'] = str(tag)
        if error is not None:
            error_str = str(error)
            if len(error_str) > 500:
                error_str = error_str[:497] + '...'
            entry['error'] = error_str
        session_key = self._release_failure_session_key(pkg_name, url, version, tag)
        with self._lock:
            self._session_failed_release_packages.add(session_key)
            self.failed_release_packages[pkg_name] = entry

    def clear_release_package_failure(self, pkg_name, url=None, version=None, tag=None):
        """Clear any cached release failure record for *pkg_name*."""
        with self._lock:
            self.failed_release_packages.pop(pkg_name, None)
            if url is not None:
                session_key = self._release_failure_session_key(pkg_name, url, version, tag)
                self._session_failed_release_packages.discard(session_key)

    def is_release_package_failed(self, pkg_name, url, version=None, tag=None, now=None):
        """Return True if *(pkg_name, url, version, tag)* failed earlier in this run or within TTL."""
        session_key = self._release_failure_session_key(pkg_name, url, version, tag)
        with self._lock:
            if session_key in self._session_failed_release_packages:
                return True
            entry = self.failed_release_packages.get(pkg_name)
        if not isinstance(entry, dict):
            return False
        if entry.get('url') != url or entry.get('version') != version:
            return False
        if tag is not None and entry.get('tag') is not None and entry.get('tag') != tag:
            return False
        retry_delta = self.config.failure_retry_delta
        if retry_delta <= 0:
            return False
        failed_at = self._parse_timestamp(entry.get('failed_at'))
        if failed_at is None:
            return False
        return _age_seconds(failed_at, now=now) < retry_delta

    def record_source_repo_failure(
        self, repo_name, url, version=None, error=None, permanent=False, failed_at=None
    ):
        """Record a failed source repository fetch for within-run and cross-run negative caching."""
        ts = format_utc_timestamp(failed_at)
        entry = {
            'url': str(url),
            'version': version,
            'failed_at': ts,
            'permanent': bool(permanent),
        }
        if error is not None:
            error_str = str(error)
            if len(error_str) > 500:
                error_str = error_str[:497] + '...'
            entry['error'] = error_str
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
        with self._lock:
            if (url, version) in self._session_failed_source_repos:
                return True
            entry = self.failed_source_repos.get(repo_name)
        if not isinstance(entry, dict):
            return False
        if entry.get('url') != url or entry.get('version') != version:
            return False
        retry_delta = self.config.failure_retry_delta
        if retry_delta <= 0:
            return False
        failed_at = self._parse_timestamp(entry.get('failed_at'))
        if failed_at is None:
            return False
        return _age_seconds(failed_at, now=now) < retry_delta

    @staticmethod
    def _should_record_ls_remote_failure(source_repository, result):
        """Return True when a failed git ls-remote should suppress retrying in the same run."""
        if result.get('rate_limited'):
            return False
        if result.get('timed_out'):
            return True
        if result.get('returncode', 0) == 0 and not result.get('output'):
            return True
        try:
            server, _ = source_repository.get_url_parts()
        except RuntimeError:
            return True
        if server.endswith('github.com') and (
            os.getenv('GITHUB_TOKEN') or (os.getenv('GITHUB_USER') and os.getenv('GITHUB_PASSWORD'))
        ):
            return False
        gitlab_server = os.getenv('ROSDISTRO_GITLAB_SERVER')
        if (
            (server.endswith('gitlab.com') or (gitlab_server and server == gitlab_server))
            and os.getenv('GITLAB_PRIVATE_TOKEN')
        ):
            return False
        return True

    @staticmethod
    def _source_repo_needs_recrawl(
        repo_cache, config_has_provenance, increased_res, increased_meta,
    ):
        for m in increased_meta:
            meta_key = '_' + m
            val = repo_cache._data.get(meta_key)
            if isinstance(val, str) and (
                not config_has_provenance or get_truncation_entry(repo_cache._data, meta_key) is not None
            ):
                return True
        for pkg_name, pkg_entry in repo_cache._data.items():
            if pkg_name.startswith('_') or not isinstance(pkg_entry, dict):
                continue
            for r in increased_res:
                val = pkg_entry.get(r)
                if isinstance(val, str) and (
                    not config_has_provenance or get_truncation_entry(pkg_entry, r) is not None
                ):
                    return True
        return False

    def apply_config(self, new_config):
        """Apply a new CacheConfig to an existing (warm) cache, invalidating or stripping
        entries whose configuration changed so subsequent generation fetches newly enabled
        or resized resources cleanly.
        """
        new_cfg = CacheConfig.from_input(new_config)
        old_cfg = self.config
        config_has_provenance = not getattr(self, '_config_inferred', False)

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
                if key in NO_MAX_LINES_RESOURCES:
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
                    if isinstance(pkg_data[key], str) and (
                        not config_has_provenance or get_truncation_entry(pkg_data, key) is not None
                    ):
                        del pkg_data[key]
                        set_truncation_entry(pkg_data, key, None)
            _prune_truncation_map(pkg_data)
        if 'package.xml' not in enabled_rel:
            self.failed_release_packages = {}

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
                    if r in NO_MAX_LINES_RESOURCES:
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
                    if m not in DOC_METADATA_KEYS:
                        continue
                    old_max = old_cfg.get_source_metadata_max_lines(m)
                    new_max = new_cfg.get_source_metadata_max_lines(m)
                    if _max_lines_decreased(old_max, new_max):
                        decreased_meta[m] = new_max
                    elif _max_lines_increased(old_max, new_max):
                        increased_meta.add(m)

                for repo_name in list(self.source_repo_resources.keys()):
                    repo_cache = self.source_repo_resources[repo_name]
                    if self._source_repo_needs_recrawl(
                        repo_cache, config_has_provenance, increased_res, increased_meta,
                    ):
                        del self.source_repo_resources[repo_name]
                        continue

                    for m, new_max in decreased_meta.items():
                        _downsize_doc_entry(repo_cache._data, '_' + m, new_max)

                    for key in list(repo_cache._data.keys()):
                        if key.startswith('_'):
                            meta_name = key[1:]
                            effective_meta = DOC_FILENAME_TO_METADATA_KEY.get(meta_name, meta_name)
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
        self._config_inferred = False
        self.config = new_cfg

    @property
    def release_package_xmls(self):
        return _ReleasePackageXmlsView(self.release_resources)

    @release_package_xmls.setter
    def release_package_xmls(self, mapping):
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
                    return filepath in repo_cache[pkg_name] or self.config.is_source_resource_enabled(filepath)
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
            for _, pkg_data in repo_cache.items():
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
        data['release_package_xmls'] = dict([
            (pkg_name, pkg_data['package.xml'])
            for pkg_name, pkg_data in self.release_resources.items()
            if isinstance(pkg_data, dict) and pkg_data.get('package.xml') is not None
        ])
        if include_source:
            data['source_repo_package_xmls'] = dict([
                (repo_name, repo_cache.get_data(version=2))
                for repo_name, repo_cache in self.source_repo_resources.items()
            ])
        else:
            data['source_repo_package_xmls'] = {}
        return data

    def get_data(self, version=3, include_source=False):
        if version == 2:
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

        release_pkgs_by_repo = {}
        for pkg_name, pkg_data in self.release_resources.items():
            if not isinstance(pkg_data, dict):
                continue
            if isinstance(pkg_data.get(TRUNCATION_KEY), dict) and not pkg_data[TRUNCATION_KEY]:
                del pkg_data[TRUNCATION_KEY]
            rel_pkg = self.distribution_file.release_packages.get(pkg_name)
            if rel_pkg is not None:
                owner_repo = rel_pkg.repository_name
            elif pkg_name in source_pkg_to_repo:
                owner_repo = source_pkg_to_repo[pkg_name]
            else:
                owner_repo = pkg_name
            release_pkgs_by_repo.setdefault(owner_repo, {})[pkg_name] = pkg_data

        failed_release_pkgs_by_repo = {}
        for pkg_name, fail_entry in self.failed_release_packages.items():
            if not isinstance(fail_entry, dict):
                continue
            rel_pkg = self.distribution_file.release_packages.get(pkg_name)
            if rel_pkg is not None:
                owner_repo = rel_pkg.repository_name
            elif pkg_name in source_pkg_to_repo:
                owner_repo = source_pkg_to_repo[pkg_name]
            else:
                owner_repo = pkg_name
            failed_release_pkgs_by_repo.setdefault(owner_repo, {})[pkg_name] = fail_entry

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
                    packages.setdefault(pkg_name, {})['source'] = _export_package_resources(repo_cache[pkg_name])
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

    @staticmethod
    def _get_release_identity(dist_file, pkg_name):
        pkg = dist_file.release_packages.get(pkg_name)
        if pkg is None:
            return None
        repo_entry = dist_file.repositories.get(pkg.repository_name)
        if repo_entry is None or repo_entry.release_repository is None:
            return None
        repo = repo_entry.release_repository
        try:
            tag = repo.get_release_tag(pkg_name) if repo.version is not None else None
        except KeyError:
            tag = None
        return (repo.type, repo.url, repo.version, tag)

    @staticmethod
    def _candidate_sort_key(cand):
        ts = _to_utc_datetime(cand.repo_cache.last_update_time())
        has_ts = 1 if ts is not None else 0
        ts_val = ts.timestamp() if ts is not None else float('-inf')
        return (1 if cand.complete else 0, has_ts, ts_val, -cand.priority)

    def _prepare_secondary_caches(self, secondary_caches):
        prepared = []
        if not secondary_caches:
            return prepared
        raw_items = list(secondary_caches)
        for idx, item in enumerate(raw_items):
            if isinstance(item, tuple) and len(item) == 2:
                label, sec_cache = item
            else:
                label = 'remote' if len(raw_items) == 1 else ('remote_%d' % (idx + 1))
                sec_cache = item
            if not isinstance(sec_cache, DistributionCache) or sec_cache is self:
                continue
            if sec_cache.config != self.config or getattr(sec_cache, '_config_inferred', False):
                sec_copy = copy.deepcopy(sec_cache)
                sec_copy.apply_config(self.config)
                sec_cache = sec_copy
            prepared.append((str(label), sec_cache))
        return prepared

    def _validate_and_merge_release_resources(self, dist_file, prepared_secondaries):
        dist_name = self.distribution_file.name
        rel_start = time.perf_counter()
        total_release_pkgs = len(dist_file.release_packages.keys())
        dropped_count = 0
        new_count = 0
        kept_count = 0
        source_counts = {}
        merged_count = 0
        has_secondary = bool(prepared_secondaries)
        enabled_rel = self.config.enabled_release_resources()

        def _is_entry_valid(cand_cache, pkg_name, target_identity):
            pkg_data = cand_cache.release_resources.get(pkg_name)
            if not isinstance(pkg_data, dict):
                return False
            if pkg_name not in cand_cache.distribution_file.release_packages:
                return False
            cand_identity = self._get_release_identity(cand_cache.distribution_file, pkg_name)
            if cand_identity != target_identity:
                return False
            target_version = target_identity[2]
            cached_version = pkg_data.get('version')
            if cached_version is not None and target_version is not None and cached_version != target_version:
                return False
            return True

        with trace_operation('cache:validate_release', target=dist_name):
            for pkg_name in sorted(dist_file.release_packages.keys()):
                target_identity = self._get_release_identity(dist_file, pkg_name)
                target_version = target_identity[2] if target_identity is not None else None
                in_old_dist = pkg_name in self.distribution_file.release_packages
                self_valid = (
                    target_identity is not None and _is_entry_valid(self, pkg_name, target_identity)
                )

                if not has_secondary:
                    if not in_old_dist:
                        logger.debug("Skipping %s because not in the distro." % pkg_name)
                        self.release_resources.pop(pkg_name, None)
                        new_count += 1
                        continue
                    if pkg_name in self.release_resources and not self_valid:
                        logger.debug("Dropping release resources package cache for %s" % pkg_name)
                        dropped_count += 1
                        del self.release_resources[pkg_name]
                    elif pkg_name in self.release_resources:
                        kept_count += 1
                    continue

                valid_secs = []
                if target_identity is not None and target_version is not None:
                    for label, sec_cache in prepared_secondaries:
                        if _is_entry_valid(sec_cache, pkg_name, target_identity):
                            valid_secs.append((label, sec_cache.release_resources[pkg_name]))

                if not self_valid:
                    had_local_stale = pkg_name in self.release_resources
                    if had_local_stale:
                        logger.debug("Dropping release resources package cache for %s" % pkg_name)
                        del self.release_resources[pkg_name]
                    if valid_secs:
                        merged_pkg = {'version': target_version}
                        has_any_resource = False
                        winning_labels = set()
                        for res_key in enabled_rel:
                            chosen_label = None
                            chosen_pkg = None
                            for label, sec_pkg in valid_secs:
                                if res_key == 'package.xml':
                                    if isinstance(sec_pkg.get('package.xml'), str) and sec_pkg['package.xml']:
                                        chosen_label, chosen_pkg = label, sec_pkg
                                        break
                                elif res_key in sec_pkg:
                                    if sec_pkg[res_key] is not None:
                                        chosen_label, chosen_pkg = label, sec_pkg
                                        break
                                    if chosen_pkg is None:
                                        chosen_label, chosen_pkg = label, sec_pkg
                            if chosen_pkg is not None:
                                merged_pkg[res_key] = copy.deepcopy(chosen_pkg[res_key])
                                set_truncation_entry(
                                    merged_pkg, res_key, get_truncation_entry(chosen_pkg, res_key)
                                )
                                has_any_resource = True
                                winning_labels.add(chosen_label)
                        if has_any_resource:
                            self.release_resources[pkg_name] = merged_pkg
                            kept_count += 1
                            if len(winning_labels) == 1:
                                only_label = next(iter(winning_labels))
                                source_counts[only_label] = source_counts.get(only_label, 0) + 1
                            else:
                                merged_count += 1
                        elif had_local_stale or any(pkg_name in sc.release_resources for _, sc in prepared_secondaries):
                            dropped_count += 1
                        else:
                            new_count += 1
                    else:
                        had_any_stale = had_local_stale or any(
                            pkg_name in sc.release_resources for _, sc in prepared_secondaries
                        )
                        if had_any_stale:
                            dropped_count += 1
                        else:
                            new_count += 1
                else:
                    self_pkg = self.release_resources[pkg_name]
                    filled_from_sec = False
                    if valid_secs:
                        for res_key in enabled_rel:
                            if res_key == 'package.xml':
                                self_has = isinstance(self_pkg.get('package.xml'), str) and bool(self_pkg['package.xml'])
                                self_is_none = False
                            else:
                                self_has = res_key in self_pkg
                                self_is_none = self_has and self_pkg[res_key] is None
                            if not self_has or self_is_none:
                                chosen_pkg = None
                                for _, sec_pkg in valid_secs:
                                    if res_key == 'package.xml':
                                        if isinstance(sec_pkg.get('package.xml'), str) and sec_pkg['package.xml']:
                                            chosen_pkg = sec_pkg
                                            break
                                    elif res_key in sec_pkg:
                                        if sec_pkg[res_key] is not None:
                                            chosen_pkg = sec_pkg
                                            break
                                        if not self_has and chosen_pkg is None:
                                            chosen_pkg = sec_pkg
                                if chosen_pkg is not None:
                                    self_pkg[res_key] = copy.deepcopy(chosen_pkg[res_key])
                                    set_truncation_entry(
                                        self_pkg, res_key, get_truncation_entry(chosen_pkg, res_key)
                                    )
                                    filled_from_sec = True
                    if target_version is not None and 'version' not in self_pkg:
                        self_pkg['version'] = target_version
                    kept_count += 1
                    if filled_from_sec:
                        merged_count += 1
                    else:
                        source_counts['local'] = source_counts.get('local', 0) + 1

        rel_dur = time.perf_counter() - rel_start
        if has_secondary:
            extra_parts = [
                '%s=%d' % (lbl, source_counts.get(lbl, 0))
                for lbl in (['local'] + [lbl for lbl, _ in prepared_secondaries])
            ]
            extra_parts.append('merged=%d' % merged_count)
            print(
                '- validated %d release package cache entries (kept=%d, dropped=%d, new=%d, %s, %.2fs)'
                % (total_release_pkgs, kept_count, dropped_count, new_count, ', '.join(extra_parts), rel_dur),
                flush=True,
            )
        else:
            print(
                '- validated %d release package cache entries (kept=%d, dropped=%d, new=%d, %.2fs)'
                % (total_release_pkgs, kept_count, dropped_count, new_count, rel_dur),
                flush=True,
            )

    def _collect_source_candidates(self, dist_file, prepared_secondaries):
        """Collect per-repo source cache candidates across ``self`` and *prepared_secondaries*."""
        url_indexes = {}

        def _get_url_index(cache_obj):
            cid = id(cache_obj)
            idx = url_indexes.get(cid)
            if idx is None:
                idx = {}
                fallback = cache_obj.config.fallback_src_to_doc
                for r_name, rc in (cache_obj.source_repo_resources or {}).items():
                    if not isinstance(rc, SourceRepositoryCache):
                        continue
                    old_repo = _effective_source_repo(cache_obj.distribution_file, r_name, fallback)
                    if old_repo is None or not old_repo.url:
                        continue
                    idx.setdefault((old_repo.type, old_repo.url), []).append((r_name, old_repo, rc))
                url_indexes[cid] = idx
            return idx

        def _find_in_cache(cache_obj, label, priority, repo_name, target_repo):
            direct = (cache_obj.source_repo_resources or {}).get(repo_name)
            if isinstance(direct, SourceRepositoryCache):
                old_repo = _effective_source_repo(
                    cache_obj.distribution_file, repo_name, cache_obj.config.fallback_src_to_doc
                )
                if old_repo is not None:
                    if old_repo.type == target_repo.type and old_repo.url == target_repo.url:
                        return [
                            _SourceCandidate(
                                label,
                                priority,
                                direct,
                                branch_matches=(old_repo.version == target_repo.version),
                                complete=_is_source_entry_complete(direct, self.config),
                            )
                        ]
                elif cache_obj is self and not prepared_secondaries:
                    return [
                        _SourceCandidate(
                            label,
                            priority,
                            direct,
                            branch_matches=False,
                            complete=_is_source_entry_complete(direct, self.config),
                        )
                    ]

            # Fallback by (type, url) to handle renamed repositories in distribution.yaml
            if target_repo.url:
                matches = _get_url_index(cache_obj).get((target_repo.type, target_repo.url), ())
                if matches:
                    return [
                        _SourceCandidate(
                            label,
                            priority,
                            rc,
                            branch_matches=(old_repo.version == target_repo.version),
                            complete=_is_source_entry_complete(rc, self.config),
                        )
                        for _, old_repo, rc in matches
                    ]
            return []

        all_sources = [('local', 0, self)] + [
            (label, idx + 1, sec_cache) for idx, (label, sec_cache) in enumerate(prepared_secondaries)
        ]
        candidates_by_repo = {}

        # Include all existing local entries so obsolete/URL-changed entries are validated & dropped cleanly
        for repo_name in self.source_repo_resources.keys():
            candidates_by_repo[repo_name] = []

        for repo_name in dist_file.repositories.keys():
            target_repo = _effective_source_repo(dist_file, repo_name, self.config.fallback_src_to_doc)
            if target_repo is None:
                continue
            cands = []
            for label, priority, cache_obj in all_sources:
                cands.extend(_find_in_cache(cache_obj, label, priority, repo_name, target_repo))
            if cands:
                candidates_by_repo[repo_name] = cands

        return candidates_by_repo

    def _store_winning_source_candidate(self, repo, winner, refresh_time=False):
        with self._lock:
            existing = self.source_repo_resources.get(repo)
            if winner.source == 'local' and winner.repo_cache is existing:
                entry = existing
            else:
                entry = copy.deepcopy(winner.repo_cache)
                self.source_repo_resources[repo] = entry
            if refresh_time:
                entry.set_last_update_time(_utc_now())

    def _validate_source_repo_candidates(
        self, dist_file, repo, candidates, min_update_delta, known_remote_refs,
        ref_locks=None, graphql_resolved_keys=None,
    ):
        """Validate candidate cached source repo entries for *repo*.

        Returns ``(fetch_type, status, winner_source)``.
        """
        source_repository = _effective_source_repo(dist_file, repo, self.config.fallback_src_to_doc)
        if not source_repository or not candidates:
            logger.debug('Unable to find valid source repository info for repo "%s".' % repo)
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            return 'obsolete', 'dropped', None

        ref_key = (source_repository.url, source_repository.version)
        with self._lock:
            can_use_known = (
                known_remote_refs is not None
                and source_repository.type == 'git'
                and source_repository.version is not None
            )
            has_known_key = can_use_known and ref_key in known_remote_refs
            known_hash = known_remote_refs.get(ref_key) if can_use_known else None

        if source_repository.version and ref_is_hash(source_repository.version):
            target_sha = source_repository.version
            matching = [c for c in candidates if c.repo_cache.ref() == target_sha]
            if matching:
                winner = max(matching, key=self._candidate_sort_key)
                self._store_winning_source_candidate(repo, winner, refresh_time=False)
                return 'pinned_hash', 'kept', winner.source
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            return 'pinned_hash', 'dropped', None

        if known_hash is not None:
            fetch_type = (
                'github_graphql'
                if graphql_resolved_keys and ref_key in graphql_resolved_keys
                else 'known_remote_ref'
            )
            matching = [c for c in candidates if c.repo_cache.ref() == known_hash]
            if matching:
                winner = max(matching, key=self._candidate_sort_key)
                self._store_winning_source_candidate(repo, winner, refresh_time=True)
                return fetch_type, 'kept', winner.source
            logger.debug('Repo "%s" has moved to %s, dropping cache.' % (repo, known_hash))
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            return fetch_type, 'dropped', None

        if min_update_delta > 0:
            now = _utc_now()
            fresh = [
                c for c in candidates
                if c.branch_matches
                and c.repo_cache.last_update_time() is not None
                and _age_seconds(c.repo_cache.last_update_time(), now=now) < min_update_delta
            ]
            if fresh:
                winner = max(fresh, key=self._candidate_sort_key)
                self._store_winning_source_candidate(repo, winner, refresh_time=False)
                return 'ttl_skip', 'kept', winner.source

        if source_repository.type != 'git' or not source_repository.version:
            logger.debug(
                'Unable to check hash for non-git or unversioned repo "%s", dropping cache entry.' % repo
            )
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            return 'non_git_or_unversioned', 'dropped', None

        if has_known_key:
            logger.warning(
                "Unable to check hash for branch %s of %s, dropping cache entry." %
                (source_repository.version, source_repository.url))
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            if self._should_record_ls_remote_failure(source_repository, {'returncode': 1}):
                self.record_source_repo_failure(
                    repo,
                    source_repository.url,
                    source_repository.version,
                    error='Remote reference "%s" unavailable in %s' % (
                        source_repository.version, source_repository.url
                    ),
                    permanent=False,
                )
            return 'known_remote_ref_failed', 'failed', None

        ref_lock = None
        if ref_locks is not None:
            with self._lock:
                ref_lock = ref_locks.setdefault(ref_key, threading.Lock())
        fetch_type, source_hash, error_msg, result = self._resolve_source_ref(
            source_repository, ref_key, known_remote_refs, ref_lock,
        )
        if source_hash is None:
            if error_msg:
                logger.warning(
                    "Unable to check hash for branch %s of %s (%s), dropping cache entry." %
                    (source_repository.version, source_repository.url, error_msg))
            else:
                logger.warning(
                    "Unable to check hash for branch %s of %s, dropping cache entry." %
                    (source_repository.version, source_repository.url))
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            if result is not None and self._should_record_ls_remote_failure(source_repository, result):
                is_missing_ref = (
                    result.get('returncode') == 0 and not (result.get('output') or '').strip()
                )
                failure_err = error_msg or (
                    'Remote reference "%s" not found in %s' % (
                        source_repository.version, source_repository.url
                    )
                )
                self.record_source_repo_failure(
                    repo, source_repository.url, source_repository.version,
                    error=failure_err, permanent=is_missing_ref,
                )
            return fetch_type, 'failed', None

        matching = [c for c in candidates if c.repo_cache.ref() == source_hash]
        if matching:
            winner = max(matching, key=self._candidate_sort_key)
            self._store_winning_source_candidate(repo, winner, refresh_time=True)
            return fetch_type, 'kept', winner.source

        logger.debug('Repo "%s" has moved to %s, dropping cache.' % (repo, source_hash))
        with self._lock:
            self.source_repo_resources.pop(repo, None)
        return fetch_type, 'dropped', None

    def _validate_source_repo_entry(
        self, dist_file, repo, min_update_delta, known_remote_refs,
        ref_locks=None, graphql_resolved_keys=None,
    ):
        """Validate a single cached source repo entry; return ``(fetch_type, status)``."""
        with self._lock:
            repo_cache = self.source_repo_resources.get(repo)
        if repo_cache is None:
            return 'obsolete', 'dropped'
        target_repo = _effective_source_repo(dist_file, repo, self.config.fallback_src_to_doc)
        if target_repo is None:
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            return 'obsolete', 'dropped'
        old_repo = _effective_source_repo(self.distribution_file, repo, self.config.fallback_src_to_doc)
        if old_repo is not None and (old_repo.type != target_repo.type or old_repo.url != target_repo.url):
            with self._lock:
                self.source_repo_resources.pop(repo, None)
            return 'obsolete', 'dropped'
        branch_matches = old_repo is not None and old_repo.version == target_repo.version
        cand = _SourceCandidate(
            'local', 0, repo_cache, branch_matches=branch_matches,
            complete=_is_source_entry_complete(repo_cache, self.config),
        )
        fetch_type, status, _ = self._validate_source_repo_candidates(
            dist_file, repo, [cand], min_update_delta, known_remote_refs,
            ref_locks=ref_locks, graphql_resolved_keys=graphql_resolved_keys,
        )
        return fetch_type, status

    def _merge_and_prune_failed_release_packages(
        self, dist_file, existing_local_failures, prepared_secondaries
    ):
        """Merge and prune historical release negative-cache entries after release validation."""
        dist_name = self.distribution_file.name
        all_failure_maps = [(0, existing_local_failures)] + [
            (idx + 1, getattr(sec_cache, 'failed_release_packages', None) or {})
            for idx, (_, sec_cache) in enumerate(prepared_secondaries)
        ]
        all_pkg_names = set()
        for _, fmap in all_failure_maps:
            if isinstance(fmap, dict):
                all_pkg_names.update(fmap.keys())
        if not all_pkg_names:
            return

        with trace_operation('cache:prune_failed_release', target=dist_name):
            now = _utc_now()
            failure_retry_delta = self.config.failure_retry_delta
            if failure_retry_delta <= 0:
                return
            for pkg_name in sorted(all_pkg_names):
                rel_entry = self.release_resources.get(pkg_name)
                if (
                    (isinstance(rel_entry, dict) and rel_entry.get('package.xml'))
                    or pkg_name in self.failed_release_packages
                ):
                    continue
                target_identity = self._get_release_identity(dist_file, pkg_name)
                if target_identity is None or target_identity[2] is None:
                    continue
                _, target_url, target_version, target_tag = target_identity
                best_key = None
                best_entry = None
                for priority, fmap in all_failure_maps:
                    if not isinstance(fmap, dict):
                        continue
                    entry = fmap.get(pkg_name)
                    if not isinstance(entry, dict):
                        continue
                    if entry.get('url') != target_url or entry.get('version') != target_version:
                        continue
                    if (
                        target_tag is not None
                        and entry.get('tag') is not None
                        and entry.get('tag') != target_tag
                    ):
                        continue
                    failed_at = self._parse_timestamp(entry.get('failed_at'))
                    if failed_at is None or _age_seconds(failed_at, now=now) >= failure_retry_delta:
                        continue
                    ts_utc = _to_utc_datetime(failed_at)
                    key = (ts_utc.timestamp(), -priority)
                    if best_key is None or key > best_key:
                        best_key = key
                        best_entry = entry
                if best_entry is not None:
                    self.failed_release_packages[pkg_name] = copy.deepcopy(best_entry)

    def _merge_and_prune_failed_source_repos(
        self, dist_file, existing_local_failures, prepared_secondaries, shared_refs
    ):
        """Merge and prune historical negative-cache entries after source validation."""
        dist_name = self.distribution_file.name
        all_failure_maps = [(0, existing_local_failures)] + [
            (idx + 1, getattr(sec_cache, 'failed_source_repos', None) or {})
            for idx, (_, sec_cache) in enumerate(prepared_secondaries)
        ]
        all_repo_names = set()
        for _, fmap in all_failure_maps:
            if isinstance(fmap, dict):
                all_repo_names.update(fmap.keys())
        if not all_repo_names:
            return

        with trace_operation('cache:prune_failed_source', target=dist_name):
            now = _utc_now()
            failure_retry_delta = self.config.failure_retry_delta
            if failure_retry_delta <= 0:
                return
            for repo in sorted(all_repo_names):
                if repo in self.source_repo_resources or repo in self.failed_source_repos:
                    continue
                source_repository = _effective_source_repo(dist_file, repo, self.config.fallback_src_to_doc)
                if not source_repository:
                    continue
                ref_key = (source_repository.url, source_repository.version)
                if shared_refs is not None and shared_refs.get(ref_key) is not None:
                    logger.debug(
                        'Skipping cached failure for repo "%s" because remote ref resolved cleanly.' % repo
                    )
                    continue
                best_key = None
                best_entry = None
                for priority, fmap in all_failure_maps:
                    if not isinstance(fmap, dict):
                        continue
                    entry = fmap.get(repo)
                    if not isinstance(entry, dict):
                        continue
                    if (
                        entry.get('url') != source_repository.url
                        or entry.get('version') != source_repository.version
                    ):
                        continue
                    failed_at = self._parse_timestamp(entry.get('failed_at'))
                    if failed_at is None or _age_seconds(failed_at, now=now) >= failure_retry_delta:
                        continue
                    ts_utc = _to_utc_datetime(failed_at)
                    key = (ts_utc.timestamp(), -priority)
                    if best_key is None or key > best_key:
                        best_key = key
                        best_entry = entry
                if best_entry is not None:
                    self.failed_source_repos[repo] = copy.deepcopy(best_entry)

    def _resolve_source_ref(self, source_repository, ref_key, known_remote_refs, ref_lock):
        """Resolve *ref_key* via git ls-remote, deduplicating concurrent checks on the same ref."""
        def _do():
            if known_remote_refs is not None:
                with self._lock:
                    if ref_key in known_remote_refs:
                        existing = known_remote_refs[ref_key]
                        if existing is not None:
                            return 'known_remote_ref', existing, None, None
                        return 'known_remote_ref_failed', None, None, {'returncode': 1}
            resolved_hash, err_msg, res = _resolve_git_remote_ref_details(
                source_repository.url, source_repository.version
            )
            if known_remote_refs is not None and not (res and res.get('rate_limited')):
                with self._lock:
                    known_remote_refs[ref_key] = resolved_hash
            return 'git_ls_remote', resolved_hash, err_msg, res

        if ref_lock is not None:
            with ref_lock:
                return _do()
        return _do()

    def update_distribution(
        self, distribution_file_data, known_remote_refs=None, max_workers=None, secondary_caches=None
    ):
        dist_name = self.distribution_file.name
        prepared_secondaries = self._prepare_secondary_caches(secondary_caches)
        has_secondary = bool(prepared_secondaries)

        # remove packages which are not in the old distribution file
        self._remove_obsolete_entries()

        # determine differences in doc and source entries
        old_dist_file_data = self._distribution_file_data if isinstance(self._distribution_file_data, list) else [self._distribution_file_data]
        new_dist_file_data = distribution_file_data if isinstance(distribution_file_data, list) else [distribution_file_data]
        if len(new_dist_file_data) == len(old_dist_file_data):
            for old_data, new_data in zip(old_dist_file_data, new_dist_file_data):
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
                        # section is either different or doesn't exist before
                        logger.debug("Updated '%s' entry for repository '%s'" % (section, repo_name))

        self._distribution_file_data = distribution_file_data
        dist_file = create_distribution_file(dist_name, self._distribution_file_data)

        # Snapshot historical local release failures; merge/prune after release validation.
        existing_local_release_failures = dict(self.failed_release_packages)
        self.failed_release_packages = {}

        # Validate and merge release package caches against target distribution_file
        self._validate_and_merge_release_resources(dist_file, prepared_secondaries)
        self._merge_and_prune_failed_release_packages(
            dist_file, existing_local_release_failures, prepared_secondaries
        )

        # Snapshot historical local failures; validation may record brand-new failures into
        # self.failed_source_repos, and historical failures are merged/pruned afterwards.
        existing_local_failures = dict(self.failed_source_repos)
        self.failed_source_repos = {}

        shared_refs = known_remote_refs
        candidates_by_repo = self._collect_source_candidates(dist_file, prepared_secondaries)
        if candidates_by_repo:
            start_time = time.perf_counter()
            repos_to_validate = sorted(candidates_by_repo.keys())
            total_source_repos = len(repos_to_validate)
            dropped_count = 0
            kept_count = 0
            method_counts = {}
            source_counts = {}
            min_update_delta = self.config.min_update_delta
            effective_workers = int(max_workers) if max_workers is not None else 1
            if effective_workers < 1:
                raise ValueError('max_workers must be >= 1, got %r' % (max_workers,))
            ref_locks = {} if effective_workers > 1 else None
            if shared_refs is None and (effective_workers > 1 or has_secondary):
                shared_refs = {}
            graphql_resolved_keys = None

            github_ref_pairs = []
            now_prescan = _utc_now()
            for repo_name in repos_to_validate:
                cands = candidates_by_repo[repo_name]
                if not cands:
                    continue
                source_repository = _effective_source_repo(dist_file, repo_name, self.config.fallback_src_to_doc)
                if (
                    not source_repository
                    or source_repository.type != 'git'
                    or not source_repository.version
                    or ref_is_hash(source_repository.version)
                ):
                    continue
                ref_key = (source_repository.url, source_repository.version)
                if shared_refs is not None and ref_key in shared_refs:
                    continue
                if min_update_delta > 0 and any(
                    c.branch_matches
                    and c.repo_cache.last_update_time() is not None
                    and _age_seconds(c.repo_cache.last_update_time(), now=now_prescan) < min_update_delta
                    for c in cands
                ):
                    continue
                if extract_host(source_repository.url) != 'github.com':
                    continue
                github_ref_pairs.append(ref_key)

            def _validate_one(repo_name):
                with trace_span(
                    'cache:validate_source_ref',
                    kind='fetch',
                    resource_type='cache:validate_source_ref',
                    target=repo_name,
                    dist_name=dist_name,
                    deferred_label=True,
                ) as vspan:
                    fetch_type, status, winner_source = self._validate_source_repo_candidates(
                        dist_file, repo_name, candidates_by_repo[repo_name],
                        min_update_delta, shared_refs,
                        ref_locks=ref_locks, graphql_resolved_keys=graphql_resolved_keys,
                    )
                    detail = ('source=%s' % winner_source) if (has_secondary and winner_source) else None
                    vspan.fetch_type = fetch_type
                    vspan.status = status
                    vspan.detail = detail
                report_fetch(
                    'cache:validate_source_ref',
                    repo_name,
                    fetch_type,
                    status=status,
                    duration_s=vspan.duration_s,
                    dist_name=dist_name,
                    detail=detail,
                    level='top',
                )
                return fetch_type, status, winner_source

            with trace_operation('cache:validate_source', target=dist_name):
                if github_ref_pairs:
                    from .manifest_provider import github as github_mp
                    with trace_operation(
                        'cache:github_graphql_batch', fetch_type='github_graphql', target=dist_name
                    ) as gql_span:
                        graphql_resolved = github_mp.resolve_github_remote_refs(
                            github_ref_pairs, max_workers=effective_workers
                        )
                        gql_span.detail = 'requested=%d, resolved=%d' % (
                            len(github_ref_pairs), len(graphql_resolved)
                        )
                    if graphql_resolved:
                        if shared_refs is None:
                            shared_refs = {}
                        with self._lock:
                            for ref_key, sha in graphql_resolved.items():
                                if ref_key not in shared_refs:
                                    shared_refs[ref_key] = sha
                        graphql_resolved_keys = set(graphql_resolved.keys())

                for fetch_type, status, winner_source in _run_parallel(
                    repos_to_validate, _validate_one, effective_workers, 'rosdistro-val'
                ):
                    method_counts[fetch_type] = method_counts.get(fetch_type, 0) + 1
                    if status == 'kept':
                        kept_count += 1
                        if winner_source:
                            source_counts[winner_source] = source_counts.get(winner_source, 0) + 1
                    else:
                        dropped_count += 1
            end_time = time.perf_counter()
            summary_parts = []
            if has_secondary:
                for lbl in (['local'] + [lbl for lbl, _ in prepared_secondaries]):
                    summary_parts.append('%s=%d' % (lbl, source_counts.get(lbl, 0)))
            for k, v in sorted(method_counts.items()):
                summary_parts.append('%s=%d' % (k, v))
            print(
                '- validated %d source repository cache entries (kept=%d, dropped=%d%s, %.2fs)'
                % (
                    total_source_repos,
                    kept_count,
                    dropped_count,
                    (', ' + ', '.join(summary_parts)) if summary_parts else '',
                    end_time - start_time,
                ),
                flush=True,
            )

        # Merge and prune historical negative-cache entries after source validation
        self._merge_and_prune_failed_source_repos(
            dist_file, existing_local_failures, prepared_secondaries, shared_refs
        )

        self.distribution_file = dist_file
        self.distribution_file.source_packages = self.get_source_packages()

        # remove packages which are not in the new distribution file
        self._remove_obsolete_entries()

    @classmethod
    def _latest_cache_timestamp(cls, cache):
        """Return the latest UTC timestamp found anywhere inside *cache*, or None."""
        latest = None
        for rc in (getattr(cache, 'source_repo_resources', None) or {}).values():
            if isinstance(rc, SourceRepositoryCache):
                ts = _to_utc_datetime(rc.last_update_time())
                if ts is not None and (latest is None or ts > latest):
                    latest = ts
        for entry in (getattr(cache, 'failed_release_packages', None) or {}).values():
            if isinstance(entry, dict):
                ts = _to_utc_datetime(cls._parse_timestamp(entry.get('failed_at')))
                if ts is not None and (latest is None or ts > latest):
                    latest = ts
        for entry in (getattr(cache, 'failed_source_repos', None) or {}).values():
            if isinstance(entry, dict):
                ts = _to_utc_datetime(cls._parse_timestamp(entry.get('failed_at')))
                if ts is not None and (latest is None or ts > latest):
                    latest = ts
        rosdep = getattr(cache, 'rosdep_resources', None)
        if isinstance(rosdep, dict):
            rosdep_ts = rosdep.get('last_update_time') or rosdep.get('_last_update_time')
            if rosdep_ts:
                ts = _to_utc_datetime(cls._parse_timestamp(rosdep_ts))
                if ts is not None and (latest is None or ts > latest):
                    latest = ts
        return latest

    @classmethod
    def merge_caches(cls, local_cache, remote_cache):
        """Merge *local_cache* and *remote_cache* purely offline without any upstream queries.

        Returns a new :class:`DistributionCache` combining the most up-to-date cached
        content across release resources, source repositories, failed source records,
        and rosdep enrichment without dropping expired entries or mutating inputs.
        """
        if local_cache is None and remote_cache is None:
            return None
        if remote_cache is None:
            return copy.deepcopy(local_cache)
        if local_cache is None:
            return copy.deepcopy(remote_cache)

        dist_name = local_cache.distribution_file.name
        merge_start = time.perf_counter()

        local_ts = cls._latest_cache_timestamp(local_cache)
        remote_ts = cls._latest_cache_timestamp(remote_cache)
        if remote_ts is not None and (local_ts is None or remote_ts > local_ts):
            base, other = remote_cache, local_cache
            base_label, other_label = 'remote', 'local'
        elif local_ts is not None and (remote_ts is None or local_ts > remote_ts):
            base, other = local_cache, remote_cache
            base_label, other_label = 'local', 'remote'
        else:
            local_richness = (
                1 if local_cache.config.has_any_source_enabled() else 0,
                len(local_cache.source_repo_resources),
                len(local_cache.release_resources),
            )
            remote_richness = (
                1 if remote_cache.config.has_any_source_enabled() else 0,
                len(remote_cache.source_repo_resources),
                len(remote_cache.release_resources),
            )
            if remote_richness > local_richness:
                base, other = remote_cache, local_cache
                base_label, other_label = 'remote', 'local'
            else:
                base, other = local_cache, remote_cache
                base_label, other_label = 'local', 'remote'

        merged_config = CacheConfig(base.config.to_dict())
        if not merged_config.has_any_source_enabled() and other.config.has_any_source_enabled():
            merged_config['source_package_resources'] = copy.deepcopy(other.config['source_package_resources'])
            merged_config['source_repo_metadata'] = copy.deepcopy(other.config['source_repo_metadata'])
            merged_config['fallback_src_to_doc'] = other.config.fallback_src_to_doc
        if not base.rosdep_resources and other.rosdep_resources:
            merged_config['rosdep'] = copy.deepcopy(other.config['rosdep'])

        merged = cls(
            dist_name,
            distribution_file_data=copy.deepcopy(base._distribution_file_data),
            config=merged_config,
            distribution_type=(
                base.distribution_type if base.distribution_type is not None else other.distribution_type
            ),
            distribution_status=(
                base.distribution_status if base.distribution_status is not None else other.distribution_status
            ),
            python_version=(
                base.python_version if base.python_version is not None else other.python_version
            ),
            generated_at=(
                base.generated_at if base.generated_at is not None else other.generated_at
            ),
        )
        target_dist_file = merged.distribution_file

        # 1. Merge release_resources (per package, per resource) against base's distribution_file
        rel_counts = {'local': 0, 'remote': 0, 'merged': 0}

        def _valid_release(cand, pkg_name, target_identity):
            pkg_data = cand.release_resources.get(pkg_name)
            if not isinstance(pkg_data, dict) or pkg_name not in cand.distribution_file.release_packages:
                return None
            if cls._get_release_identity(cand.distribution_file, pkg_name) != target_identity:
                return None
            target_ver = target_identity[2]
            if pkg_data.get('version') is not None and target_ver is not None and pkg_data.get('version') != target_ver:
                return None
            return pkg_data

        for pkg_name in sorted(target_dist_file.release_packages.keys()):
            target_identity = cls._get_release_identity(target_dist_file, pkg_name)
            if target_identity is None:
                continue
            base_pkg = _valid_release(base, pkg_name, target_identity)
            other_pkg = _valid_release(other, pkg_name, target_identity)
            if base_pkg is None and other_pkg is None:
                continue
            if base_pkg is None:
                merged.release_resources[pkg_name] = copy.deepcopy(other_pkg)
                for res_key in other_pkg.keys():
                    if res_key not in ('version', TRUNCATION_KEY):
                        if other.config.is_release_resource_enabled(res_key) and not merged.config.is_release_resource_enabled(res_key):
                            merged.config['release_package_resources'][res_key] = copy.deepcopy(
                                other.config['release_package_resources'][res_key]
                            )
                rel_counts[other_label] += 1
                continue

            entry = copy.deepcopy(base_pkg)
            filled_from_other = False
            if other_pkg is not None:
                for res_key in other_pkg.keys():
                    if res_key in ('version', TRUNCATION_KEY):
                        continue
                    if res_key == 'package.xml':
                        base_has = isinstance(entry.get('package.xml'), str) and bool(entry['package.xml'])
                        other_has = isinstance(other_pkg.get('package.xml'), str) and bool(other_pkg['package.xml'])
                        if not base_has and other_has:
                            entry['package.xml'] = other_pkg['package.xml']
                            filled_from_other = True
                    else:
                        base_has = res_key in entry
                        if not base_has or (entry[res_key] is None and other_pkg[res_key] is not None):
                            entry[res_key] = copy.deepcopy(other_pkg[res_key])
                            set_truncation_entry(entry, res_key, get_truncation_entry(other_pkg, res_key))
                            filled_from_other = True
                            if other.config.is_release_resource_enabled(res_key) and not merged.config.is_release_resource_enabled(res_key):
                                merged.config['release_package_resources'][res_key] = copy.deepcopy(
                                    other.config['release_package_resources'][res_key]
                                )
            merged.release_resources[pkg_name] = entry
            if filled_from_other:
                rel_counts['merged'] += 1
            else:
                rel_counts[base_label] += 1

        # 2. Merge source_repo_resources without TTL invalidation or network ref checks
        src_counts = {'local': 0, 'remote': 0}
        url_indexes = {}

        def _get_url_index(cand):
            cid = id(cand)
            idx = url_indexes.get(cid)
            if idx is None:
                idx = {}
                fb = cand.config.fallback_src_to_doc
                for r_name, rc in (cand.source_repo_resources or {}).items():
                    if not isinstance(rc, SourceRepositoryCache):
                        continue
                    old_repo = _effective_source_repo(cand.distribution_file, r_name, fb)
                    if old_repo is None or not old_repo.url:
                        continue
                    idx.setdefault((old_repo.type, old_repo.url), []).append((r_name, old_repo, rc))
                url_indexes[cid] = idx
            return idx

        def _find_offline_cands(cand, label, priority, repo_name, target_repo):
            direct = (cand.source_repo_resources or {}).get(repo_name)
            if isinstance(direct, SourceRepositoryCache):
                old_repo = _effective_source_repo(
                    cand.distribution_file, repo_name, cand.config.fallback_src_to_doc
                )
                if old_repo is not None and old_repo.type == target_repo.type and old_repo.url == target_repo.url:
                    return [
                        _SourceCandidate(
                            label, priority, direct,
                            branch_matches=(old_repo.version == target_repo.version),
                            complete=_is_source_entry_complete(direct, merged.config),
                        )
                    ]
            if target_repo.url:
                matches = _get_url_index(cand).get((target_repo.type, target_repo.url), ())
                if matches:
                    return [
                        _SourceCandidate(
                            label, priority, rc,
                            branch_matches=(old_repo.version == target_repo.version),
                            complete=_is_source_entry_complete(rc, merged.config),
                        )
                        for _, old_repo, rc in matches
                    ]
            return []

        for repo_name in sorted(target_dist_file.repositories.keys()):
            target_repo = _effective_source_repo(
                target_dist_file, repo_name, merged.config.fallback_src_to_doc
            )
            if target_repo is None:
                continue
            cands = []
            cands.extend(_find_offline_cands(base, base_label, 0, repo_name, target_repo))
            cands.extend(_find_offline_cands(other, other_label, 1, repo_name, target_repo))
            if not cands:
                continue
            if target_repo.version and ref_is_hash(target_repo.version):
                cands = [c for c in cands if c.repo_cache.ref() == target_repo.version]
                if not cands:
                    continue
            cands = [c for c in cands if c.branch_matches]
            if not cands:
                continue
            winner = max(cands, key=cls._candidate_sort_key)
            merged.source_repo_resources[repo_name] = copy.deepcopy(winner.repo_cache)
            src_counts[winner.source] += 1

        # 3. Merge failed_release_packages and failed_source_repos
        #    (success always beats failure; newest failed_at wins)
        for pkg_name in sorted(
            set(base.failed_release_packages) | set(other.failed_release_packages)
        ):
            rel_entry = merged.release_resources.get(pkg_name)
            if isinstance(rel_entry, dict) and rel_entry.get('package.xml'):
                continue
            target_identity = cls._get_release_identity(target_dist_file, pkg_name)
            if target_identity is None or target_identity[2] is None:
                continue
            _, target_url, target_version, target_tag = target_identity
            best_key = None
            best_entry = None
            for priority, fmap in (
                (0, base.failed_release_packages), (1, other.failed_release_packages)
            ):
                entry = fmap.get(pkg_name)
                if not isinstance(entry, dict):
                    continue
                if entry.get('url') != target_url or entry.get('version') != target_version:
                    continue
                if (
                    target_tag is not None
                    and entry.get('tag') is not None
                    and entry.get('tag') != target_tag
                ):
                    continue
                ts = _to_utc_datetime(cls._parse_timestamp(entry.get('failed_at')))
                key = (1 if ts is not None else 0, ts.timestamp() if ts is not None else float('-inf'), -priority)
                if best_key is None or key > best_key:
                    best_key = key
                    best_entry = entry
            if best_entry is not None:
                merged.failed_release_packages[pkg_name] = copy.deepcopy(best_entry)

        for repo_name in sorted(set(base.failed_source_repos) | set(other.failed_source_repos)):
            if repo_name in merged.source_repo_resources:
                continue
            target_repo = _effective_source_repo(
                target_dist_file, repo_name, merged.config.fallback_src_to_doc
            )
            if target_repo is None:
                continue
            best_key = None
            best_entry = None
            for priority, fmap in ((0, base.failed_source_repos), (1, other.failed_source_repos)):
                entry = fmap.get(repo_name)
                if not isinstance(entry, dict):
                    continue
                if entry.get('url') != target_repo.url or entry.get('version') != target_repo.version:
                    continue
                ts = _to_utc_datetime(cls._parse_timestamp(entry.get('failed_at')))
                key = (1 if ts is not None else 0, ts.timestamp() if ts is not None else float('-inf'), -priority)
                if best_key is None or key > best_key:
                    best_key = key
                    best_entry = entry
            if best_entry is not None:
                merged.failed_source_repos[repo_name] = copy.deepcopy(best_entry)

        # 4. Merge rosdep_resources purely offline
        from .rosdep_cache import merge_rosdep_caches_offline
        merged.rosdep_resources = merge_rosdep_caches_offline(
            base.rosdep_resources,
            other.rosdep_resources,
            distribution_file=target_dist_file,
            primary_config=base.config['rosdep'],
            secondary_config=other.config['rosdep'],
        )

        merged.distribution_file.source_packages = merged.get_source_packages()
        merge_dur = time.perf_counter() - merge_start
        print(
            '- merged cache in cache-only mode (base=%s, release=%d [local=%d, remote=%d, merged=%d], '
            'source=%d [local=%d, remote=%d], rosdep_keys=%d, %.2fs)'
            % (
                base_label,
                len(merged.release_resources),
                rel_counts['local'],
                rel_counts['remote'],
                rel_counts['merged'],
                len(merged.source_repo_resources),
                src_counts['local'],
                src_counts['remote'],
                len((merged.rosdep_resources or {}).get('keys') or {}),
                merge_dur,
            ),
            flush=True,
        )
        return merged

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
