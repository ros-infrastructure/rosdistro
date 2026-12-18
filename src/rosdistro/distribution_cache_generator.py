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

from contextlib import contextmanager, suppress
import copy
import datetime
import gzip
import json
import os
import re
import stat
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import url2pathname

from catkin_pkg.package import InvalidPackage, parse_package_string

import yaml

from . import (
    _get_dist_file_data,
    _get_distribution_cache_url,
    get_cached_distribution,
    get_distribution_cache,
    get_index,
    logger,
)
from .cache_profiler import (
    CacheProfiler,
    get_active_profiler,
    trace_fetch,
    trace_operation,
    trace_span,
    use_profiler,
)
from .common import format_utc_timestamp, path_to_url
from .distribution_cache import (
    CacheConfig,
    DistributionCache,
    _age_seconds,
    _build_source_url_index,
    _effective_source_repo,
    _is_release_entry_complete,
    _is_source_entry_complete,
    _resolve_git_remote_ref_details,
    _run_parallel,
    _truncate_failure_error,
    _utc_now,
    compress_gzip,
    decompress_gzip,
    load_cache_data,
)
from .fetch_reporter import format_phase_summary, report_fetch
from .manifest_provider.cache import (
    CachedManifestProvider,
    CachedSourceManifestProvider,
    RunFailureRegistry,
)
from .manifest_provider.sanitize import (
    TRUNCATION_KEY,
    get_truncation_entry,
    set_truncation_entry,
    truncate_doc_with_metadata,
)
from .rate_limiter import RateLimiter, get_active_rate_limiter, use_rate_limiter
from .resource_scanners import get_resource_registry
from .source_repository_cache import SourceRepositoryCache
from .vcs import is_permanent_git_error, ref_is_hash

DEFAULT_SOURCE_WORKERS = 4


def get_default_source_workers():
    """Return the default number of parallel worker threads for source repository queries."""
    raw = os.getenv('ROSDISTRO_SOURCE_WORKERS')
    if raw is None or raw == '':
        return DEFAULT_SOURCE_WORKERS
    workers = int(raw)
    if workers < 1:
        raise ValueError('ROSDISTRO_SOURCE_WORKERS must be >= 1, got %r' % (raw,))
    return workers


def _resolve_max_workers(max_workers):
    if max_workers is None:
        return get_default_source_workers()
    workers = int(max_workers)
    if workers < 1:
        raise ValueError('max_workers must be >= 1, got %r' % (max_workers,))
    return workers


def _iter_local_cache_files(dist_name, cache_dir=None):
    for suffix in ('extended-cache.json', 'extended-cache.json.gz', 'cache.yaml', 'cache.yaml.gz'):
        filename = '%s-%s' % (dist_name, suffix)
        candidate = filename if cache_dir in (None, '', '.') else os.path.join(cache_dir, filename)
        if os.path.exists(candidate):
            yield candidate


def _find_local_cache_file(dist_name, cache_dir=None):
    return next(_iter_local_cache_files(dist_name, cache_dir=cache_dir), None)


def _load_local_cache_file(dist_name, path=None):
    candidate = path if path is not None else _find_local_cache_file(dist_name)
    if candidate is None:
        return None, None
    if candidate.endswith('.gz'):
        with trace_operation('gzip:read', target=candidate):
            with gzip.open(candidate, 'rb') as f:
                payload = f.read().decode('utf-8')
    else:
        with open(candidate, 'r', encoding='utf-8') as f:
            payload = f.read()
    load_op = 'json:load' if (candidate.endswith('.json') or candidate.endswith('.json.gz')) else 'yaml:load'
    with trace_operation(load_op, target=candidate):
        data = load_cache_data(payload, filename=candidate)
    return DistributionCache(dist_name, data), candidate


def _has_remote_cache_url(index, dist_name):
    distributions = getattr(index, 'distributions', None)
    if not isinstance(distributions, dict) or dist_name not in distributions:
        return False
    dist_info = distributions[dist_name]
    if not isinstance(dist_info, dict):
        return False
    return 'extended_distribution_cache' in dist_info or 'distribution_cache' in dist_info


def _is_same_local_file(url, local_path):
    if not url or not local_path:
        return False
    parsed = urlparse(url)
    if parsed.scheme != 'file' or parsed.netloc not in ('', 'localhost'):
        return False
    try:
        remote_fs_path = url2pathname(parsed.path)
        return os.path.normcase(os.path.realpath(remote_fs_path)) == os.path.normcase(os.path.realpath(local_path))
    except OSError:
        return False


def _load_remote_cache(index, dist_name, local_path=None):
    """Fetch a remote distribution cache (extended preferred, legacy fallback).

    Returns ``(cache, variant, skipped_reason)`` where ``variant`` is ``'extended'`` or
    ``'legacy'``, and ``skipped_reason`` is ``'same_file'`` when the remote URL points
    to the same file as *local_path*.
    """
    ext_url = _get_distribution_cache_url(index, dist_name, extended=True)
    if _is_same_local_file(ext_url, local_path):
        return None, None, 'same_file'
    try:
        return get_distribution_cache(index, dist_name, extended=True), 'extended', None
    except Exception as ext_err:
        dist_info = index.distributions.get(dist_name, {})
        if 'distribution_cache' not in dist_info:
            raise
        legacy_url = _get_distribution_cache_url(index, dist_name, extended=False)
        if legacy_url == ext_url:
            raise
        if _is_same_local_file(legacy_url, local_path):
            return None, None, 'same_file'
        try:
            return get_distribution_cache(index, dist_name, extended=False), 'legacy', None
        except Exception:
            raise ext_err


def _is_max_lines_projectable(source_max, target_max):
    return (
        source_max == target_max
        or source_max is None
        or (target_max is not None and target_max < source_max)
    )


def _is_release_resource_compatible(
    source_config, target_config, pkg_name, repo, filepath, value
):
    if not source_config.is_release_resource_enabled(filepath):
        return False
    if filepath == 'package.xml':
        if not isinstance(value, str) or not value:
            return False
        try:
            parsed = parse_package_string(value)
        except InvalidPackage:
            return False
        if parsed.name != pkg_name:
            return False
        if not re.match(r'^%s(-[\dA-z~\+\.]+)?$' % re.escape(parsed.version), repo.version):
            return False
        return True
    if value is None or not get_resource_registry().resource_supports_max_lines(filepath):
        return True
    if not isinstance(value, str):
        return False
    source_max = source_config.get_release_resource_max_lines(filepath)
    target_max = target_config.get_release_resource_max_lines(filepath)
    return _is_max_lines_projectable(source_max, target_max)


def _copy_release_resource_value(
    source_config, target_config, filepath, value, existing_truncation=None
):
    copied = copy.deepcopy(value)
    if isinstance(copied, str) and get_resource_registry().resource_supports_max_lines(filepath):
        source_max = source_config.get_release_resource_max_lines(filepath)
        target_max = target_config.get_release_resource_max_lines(filepath)
        trunc_meta = copy.deepcopy(existing_truncation) if existing_truncation is not None else None
        if target_max is not None and (source_max is None or target_max < source_max):
            copied, trunc_meta = truncate_doc_with_metadata(
                copied, max_length=target_max, existing_truncation=trunc_meta
            )
        return copied, trunc_meta
    return copied, None


def _is_source_config_compatible(source_config, target_config):
    registry = get_resource_registry()
    for res in target_config.enabled_source_resources():
        if not source_config.is_source_resource_enabled(res):
            return False
        if registry.resource_supports_max_lines(res):
            source_max = source_config.get_source_resource_max_lines(res)
            target_max = target_config.get_source_resource_max_lines(res)
            if not _is_max_lines_projectable(source_max, target_max):
                return False
    for meta in target_config.enabled_source_metadata():
        if not source_config.is_source_metadata_enabled(meta):
            return False
        if registry.metadata_supports_max_lines(meta):
            source_max = source_config.get_source_metadata_max_lines(meta)
            target_max = target_config.get_source_metadata_max_lines(meta)
            if not _is_max_lines_projectable(source_max, target_max):
                return False
    return True


def _project_source_repo_cache(source_cache, source_config, target_config, verified_now=False):
    registry = get_resource_registry()
    enabled_resources = set(target_config.enabled_source_resources())
    enabled_metadata = set(target_config.enabled_source_metadata())

    new_data = {'_ref': source_cache.ref()}
    if verified_now:
        new_data['_last_update_time'] = format_utc_timestamp()
    else:
        last_update = source_cache.last_update_time()
        if last_update is not None:
            new_data['_last_update_time'] = format_utc_timestamp(last_update)

    for key, val in source_cache._data.items():
        if key.startswith('_'):
            if key in ('_ref', '_last_update_time', TRUNCATION_KEY):
                continue
            meta_name = key[1:]
            effective_meta = registry.companion_to_primary_metadata_key(meta_name)
            if effective_meta not in enabled_metadata:
                continue
            copied_meta = copy.deepcopy(val)
            trunc_meta = None
            if registry.metadata_supports_max_lines(meta_name) and isinstance(copied_meta, str):
                trunc_meta = get_truncation_entry(source_cache._data, key)
                source_max = source_config.get_source_metadata_max_lines(meta_name)
                target_max = target_config.get_source_metadata_max_lines(meta_name)
                if target_max is not None and (source_max is None or target_max < source_max):
                    copied_meta, trunc_meta = truncate_doc_with_metadata(
                        copied_meta, max_length=target_max, existing_truncation=trunc_meta
                    )
            new_data[key] = copied_meta
            set_truncation_entry(new_data, key, trunc_meta)
        elif isinstance(val, dict):
            pkg_entry = {'package_path': val.get('package_path', '')}
            for res_key, res_val in val.items():
                if res_key in ('package_path', TRUNCATION_KEY) or res_key not in enabled_resources:
                    continue
                copied_res = copy.deepcopy(res_val)
                trunc_meta = None
                if isinstance(copied_res, str) and registry.resource_supports_max_lines(res_key):
                    trunc_meta = get_truncation_entry(val, res_key)
                    source_max = source_config.get_source_resource_max_lines(res_key)
                    target_max = target_config.get_source_resource_max_lines(res_key)
                    if target_max is not None and (source_max is None or target_max < source_max):
                        copied_res, trunc_meta = truncate_doc_with_metadata(
                            copied_res, max_length=target_max, existing_truncation=trunc_meta
                        )
                pkg_entry[res_key] = copied_res
                set_truncation_entry(pkg_entry, res_key, trunc_meta)
            new_data[key] = pkg_entry

    return SourceRepositoryCache(new_data)


class _NeighborCachePool(object):
    """Manages neighboring DistributionCache instances (already-processed distros and lazily
    loaded local cache files) and tracks authoritative remote git refs observed during the run.

    Local cache files loaded on demand for future distros are handed over via
    ``take_local_cache()`` when those distros are subsequently updated, so no distro cache file
    is loaded from disk more than once per run.
    """

    def __init__(self, index=None, ignore_local=False, initial_caches=None, cache_dir=None):
        self._lock = threading.RLock()
        self._ref_locks = {}
        self._ignore_local = ignore_local
        self._processed_order = []
        self._processed_caches = {}
        self._pending_local = []
        self._local_caches = {}
        self._local_order = []
        self._attempted_local = set()
        self._source_url_indexes = {}
        self.known_remote_refs = {}
        self._failed_remote_refs = {}

        if initial_caches:
            if isinstance(initial_caches, dict):
                for d_name, d_cache in initial_caches.items():
                    if isinstance(d_cache, DistributionCache):
                        self.add_cache(d_name, d_cache)
            else:
                for d_cache in initial_caches:
                    if isinstance(d_cache, DistributionCache):
                        self.add_cache(d_cache.distribution_file.name, d_cache)

        if not ignore_local and index is not None and isinstance(getattr(index, 'distributions', None), dict):
            discovered = []
            for other_dist in sorted(index.distributions.keys()):
                candidate = _find_local_cache_file(other_dist, cache_dir=cache_dir)
                if candidate is not None:
                    try:
                        mtime = os.path.getmtime(candidate)
                    except OSError:
                        mtime = 0.0
                    discovered.append((mtime, other_dist, candidate))
            discovered.sort(key=lambda item: (-item[0], item[1]))
            self._pending_local = [(d_name, path) for _, d_name, path in discovered]

    def add_cache(self, dist_name, cache):
        if not isinstance(cache, DistributionCache):
            return
        with self._lock:
            self._processed_caches[dist_name] = cache
            self._local_caches.pop(dist_name, None)
            self._source_url_indexes.pop(dist_name, None)
            if dist_name in self._processed_order:
                self._processed_order.remove(dist_name)
            self._processed_order.append(dist_name)

    def take_local_cache(self, dist_name):
        """Transfer ownership of a local DistributionCache already loaded on demand for a future
        distro, avoiding re-reading its cache file from disk when it is updated.
        """
        with self._lock:
            self._source_url_indexes.pop(dist_name, None)
            return self._local_caches.pop(dist_name, None)

    def record_remote_ref(self, url, version, ref_hash):
        if url and version and ref_hash:
            with self._lock:
                self.known_remote_refs[(url, version)] = ref_hash
                self._failed_remote_refs.pop((url, version), None)

    def _get_source_url_index(self, dist_name, cache):
        with self._lock:
            url_index = self._source_url_indexes.get(dist_name)
            if url_index is None:
                url_index = _build_source_url_index(cache, require_nonempty=True, key_by_type=False)
                self._source_url_indexes[dist_name] = url_index
            return url_index

    def _iter_neighbors(self, exclude_dist_name):
        with self._lock:
            processed = [
                (d, self._processed_caches[d])
                for d in reversed(self._processed_order) if d != exclude_dist_name
            ]
            seen = {d for d, _ in processed}
            loaded_local = [
                (d, self._local_caches[d][0])
                for d in self._local_order
                if d != exclude_dist_name and d not in seen and d in self._local_caches
            ]
            seen.update(d for d, _ in loaded_local)
            pending = [(d, p) for d, p in self._pending_local if d != exclude_dist_name and d not in seen]

        for item in processed:
            yield item
        for item in loaded_local:
            yield item

        # Lazily load any remaining local neighbor cache files on disk (at most once per file)
        for d_name, path in pending:
            yield_cache = None
            loaded_dur = None
            with self._lock:
                if d_name in self._processed_caches:
                    yield_cache = self._processed_caches[d_name]
                elif d_name in self._local_caches:
                    yield_cache = self._local_caches[d_name][0]
                elif d_name in self._attempted_local:
                    continue
                else:
                    self._attempted_local.add(d_name)
                    loaded_cache = None
                    with trace_span(
                        'cache:neighbor_load', kind='fetch', resource_type='cache:neighbor_load',
                        fetch_type='local_file', target=d_name, detail='path=%s' % path,
                    ) as lspan:
                        try:
                            loaded_cache, _ = _load_local_cache_file(d_name, path=path)
                            if loaded_cache is None:
                                lspan.status = 'not_found'
                        except Exception as e:
                            lspan.status = 'failed'
                            logger.debug('Failed to load neighboring local cache "%s" from "%s": %s' % (d_name, path, e))
                    if loaded_cache is not None:
                        self._local_caches[d_name] = (loaded_cache, path)
                        self._local_order.append(d_name)
                        yield_cache = loaded_cache
                        loaded_dur = lspan.duration_s
            if loaded_dur is not None:
                report_fetch(
                    'cache:neighbor_load', d_name, 'local_file', status='ok',
                    duration_s=loaded_dur, detail='path=%s' % path, level='top',
                )
            if yield_cache is not None:
                yield d_name, yield_cache

    def find_release_resource(self, exclude_dist_name, pkg_name, repo, filepath, target_config):
        if repo is None or repo.version is None:
            return False, None, None, None
        try:
            release_tag = repo.get_release_tag(pkg_name)
        except KeyError:
            return False, None, None, None
        with trace_operation('neighbor:lookup', target=pkg_name):
            for neighbor_dist, neighbor_cache in self._iter_neighbors(exclude_dist_name):
                pkg_data = (neighbor_cache.release_resources or {}).get(pkg_name)
                if not isinstance(pkg_data, dict) or filepath not in pkg_data:
                    continue
                dist_file = neighbor_cache.distribution_file
                n_pkg = dist_file.release_packages.get(pkg_name)
                if n_pkg is None:
                    continue
                n_repo_entry = dist_file.repositories.get(n_pkg.repository_name)
                if n_repo_entry is None or n_repo_entry.release_repository is None:
                    continue
                n_repo = n_repo_entry.release_repository
                if (
                    n_repo.version is None
                    or pkg_data.get('version') != n_repo.version
                    or n_repo.type != repo.type
                    or n_repo.url != repo.url
                    or n_repo.version != repo.version
                ):
                    continue
                try:
                    if n_repo.get_release_tag(pkg_name) != release_tag:
                        continue
                except KeyError:
                    continue
                val = pkg_data[filepath]
                if not _is_release_resource_compatible(
                    neighbor_cache.config, target_config, pkg_name, repo, filepath, val
                ):
                    continue
                existing_trunc = get_truncation_entry(pkg_data, filepath)
                copied, trunc_meta = _copy_release_resource_value(
                    neighbor_cache.config, target_config, filepath, val,
                    existing_truncation=existing_trunc,
                )
                return True, copied, neighbor_dist, trunc_meta
        return False, None, None, None

    def find_source_repo_cache(self, exclude_dist_name, target_repo, target_config, allow_ls_remote=True):
        if target_repo is None or not target_repo.url:
            return None, None
        if target_repo.type == 'git' and not target_repo.version:
            return None, None

        with trace_operation('neighbor:lookup', target=target_repo.name):
            now = datetime.datetime.now()
            ref_key = (target_repo.url, target_repo.version)

            expected_sha = None
            ls_remote_failed = False
            if target_repo.type == 'git':
                if ref_is_hash(target_repo.version):
                    expected_sha = target_repo.version
                else:
                    with self._lock:
                        if ref_key in self.known_remote_refs:
                            expected_sha = self.known_remote_refs[ref_key]
                            if expected_sha is None:
                                ls_remote_failed = True

            min_update_delta = target_config.min_update_delta

            expired_git_candidates = []
            compatible_neighbors = []

            for neighbor_dist, neighbor_cache in self._iter_neighbors(exclude_dist_name):
                if not _is_source_config_compatible(neighbor_cache.config, target_config):
                    continue
                url_entries = self._get_source_url_index(neighbor_dist, neighbor_cache).get(target_repo.url, ())
                if not url_entries:
                    continue
                compatible_neighbors.append((neighbor_dist, neighbor_cache, url_entries))

                if expected_sha is not None:
                    for _, n_repo, repo_cache in url_entries:
                        if n_repo.type != 'git' or repo_cache.ref() != expected_sha:
                            continue
                        if not _is_source_entry_complete(repo_cache, target_config):
                            continue
                        verified_now = not ref_is_hash(target_repo.version)
                        copied = _project_source_repo_cache(
                            repo_cache, neighbor_cache.config, target_config, verified_now=verified_now
                        )
                        return copied, neighbor_dist
                    continue

                if ls_remote_failed:
                    continue

                for _, n_repo, repo_cache in url_entries:
                    if n_repo.type != target_repo.type or n_repo.version != target_repo.version:
                        continue
                    if not _is_source_entry_complete(repo_cache, target_config):
                        continue
                    last_update_time = repo_cache.last_update_time()
                    if min_update_delta > 0 and last_update_time is not None:
                        if _age_seconds(last_update_time, now=now) < min_update_delta:
                            copied = _project_source_repo_cache(
                                repo_cache, neighbor_cache.config, target_config, verified_now=False
                            )
                            return copied, neighbor_dist
                    if target_repo.type == 'git' and isinstance(repo_cache.ref(), str) and repo_cache.ref():
                        expired_git_candidates.append((neighbor_dist, neighbor_cache, repo_cache))

            if allow_ls_remote and expected_sha is None and not ls_remote_failed and expired_git_candidates:
                with self._lock:
                    ref_lock = self._ref_locks.setdefault(ref_key, threading.Lock())
                with ref_lock:
                    with self._lock:
                        already_known = ref_key in self.known_remote_refs
                        remote_hash = self.known_remote_refs.get(ref_key)
                    if not already_known:
                        remote_hash, err_msg, res = _resolve_git_remote_ref_details(target_repo.url, target_repo.version)
                        if remote_hash is not None:
                            self.record_remote_ref(target_repo.url, target_repo.version, remote_hash)
                        elif not (res and (res.get('rate_limited') or res.get('timed_out'))):
                            is_empty_ok = bool(res and res.get('returncode') == 0 and not (res.get('output') or '').strip())
                            if DistributionCache._should_record_ls_remote_failure(target_repo, res or {'returncode': 1}):
                                failure_err = err_msg or 'Remote reference "%s" not found in %s' % (target_repo.version, target_repo.url)
                                with self._lock:
                                    self.known_remote_refs[ref_key] = None
                                    self._failed_remote_refs[ref_key] = (failure_err, is_empty_ok or is_permanent_git_error(err_msg))
                if remote_hash is not None:
                    for neighbor_dist, neighbor_cache, url_entries in compatible_neighbors:
                        for _, n_repo, repo_cache in url_entries:
                            if n_repo.type != 'git' or repo_cache.ref() != remote_hash:
                                continue
                            if not _is_source_entry_complete(repo_cache, target_config):
                                continue
                            copied = _project_source_repo_cache(
                                repo_cache, neighbor_cache.config, target_config, verified_now=True
                            )
                            return copied, neighbor_dist

        return None, None


def _get_last_provider_fetch_info(dist, attr_name):
    providers = getattr(dist, attr_name, None)
    if not isinstance(providers, (list, tuple)):
        return None
    for mp in providers:
        info = getattr(mp, 'last_fetch_info', None)
        if isinstance(info, dict):
            return info
    return None


def _get_last_provider_fetch_infos(dist, attr_name):
    providers = getattr(dist, attr_name, None)
    if not isinstance(providers, (list, tuple)):
        return None
    for mp in providers:
        infos = getattr(mp, 'last_fetch_infos', None)
        if isinstance(infos, dict):
            return infos
    return None


def _resolve_fetch_status(info, content, resource_name):
    if info is not None:
        fetch_type = info.get('fetch_type') or 'unknown'
        status = info.get('status') or ('ok' if content is not None else 'not_found')
        return fetch_type, status
    if content is not None:
        return 'provider', 'ok'
    if resource_name == 'package.xml':
        return 'failed', 'failed'
    return 'provider', 'not_found'


def _get_cache_lock(cache):
    lock = getattr(cache, '_lock', None)
    if lock is not None and hasattr(lock, '__enter__') and hasattr(lock, '__exit__'):
        return lock
    return _noop_context()


def _cleanup_failed_release_pkg(cache, has_release_cache_dict, pkg_name, drop_keys):
    if not has_release_cache_dict:
        return
    with _get_cache_lock(cache):
        if pkg_name in cache.release_resources:
            pkg_data = cache.release_resources[pkg_name]
            pkg_data.pop('package.xml', None)
            set_truncation_entry(pkg_data, 'package.xml', None)
            for k in (drop_keys or ()):
                pkg_data.pop(k, None)
                set_truncation_entry(pkg_data, k, None)
            if set(pkg_data.keys()) <= {'version'}:
                del cache.release_resources[pkg_name]


def _has_github_release_provider(dist):
    from .manifest_provider.engine import provider_for
    from .manifest_provider.github import GitHubProvider
    providers = getattr(dist, '_manifest_providers', None)
    if not isinstance(providers, (list, tuple)):
        return False
    for mp in providers:
        inner = getattr(mp, '_manifest_providers', None)
        candidates = inner if isinstance(inner, (list, tuple)) else (mp,)
        for cand in candidates:
            if isinstance(provider_for(cand), GitHubProvider):
                return True
    return False


def _is_release_resource_cached(cache, has_release_cache_dict, pkg_name, resource_name):
    if not has_release_cache_dict:
        return False
    with _get_cache_lock(cache):
        pkg_data = cache.release_resources.get(pkg_name)
        if not isinstance(pkg_data, dict):
            return False
        if resource_name == 'package.xml':
            return bool(pkg_data.get('package.xml'))
        return resource_name in pkg_data


def _get_release_tag_safe(repo, pkg_name):
    try:
        return repo.get_release_tag(pkg_name)
    except Exception:
        return None


def _is_release_pkg_failed(cache, pkg_name, repo):
    if not isinstance(getattr(cache, 'failed_release_packages', None), dict):
        return False
    if not hasattr(cache, 'is_release_package_failed'):
        return False
    tag = _get_release_tag_safe(repo, pkg_name)
    return bool(
        cache.is_release_package_failed(
            pkg_name, getattr(repo, 'url', None), getattr(repo, 'version', None), tag=tag,
        )
    )


def _clear_release_pkg_failure(cache, pkg_name, repo):
    if (
        isinstance(getattr(cache, 'failed_release_packages', None), dict)
        and hasattr(cache, 'clear_release_package_failure')
    ):
        tag = _get_release_tag_safe(repo, pkg_name)
        cache.clear_release_package_failure(
            pkg_name, url=getattr(repo, 'url', None), version=getattr(repo, 'version', None), tag=tag,
        )


def _inherit_release_repo_failure(cache, pkg_name, repo, run_failures):
    if _is_release_pkg_failed(cache, pkg_name, repo):
        return True
    shared = run_failures.get_release_repo_failure(getattr(repo, 'url', None)) if run_failures is not None else None
    if shared is None:
        return False
    if hasattr(cache, 'record_release_package_failure'):
        cache.record_release_package_failure(
            pkg_name, getattr(repo, 'url', ''), getattr(repo, 'version', None),
            tag=_get_release_tag_safe(repo, pkg_name),
            error=shared.get('error'), permanent=True, failed_at=shared.get('failed_at'),
        )
    return True


def _validate_release_package_xml(
    dist_name, pkg_name, repo, content, cache, has_release_cache_dict, errors, drop_keys=None,
):
    """Validate fetched package.xml; return False if missing/invalid so callers can stop."""
    if not content:
        errors.append('%s: missing package.xml file for package "%s"' % (dist_name, pkg_name))
        _cleanup_failed_release_pkg(cache, has_release_cache_dict, pkg_name, drop_keys)
        return False
    try:
        pkg = parse_package_string(content)
    except InvalidPackage as e:
        errors.append('%s: invalid package.xml file for package "%s": %s' % (dist_name, pkg_name, e))
        _cleanup_failed_release_pkg(cache, has_release_cache_dict, pkg_name, drop_keys)
        if (
            isinstance(getattr(cache, 'failed_release_packages', None), dict)
            and hasattr(cache, 'record_release_package_failure')
        ):
            cache.record_release_package_failure(
                pkg_name,
                getattr(repo, 'url', ''),
                getattr(repo, 'version', None),
                tag=_get_release_tag_safe(repo, pkg_name),
                error='invalid package.xml: %s' % e,
                permanent=True,
            )
        return False
    if not re.match(r'^%s(-[\dA-z~\+\.]+)?$' % re.escape(pkg.version), repo.version):
        errors.append(
            '%s: different version in package.xml (%s) for package "%s" than for the repository (%s) '
            '(after removing the debian increment)'
            % (dist_name, pkg.version, pkg_name, repo.version)
        )
    return True


def _fetch_release_package_resources(
    dist, dist_name, cache, pkg_name, repo, all_release_resources,
    cache_config, neighbor_pool, has_release_cache_dict, active_profiler,
    rel_counts, rel_durations, errors, run_failures=None,
):
    """Fetch all enabled release resources for *pkg_name*, batching provider fetches when possible."""
    def _record_rel(fetch_type, dur_s):
        rel_counts[fetch_type] = rel_counts.get(fetch_type, 0) + 1
        rel_durations[fetch_type] = rel_durations.get(fetch_type, 0.0) + dur_s

    def _run_single(resource_name, use_neighbor=True, pre_neighbor=None):
        content, fetch_type, _, dur_s = _fetch_release_resource(
            dist, dist_name, cache, pkg_name, repo, resource_name,
            cache_config, neighbor_pool if use_neighbor else None,
            has_release_cache_dict, active_profiler,
            pre_neighbor=pre_neighbor, run_failures=run_failures,
        )
        _record_rel(fetch_type, dur_s)
        if resource_name == 'package.xml':
            return _validate_release_package_xml(
                dist_name, pkg_name, repo, content, cache, has_release_cache_dict, errors
            )
        return True

    supports_batch = (
        len(all_release_resources) > 1
        and hasattr(dist, '_supports_batched_release_fetch')
        and dist._supports_batched_release_fetch()
    )
    if not supports_batch:
        for resource_name in all_release_resources:
            if not _run_single(resource_name, use_neighbor=True):
                break
        return

    # 1. Resolve cache hits and neighbor copies first so only truly missing files hit providers.
    pending = []
    for resource_name in all_release_resources:
        if _is_release_resource_cached(cache, has_release_cache_dict, pkg_name, resource_name):
            if not _run_single(resource_name, use_neighbor=False):
                return
            continue
        if neighbor_pool is not None and has_release_cache_dict:
            found, copied_val, neighbor_dist, copied_trunc = neighbor_pool.find_release_resource(
                dist_name, pkg_name, repo, resource_name, cache_config
            )
            if found:
                if not _run_single(
                    resource_name, use_neighbor=False,
                    pre_neighbor=(copied_val, neighbor_dist, copied_trunc),
                ):
                    return
                continue
        pending.append(resource_name)

    if not pending:
        return
    if len(pending) == 1:
        _run_single(pending[0], use_neighbor=False)
        return
    _inherit_release_repo_failure(cache, pkg_name, repo, run_failures)

    # 2. Fetch all pending release resources in one provider query, attributed to pending[0]'s span.
    first_res = pending[0]
    first_type = 'release:%s' % first_res
    with active_profiler.span(
        first_type, kind='fetch', resource_type=first_type, target=pkg_name,
        dist_name=dist_name, deferred_label=True, report=True,
    ) as first_span:
        fetched = dist.get_release_resources(pkg_name, pending)
        infos = _get_last_provider_fetch_infos(dist, '_manifest_providers') or {}
        first_content = fetched.get(first_res)
        first_fetch_type, first_status = _resolve_fetch_status(
            infos.get(first_res), first_content, first_res
        )
        first_span.fetch_type = first_fetch_type
        first_span.status = first_status
        first_span.detail = (
            'version=%s' % repo.version
            if first_res == 'package.xml' and getattr(repo, 'version', None)
            else None
        )
    _record_rel(first_fetch_type, first_span.duration_s)

    if first_res == 'package.xml':
        if not _validate_release_package_xml(
            dist_name, pkg_name, repo, first_content, cache, has_release_cache_dict, errors,
            drop_keys=pending[1:],
        ):
            return

    for resource_name in pending[1:]:
        content = fetched.get(resource_name)
        fetch_type, status = _resolve_fetch_status(infos.get(resource_name), content, resource_name)
        active_profiler.record_instant_fetch(
            'release:%s' % resource_name, pkg_name, fetch_type, status=status,
            dist_name=dist_name, detail='batched', kind='fetch', emit_console=True,
        )
        _record_rel(fetch_type, 0.0)


def _fetch_release_resource(
    dist, dist_name, cache, pkg_name, repo, resource_name,
    cache_config, neighbor_pool, has_release_cache_dict, active_profiler,
    pre_neighbor=None, run_failures=None,
):
    """Fetch a single release resource via cache, local neighbor, or manifest providers,
    recording timing and emitting standardized framework output."""
    cache_lock = _get_cache_lock(cache)
    was_cached = _is_release_resource_cached(cache, has_release_cache_dict, pkg_name, resource_name)
    is_known_failed = False
    copied_from_neighbor = False
    neighbor_dist = None
    resource_type = 'release:%s' % resource_name

    with active_profiler.span(
        resource_type, kind='fetch', resource_type=resource_type, target=pkg_name,
        dist_name=dist_name, deferred_label=True, report=True,
    ) as fetch_span:
        neighbor_hit = pre_neighbor
        if (
            neighbor_hit is None
            and not was_cached
            and neighbor_pool is not None
            and has_release_cache_dict
        ):
            found, copied_val, n_dist, copied_trunc = neighbor_pool.find_release_resource(
                dist_name, pkg_name, repo, resource_name, cache_config
            )
            if found:
                neighbor_hit = (copied_val, n_dist, copied_trunc)
        if neighbor_hit is not None:
            copied_val, neighbor_dist, copied_trunc = neighbor_hit
            with cache_lock:
                pkg_entry = cache.release_resources.setdefault(pkg_name, {})
                if getattr(repo, 'version', None) is not None:
                    pkg_entry.setdefault('version', repo.version)
                pkg_entry[resource_name] = copied_val
                set_truncation_entry(pkg_entry, resource_name, copied_trunc)
                entry_complete = _is_release_entry_complete(pkg_entry, cache_config)
            if (resource_name == 'package.xml' and copied_val) or entry_complete:
                _clear_release_pkg_failure(cache, pkg_name, repo)
            copied_from_neighbor = True
        elif not was_cached:
            is_known_failed = _inherit_release_repo_failure(cache, pkg_name, repo, run_failures)

        if resource_name == 'package.xml':
            content = dist.get_release_package_xml(pkg_name)
        else:
            content = dist.get_release_resource(pkg_name, resource_name)

        detail_parts = []
        if copied_from_neighbor:
            fetch_type = 'local_neighbor'
            status = 'ok' if content is not None else 'not_found'
            detail_parts.append('neighbor=%s' % neighbor_dist)
        elif was_cached:
            fetch_type = 'cache'
            status = 'ok' if content is not None else 'not_found'
        elif is_known_failed:
            fetch_type = 'cached_failure'
            status = 'skipped'
        else:
            info = _get_last_provider_fetch_info(dist, '_manifest_providers')
            fetch_type, status = _resolve_fetch_status(info, content, resource_name)

        if resource_name == 'package.xml' and getattr(repo, 'version', None):
            detail_parts.append('version=%s' % repo.version)

        fetch_span.fetch_type = fetch_type
        fetch_span.status = status
        fetch_span.detail = ', '.join(detail_parts) if detail_parts else None

    return content, fetch_type, status, fetch_span.duration_s


@contextmanager
def _noop_context():
    yield


def _fetch_source_repo(
    dist, dist_name, cache, repo_name, source_repo,
    cache_config, neighbor_pool, has_source_cache_dict, active_profiler,
    run_failures=None,
):
    """Fetch a single source repository via cache, local neighbor, or manifest providers."""
    cache_lock = _get_cache_lock(cache)
    with cache_lock:
        was_cached = bool(
            has_source_cache_dict and cache.source_repo_resources.get(repo_name) is not None
        )
        is_known_failed = bool(
            not was_cached
            and hasattr(cache, 'is_source_repo_failed')
            and cache.is_source_repo_failed(repo_name, source_repo.url, source_repo.version)
        )
        shared_failure = (
            run_failures.get_source_failure(source_repo.url, source_repo.version)
            if not was_cached and not is_known_failed and run_failures is not None else None
        )
    copied_from_neighbor = False
    neighbor_dist = None

    with active_profiler.span(
        'source:repo', kind='fetch', resource_type='source:repo', target=repo_name,
        dist_name=dist_name, deferred_label=True, report=True,
    ) as fetch_span:
        if not was_cached and neighbor_pool is not None and has_source_cache_dict:
            copied_repo_cache, neighbor_dist = neighbor_pool.find_source_repo_cache(
                dist_name, source_repo, cache_config,
                allow_ls_remote=not (is_known_failed or shared_failure is not None),
            )
            if copied_repo_cache is not None:
                with cache_lock:
                    cache.source_repo_resources[repo_name] = copied_repo_cache
                    if hasattr(cache, 'clear_source_repo_failure'):
                        cache.clear_source_repo_failure(
                            repo_name, source_repo.url, source_repo.version
                        )
                copied_from_neighbor = True
        if not was_cached and not copied_from_neighbor and shared_failure is not None:
            if hasattr(cache, 'record_source_repo_failure'):
                cache.record_source_repo_failure(
                    repo_name, source_repo.url, source_repo.version,
                    error=shared_failure.get('error'),
                    permanent=shared_failure.get('permanent', False),
                    failed_at=shared_failure.get('failed_at'),
                )
            is_known_failed = True

        repo_cache = dist.get_source_repo_resources(repo_name)
        if (
            not was_cached
            and not copied_from_neighbor
            and neighbor_pool is not None
            and isinstance(repo_cache, SourceRepositoryCache)
            and getattr(source_repo, 'type', 'git') == 'git'
            and getattr(source_repo, 'version', None)
            and repo_cache.ref()
        ):
            neighbor_pool.record_remote_ref(
                source_repo.url, source_repo.version, repo_cache.ref()
            )

        detail_parts = []
        if copied_from_neighbor:
            fetch_type, status = 'local_neighbor', 'ok'
            detail_parts.append('neighbor=%s' % neighbor_dist)
        elif was_cached:
            fetch_type, status = 'cache', 'ok'
        elif is_known_failed:
            fetch_type, status = 'cached_failure', 'skipped'
        else:
            info = _get_last_provider_fetch_info(dist, '_source_manifest_providers')
            if info is not None:
                fetch_type = info.get('fetch_type') or 'unknown'
                status = info.get('status') or ('ok' if repo_cache is not None else 'failed')
            elif repo_cache is not None:
                fetch_type, status = 'provider', 'ok'
            else:
                fetch_type, status = 'failed', 'failed'

        if isinstance(repo_cache, SourceRepositoryCache):
            detail_parts.append('packages=%d' % len(repo_cache))
        fetch_span.fetch_type = fetch_type
        fetch_span.status = status
        fetch_span.detail = ', '.join(detail_parts) if detail_parts else None

    return fetch_type, status, fetch_span.duration_s


def _validate_cache_mode_flags(preclean, ignore_local, ignore_remote, cache_only):
    if preclean and cache_only:
        raise ValueError('Cannot combine preclean and cache_only')
    if ignore_local and ignore_remote and cache_only:
        raise ValueError('Cannot combine ignore_local, ignore_remote, and cache_only')


def _resolve_runtime_context(profiler, rate_limiter, debug, max_workers):
    effective_workers = _resolve_max_workers(max_workers)
    active_profiler = profiler if profiler is not None else get_active_profiler()
    if active_profiler is None:
        active_profiler = CacheProfiler(enabled=True, record_spans=False, debug=debug)
    elif debug:
        active_profiler.debug = True
    active_limiter = rate_limiter if rate_limiter is not None else get_active_rate_limiter()
    if active_limiter is None:
        active_limiter = RateLimiter()
    return effective_workers, active_profiler, active_limiter


def generate_distribution_caches(
    index, dist_names=None, preclean=False,
    ignore_local=False, include_source=False, debug=False, limit=None, config=None,
    output_dir=None, profiler=None, strict=True, min_update_delta=None,
    max_workers=None, rate_limiter=None, ignore_remote=False, cache_only=False,
    failure_retry_delta=None, permanent_failure_retry_delta=None,
):
    _validate_cache_mode_flags(preclean, ignore_local, ignore_remote, cache_only)
    effective_workers, active_profiler, active_limiter = _resolve_runtime_context(
        profiler, rate_limiter, debug, max_workers
    )

    with use_profiler(active_profiler), use_rate_limiter(active_limiter):
        needs_root = not active_profiler.has_active_span()
        root_ctx = (
            active_profiler.span('build_cache', kind='root')
            if needs_root else _noop_context()
        )
        with root_ctx:
            if os.path.isfile(index):
                index = path_to_url(index)
            index = get_index(index)

            if not dist_names:
                dist_names = sorted(index.distributions.keys())

            neighbor_pool = (
                None if (preclean or cache_only)
                else _NeighborCachePool(index=index, ignore_local=ignore_local, cache_dir=output_dir)
            )

            errors = []
            caches = {}
            session_cache = {}
            for dist_name in dist_names:
                with active_profiler.span('distro:%s' % dist_name, kind='distro', dist_name=dist_name):
                    try:
                        gen_kwargs = {}
                        if ignore_remote:
                            gen_kwargs['ignore_remote'] = True
                        if cache_only:
                            gen_kwargs['cache_only'] = True
                        cache = generate_distribution_cache(
                            index, dist_name, preclean=preclean,
                            ignore_local=ignore_local, include_source=include_source,
                            debug=debug, limit=limit, config=config,
                            neighbor_caches=neighbor_pool, cache_dir=output_dir,
                            profiler=active_profiler, strict=strict,
                            min_update_delta=min_update_delta, max_workers=effective_workers,
                            rate_limiter=active_limiter, session_cache=session_cache,
                            failure_retry_delta=failure_retry_delta,
                            permanent_failure_retry_delta=permanent_failure_retry_delta,
                            **gen_kwargs)
                    except RuntimeError as e:
                        errors.append(str(e))
                        continue
                    caches[dist_name] = cache
                    if neighbor_pool is not None and cache is not None:
                        neighbor_pool.add_cache(dist_name, cache)
                    if output_dir is not None and cache is not None:
                        write_extended = (config is not None) or (
                            cache_only and (
                                cache.config != CacheConfig.minimal()
                                or bool(getattr(cache, 'source_repo_resources', None))
                                or bool(getattr(cache, 'rosdep_resources', None))
                            )
                        )
                        write_distribution_cache(
                            dist_name,
                            cache,
                            include_source=include_source,
                            write_extended=write_extended,
                            output_dir=output_dir,
                            refresh_generated_at=not cache_only,
                        )
            if errors:
                raise RuntimeError('\n'.join(errors))
            return caches


def generate_distribution_cache(
    index, dist_name, preclean=False, ignore_local=False,
    include_source=False, debug=False, limit=None, config=None,
    neighbor_caches=None, cache_dir=None, profiler=None, strict=True,
    min_update_delta=None, max_workers=None, rate_limiter=None,
    session_cache=None, ignore_remote=False, cache_only=False,
    failure_retry_delta=None, permanent_failure_retry_delta=None,
):
    _validate_cache_mode_flags(preclean, ignore_local, ignore_remote, cache_only)
    effective_workers, active_profiler, active_limiter = _resolve_runtime_context(
        profiler, rate_limiter, debug, max_workers
    )

    with use_profiler(active_profiler), use_rate_limiter(active_limiter):
        needs_distro = active_profiler.current_dist_name() != dist_name
        distro_ctx = (
            active_profiler.span('distro:%s' % dist_name, kind='distro', dist_name=dist_name)
            if needs_distro else _noop_context()
        )
        with distro_ctx:
            return _generate_distribution_cache_impl(
                index, dist_name, preclean=preclean, ignore_local=ignore_local,
                include_source=include_source, debug=debug, limit=limit, config=config,
                neighbor_caches=neighbor_caches, cache_dir=cache_dir, active_profiler=active_profiler,
                strict=strict, min_update_delta=min_update_delta, max_workers=effective_workers,
                session_cache=session_cache, ignore_remote=ignore_remote, cache_only=cache_only,
                failure_retry_delta=failure_retry_delta,
                permanent_failure_retry_delta=permanent_failure_retry_delta,
            )


def _sync_distribution_metadata(cache, index, dist_name):
    """Populate or refresh REP-153 distribution metadata on *cache* from *index*."""
    if cache is None:
        return
    distributions = getattr(index, 'distributions', None)
    if not isinstance(distributions, dict):
        return
    dist_info = distributions.get(dist_name)
    if not isinstance(dist_info, dict):
        return
    if hasattr(cache, 'set_distribution_metadata'):
        cache.set_distribution_metadata(
            distribution_type=dist_info.get('distribution_type'),
            distribution_status=dist_info.get('distribution_status'),
            python_version=dist_info.get('python_version'),
        )


def _prefetch_github_release_batch(
    dist, dist_name, cache, release_work_items, all_release_resources,
    has_release_cache_dict, effective_workers, run_failures=None,
):
    prefetched_repos = []
    if not release_work_items or not _has_github_release_provider(dist):
        return prefetched_repos
    from .manifest_provider import github as github_mp
    gh_requests = []
    repos_by_url_tag = {}
    for _, pkg_name, repo in release_work_items:
        if getattr(repo, 'type', 'git') != 'git' or _is_release_pkg_failed(cache, pkg_name, repo):
            continue
        if run_failures is not None and run_failures.get_release_repo_failure(repo.url) is not None:
            continue
        missing_fps = [
            fp for fp in all_release_resources
            if not _is_release_resource_cached(cache, has_release_cache_dict, pkg_name, fp)
        ]
        if not missing_fps:
            continue
        try:
            release_tag = repo.get_release_tag(pkg_name)
        except KeyError:
            continue
        if not release_tag:
            continue
        gh_requests.append((repo.url, release_tag, missing_fps))
        repos_by_url_tag.setdefault((repo.url, release_tag), []).append(repo)

    if not gh_requests:
        return prefetched_repos

    with trace_operation(
        'cache:github_graphql_release_batch',
        fetch_type='github_graphql',
        target=dist_name,
    ) as gql_span:
        verified_tags, prefetched_files = github_mp.prefetch_github_release_resources(
            gh_requests, max_workers=effective_workers
        )
        gql_span.detail = 'requested=%d, tags=%d, files=%d' % (
            len(gh_requests), len(verified_tags), len(prefetched_files)
        )
    for (url, tag) in verified_tags:
        for repo in repos_by_url_tag.get((url, tag), ()):
            if hasattr(repo, 'record_verified_remote_tag'):
                repo.record_verified_remote_tag(tag)
    if prefetched_files:
        touched_ids = set()
        for (url, tag, norm_fp), content in prefetched_files.items():
            for repo in repos_by_url_tag.get((url, tag), ()):
                if id(repo) not in touched_ids:
                    touched_ids.add(id(repo))
                    prefetched_repos.append(repo)
                tag_map = getattr(repo, '_prefetched_tag_files', None)
                if tag_map is None:
                    tag_map = {}
                    repo._prefetched_tag_files = tag_map
                tag_map[(tag, norm_fp)] = content
    return prefetched_repos


def _run_release_fetch_phase(
    dist, dist_name, cache, cache_config, neighbor_pool,
    has_release_cache_dict, active_profiler, effective_workers,
    run_failures=None,
):
    effective_limit = cache_config.limit
    all_release_pkgs = sorted(dist.release_packages.keys())
    release_pkgs = all_release_pkgs[:effective_limit] if effective_limit is not None else all_release_pkgs
    all_release_resources = cache_config.enabled_release_resources()

    limit_note = (
        ' (limited to %d of %d)' % (len(release_pkgs), len(all_release_pkgs))
        if effective_limit is not None and len(all_release_pkgs) > effective_limit else ''
    )
    rel_worker_note = (
        ', %d workers' % min(effective_workers, len(release_pkgs))
        if effective_workers > 1 and len(release_pkgs) > 1 else ''
    )
    print(
        '- fetch release resources (%d packages%s%s: %s)'
        % (len(release_pkgs), limit_note, rel_worker_note, ', '.join(all_release_resources)),
        flush=True,
    )

    errors = []
    rel_counts = {}
    rel_durations = {}
    rel_phase_start = time.perf_counter()
    with active_profiler.span('phase:release_fetch', kind='phase', dist_name=dist_name):
        release_work_items = []
        for idx, pkg_name in enumerate(release_pkgs):
            repo = dist.repositories[dist.release_packages[pkg_name].repository_name].release_repository
            if repo.version is None:
                active_profiler.record_instant_fetch(
                    'release:package.xml', pkg_name, 'skipped',
                    status='skipped', dist_name=dist_name, detail='no version',
                    kind='fetch', emit_console=True,
                )
                rel_counts['skipped'] = rel_counts.get('skipped', 0) + 1
                continue
            if cache:
                if pkg_name in cache.release_resources:
                    cached_ver = cache.release_resources[pkg_name].get('version')
                    if cached_ver is not None and cached_ver != repo.version:
                        logger.debug("Invalidating package '%s' due to version mismatch" % pkg_name)
                        cache.release_resources[pkg_name] = {}
                if not _is_release_pkg_failed(cache, pkg_name, repo):
                    cache.release_resources.setdefault(pkg_name, {})['version'] = repo.version
            release_work_items.append((idx, pkg_name, repo))

        prefetched_repos = _prefetch_github_release_batch(
            dist, dist_name, cache, release_work_items, all_release_resources,
            has_release_cache_dict, effective_workers, run_failures=run_failures,
        )

        def _fetch_rel_item(item):
            idx, pkg_name, repo = item
            local_counts, local_durations, local_errors = {}, {}, []
            _fetch_release_package_resources(
                dist, dist_name, cache, pkg_name, repo, all_release_resources,
                cache_config, neighbor_pool, has_release_cache_dict, active_profiler,
                local_counts, local_durations, local_errors, run_failures=run_failures,
            )
            return idx, local_counts, local_durations, local_errors

        indexed_errors = []
        try:
            for idx, local_counts, local_durations, local_errors in _run_parallel(
                release_work_items, _fetch_rel_item, effective_workers, 'rosdistro-rel'
            ):
                for k, v in local_counts.items():
                    rel_counts[k] = rel_counts.get(k, 0) + v
                for k, v in local_durations.items():
                    rel_durations[k] = rel_durations.get(k, 0.0) + v
                if local_errors:
                    indexed_errors.append((idx, local_errors))
        finally:
            for repo in prefetched_repos:
                if hasattr(repo, '_prefetched_tag_files'):
                    delattr(repo, '_prefetched_tag_files')

        indexed_errors.sort(key=lambda item: item[0])
        for _, local_errors in indexed_errors:
            errors.extend(local_errors)

    print(
        format_phase_summary(
            'release fetch', rel_counts, rel_durations,
            time.perf_counter() - rel_phase_start, dist_name=dist_name,
        ),
        flush=True,
    )
    return errors


def _run_source_fetch_phase(
    dist, dist_name, cache, cache_config, neighbor_pool,
    has_source_cache_dict, active_profiler, effective_workers,
    run_failures=None,
):
    effective_limit = cache_config.limit
    all_repos = sorted(dist.repositories.keys())
    repos_to_scan = all_repos[:effective_limit] if effective_limit is not None else all_repos
    src_limit_note = (
        ' (limited to %d of %d)' % (len(repos_to_scan), len(all_repos))
        if effective_limit is not None and len(all_repos) > effective_limit else ''
    )
    worker_note = (
        ', %d workers' % min(effective_workers, len(repos_to_scan))
        if effective_workers > 1 and len(repos_to_scan) > 1 else ''
    )
    print(
        '- fetch source repositories (%d repositories%s%s)'
        % (len(repos_to_scan), src_limit_note, worker_note),
        flush=True,
    )

    src_counts = {}
    src_durations = {}
    src_phase_start = time.perf_counter()
    with active_profiler.span('phase:source_fetch', kind='phase', dist_name=dist_name):
        repos_with_source = []
        for repo_name in repos_to_scan:
            repo_entry = dist.repositories[repo_name]
            source_repo = (
                repo_entry.source_repository
                if repo_entry.source_repository is not None or not cache_config.fallback_src_to_doc
                else repo_entry.doc_repository
            )
            if source_repo is None:
                active_profiler.record_instant_fetch(
                    'source:repo', repo_name, 'skipped',
                    status='skipped', dist_name=dist_name, detail='no source or doc entry',
                    kind='fetch', emit_console=True,
                )
                src_counts['skipped'] = src_counts.get('skipped', 0) + 1
                continue
            repos_with_source.append((repo_name, source_repo))

        def _fetch_item(item):
            repo_name, source_repo = item
            return _fetch_source_repo(
                dist, dist_name, cache, repo_name, source_repo,
                cache_config, neighbor_pool, has_source_cache_dict, active_profiler,
                run_failures=run_failures,
            )

        for fetch_type, _, dur_s in _run_parallel(
            repos_with_source, _fetch_item, effective_workers, 'rosdistro-src'
        ):
            src_counts[fetch_type] = src_counts.get(fetch_type, 0) + 1
            src_durations[fetch_type] = src_durations.get(fetch_type, 0.0) + dur_s

    print(
        format_phase_summary(
            'source fetch', src_counts, src_durations,
            time.perf_counter() - src_phase_start, dist_name=dist_name,
        ),
        flush=True,
    )


def _generate_distribution_cache_impl(
    index, dist_name, preclean=False, ignore_local=False,
    include_source=False, debug=False, limit=None, config=None,
    neighbor_caches=None, cache_dir=None, active_profiler=None, strict=True,
    min_update_delta=None, max_workers=None, session_cache=None,
    ignore_remote=False, cache_only=False, failure_retry_delta=None,
    permanent_failure_retry_delta=None,
):
    _validate_cache_mode_flags(preclean, ignore_local, ignore_remote, cache_only)
    effective_workers = _resolve_max_workers(max_workers)
    cache_config = CacheConfig.from_input(
        config,
        include_source=include_source,
        limit=limit,
        min_update_delta=min_update_delta,
        failure_retry_delta=failure_retry_delta,
        permanent_failure_retry_delta=permanent_failure_retry_delta,
    )
    if preclean or cache_only:
        neighbor_pool = None
    elif isinstance(neighbor_caches, _NeighborCachePool):
        neighbor_pool = neighbor_caches
    else:
        neighbor_pool = _NeighborCachePool(
            index=index, ignore_local=ignore_local, initial_caches=neighbor_caches,
            cache_dir=cache_dir,
        )

    get_cached_kwargs = {}
    if cache_dir not in (None, '', '.'):
        get_cached_kwargs['cache_dir'] = cache_dir
    if neighbor_pool is not None:
        get_cached_kwargs['known_remote_refs'] = neighbor_pool.known_remote_refs
        preloaded = neighbor_pool.take_local_cache(dist_name)
        if preloaded is not None:
            get_cached_kwargs['preloaded_cache'] = preloaded
    if effective_workers > 1:
        get_cached_kwargs['max_workers'] = effective_workers
    if ignore_remote:
        get_cached_kwargs['ignore_remote'] = True
    if cache_only:
        get_cached_kwargs['cache_only'] = True
    dist, cache = _get_cached_distribution(
        index, dist_name, preclean=preclean, ignore_local=ignore_local,
        include_source=include_source, config=cache_config, **get_cached_kwargs)
    if cache_only:
        if cache is not None:
            _sync_distribution_metadata(cache, index, dist_name)
        return cache
    if cache is not None:
        cache.config = cache_config
        _sync_distribution_metadata(cache, index, dist_name)

    run_failures = (
        session_cache.setdefault('_run_failures', RunFailureRegistry())
        if isinstance(session_cache, dict) else None
    )
    if run_failures is not None:
        for attr, cls in (('_manifest_providers', CachedManifestProvider), ('_source_manifest_providers', CachedSourceManifestProvider)):
            for mp in getattr(dist, attr, None) or ():
                if isinstance(mp, cls):
                    mp._run_failures = run_failures
    failed_refs = {}
    if neighbor_pool is not None:
        with neighbor_pool._lock:
            failed_refs = dict(neighbor_pool._failed_remote_refs)
    if cache is not None and (run_failures is not None or failed_refs):
        session_failed_src = getattr(cache, '_session_failed_source_repos', None) or ()
        for fail_entry in (getattr(cache, 'failed_source_repos', None) or {}).values():
            key = (fail_entry.get('url'), fail_entry.get('version')) if isinstance(fail_entry, dict) else None
            if key is None or key not in session_failed_src:
                continue
            if key in failed_refs and fail_entry.get('error') == _truncate_failure_error('Remote reference "%s" unavailable in %s' % (key[1], key[0])):
                fail_entry['error'] = _truncate_failure_error(failed_refs[key][0])
                fail_entry['permanent'] = failed_refs[key][1]
            if run_failures is not None:
                err_text, is_perm = fail_entry.get('error'), bool(fail_entry.get('permanent'))
                run_failures.record_source_failure(
                    key[0], key[1], error=err_text, permanent=is_perm,
                    repo_level=is_perm and is_permanent_git_error(err_text),
                    failed_at=fail_entry.get('failed_at'),
                )

    has_release_cache_dict = isinstance(getattr(cache, 'release_resources', None), dict)
    has_source_cache_dict = isinstance(getattr(cache, 'source_repo_resources', None), dict)

    errors = _run_release_fetch_phase(
        dist, dist_name, cache, cache_config, neighbor_pool,
        has_release_cache_dict, active_profiler, effective_workers,
        run_failures=run_failures,
    )

    if include_source or cache_config.has_any_source_enabled():
        _run_source_fetch_phase(
            dist, dist_name, cache, cache_config, neighbor_pool,
            has_source_cache_dict, active_profiler, effective_workers,
            run_failures=run_failures,
        )

    if cache is not None and cache_config['rosdep'].get('enabled'):
        from .rosdep_cache import build_rosdep_cache
        with active_profiler.span('phase:rosdep_fetch', kind='phase', dist_name=dist_name):
            merge_candidates = None if preclean else getattr(cache, '_rosdep_merge_candidates', None)
            if hasattr(cache, '_rosdep_merge_candidates'):
                cache._rosdep_merge_candidates = None
            prev_rosdep_attr = None if preclean else getattr(cache, 'rosdep_resources', None)
            if isinstance(merge_candidates, (list, tuple)) and merge_candidates:
                prev_rosdep = merge_candidates[0]
                extra_rosdep = list(merge_candidates[1:])
                if isinstance(prev_rosdep_attr, dict) and prev_rosdep_attr:
                    extra_rosdep.append(prev_rosdep_attr)
            else:
                prev_rosdep = prev_rosdep_attr
                extra_rosdep = None
            cache.rosdep_resources = build_rosdep_cache(
                index, cache_config['rosdep'], distribution_file=getattr(cache, 'distribution_file', None),
                previous_cache=prev_rosdep, extra_previous_caches=extra_rosdep,
                session_cache=session_cache, dist_name=dist_name)
    elif cache is not None and hasattr(cache, '_rosdep_merge_candidates'):
        cache._rosdep_merge_candidates = None

    if errors:
        if strict:
            raise RuntimeError('\n'.join(errors))
        logger.warning(
            'Completed cache build for "%s" with %d release package error(s) '
            '(continuing; omit --no-strict to treat as fatal):',
            dist_name, len(errors),
        )
        for error in errors:
            logger.error(error)

    return cache


class CacheYamlDumper(yaml.SafeDumper):
    """ A yaml dumper specific to dumping the serialized rosdistro cache file.

    Allows long lines and direct unicode representation. This avoids writing escape
    sequences, line continuations, and other noise into the cache file. Also permits
    long strings to alias each other (by default only objects do).
    """

    def __init__(self, *args, **kwargs):
        kwargs['width'] = 10000
        kwargs['allow_unicode'] = True
        super(CacheYamlDumper, self).__init__(*args, **kwargs)

    def ignore_aliases(self, content):
        """ Allow long strings that look like package XML to alias to each other in the YAML output. """
        return not (isinstance(content, str) and '<package' in content)

    def represent_mapping(self, tag, mapping, flow_style=False):
        """ Gives compact representation for the distribution_file section, while allowing the package
            XML cache sections room to breathe."""
        if any([x in mapping for x in ('source', 'release', 'doc')]):
            flow_style = True
        return yaml.SafeDumper.represent_mapping(self, tag, mapping, flow_style)


def _serialize_extended_json(data):
    return json.dumps(
        data,
        separators=(',', ':'),
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    ).encode('utf-8')


def _read_existing_gzip_plain(target_path):
    if not os.path.isfile(target_path):
        return None
    try:
        with open(target_path, 'rb') as f:
            raw = f.read()
        return decompress_gzip(raw)
    except Exception:
        return None


_UMASK_LOCK = threading.Lock()


def _target_file_mode(abs_target):
    try:
        return stat.S_IMODE(os.stat(abs_target).st_mode)
    except FileNotFoundError:
        with suppress(OSError), open('/proc/self/status', 'r', encoding='utf-8') as sf:
            for line in sf:
                if line.startswith('Umask:'):
                    return 0o666 & ~int(line.split(':', 1)[1].strip(), 8)
        with _UMASK_LOCK:
            u = os.umask(0o022)
            os.umask(u)
        return 0o666 & ~u


def _write_bytes_atomic(target_path, data_bytes):
    abs_target = os.path.abspath(target_path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            'wb', dir=os.path.dirname(abs_target),
            prefix='.%s.' % os.path.basename(abs_target), suffix='.tmp', delete=False,
        ) as f:
            tmp_path = f.name
            f.write(data_bytes)
        if os.name != 'nt':
            os.chmod(tmp_path, _target_file_mode(abs_target))
        os.replace(tmp_path, target_path)
    except BaseException:
        if tmp_path is not None:
            with suppress(OSError):
                os.unlink(tmp_path)
        raise


def _write_cache_file(
    dist_name, filename, target_path, fetch_type, data_bytes, compression=None,
):
    detail = ('path=%s' % target_path) if target_path != filename else None
    with trace_fetch(
        'cache:write', filename, fetch_type, dist_name=dist_name, detail=detail, deferred_label=True
    ) as wspan:
        unchanged = False
        if compression == 'gzip':
            prior_plain = _read_existing_gzip_plain(target_path)
            if prior_plain is not None and prior_plain == data_bytes:
                unchanged = True
            else:
                with trace_operation('gzip:write', target=filename):
                    _write_bytes_atomic(target_path, compress_gzip(data_bytes))
        else:
            if os.path.isfile(target_path):
                try:
                    with open(target_path, 'rb') as f:
                        if f.read() == data_bytes:
                            unchanged = True
                except OSError:
                    pass
            if not unchanged:
                _write_bytes_atomic(target_path, data_bytes)
        wspan.status = 'unchanged' if unchanged else 'ok'


def write_distribution_cache(
    dist_name, cache, include_source=False, write_extended=False, output_dir='.',
    refresh_generated_at=True,
):
    """Serialize and write cache files for a single distribution."""
    if output_dir not in (None, '', '.'):
        os.makedirs(output_dir, exist_ok=True)

    def _target(filename):
        return filename if output_dir in (None, '', '.') else os.path.join(output_dir, filename)

    with trace_span('phase:write_cache', kind='phase', dist_name=dist_name):
        # Write the legacy Format 2 minimal cache
        with trace_operation('yaml:dump', fetch_type='legacy_yaml', target=dist_name):
            legacy_data = yaml.dump(
                cache.get_legacy_data(include_source=include_source), Dumper=CacheYamlDumper
            ).encode('utf-8')
        legacy_yaml_name = '%s-cache.yaml' % dist_name
        _write_cache_file(
            dist_name, legacy_yaml_name, _target(legacy_yaml_name),
            'legacy_yaml', legacy_data, compression=None,
        )
        legacy_gz_name = '%s-cache.yaml.gz' % dist_name
        _write_cache_file(
            dist_name, legacy_gz_name, _target(legacy_gz_name),
            'legacy_gzip', legacy_data, compression='gzip',
        )

        # Write the extended Format 3 cache when requested (e.g. --config or --extended)
        if write_extended:
            extended_json_name = '%s-extended-cache.json' % dist_name
            extended_json_path = _target(extended_json_name)
            extended_gz_name = '%s-extended-cache.json.gz' % dist_name
            extended_gz_path = _target(extended_gz_name)

            with trace_operation('json:dump', fetch_type='extended_json', target=dist_name):
                if refresh_generated_at or cache.generated_at is None:
                    cache.generated_at = format_utc_timestamp(strip_microseconds=True)
                from .rosdep_cache import _stringify_dict_keys
                ext_data = _stringify_dict_keys(cache.get_data(version=3))
                extended_data = _serialize_extended_json(ext_data)

            _write_cache_file(
                dist_name, extended_json_name, extended_json_path,
                'extended_json', extended_data, compression=None,
            )
            _write_cache_file(
                dist_name, extended_gz_name, extended_gz_path,
                'extended_gzip', extended_data, compression='gzip',
            )


def _get_cached_distribution(
    index, dist_name, preclean=False, ignore_local=False,
    include_source=False, config=None, known_remote_refs=None, preloaded_cache=None,
    cache_dir=None, max_workers=None, ignore_remote=False, cache_only=False,
):
    _validate_cache_mode_flags(preclean, ignore_local, ignore_remote, cache_only)
    if cache_only:
        print('Load cache for "%s" (cache-only)' % dist_name, flush=True)
    else:
        print('Build cache for "%s"' % dist_name, flush=True)
    cache_config = CacheConfig.from_input(config, include_source=include_source)
    local_cache = None
    local_path = None
    remote_cache = None
    last_error = None

    with trace_span('phase:load_cache', kind='phase', dist_name=dist_name):
        if not preclean:
            # 1. Load local cache (if available and not ignored)
            if not ignore_local:
                if preloaded_cache is not None:
                    with trace_fetch('cache:load', dist_name, 'local_preloaded', dist_name=dist_name) as local_span:
                        local_cache, local_path = preloaded_cache
                        local_span.detail = 'path=%s' % local_path
                else:
                    for candidate in _iter_local_cache_files(dist_name, cache_dir=cache_dir):
                        with trace_fetch(
                            'cache:load', dist_name, 'local_file', dist_name=dist_name, deferred_label=True
                        ) as local_span:
                            try:
                                local_cache, _ = _load_local_cache_file(dist_name, path=candidate)
                                local_path = candidate
                                local_span.status = 'ok'
                                local_span.detail = 'path=%s' % candidate
                                break
                            except Exception as e:
                                last_error = e
                                local_span.status = 'failed'
                                local_span.detail = 'path=%s (%s)' % (candidate, e)
                                logger.warning(
                                    'Failed to load local cache "%s" for "%s": %s'
                                    % (candidate, dist_name, e)
                                )

            # 2. Load remote cache (if configured in index and not ignored)
            if not ignore_remote and _has_remote_cache_url(index, dist_name):
                with trace_fetch(
                    'cache:load', dist_name, 'remote_cache', dist_name=dist_name, deferred_label=True
                ) as remote_span:
                    skipped_remote = False
                    try:
                        remote_cache, remote_variant, skipped_reason = _load_remote_cache(
                            index, dist_name, local_path=local_path
                        )
                        if skipped_reason == 'same_file':
                            skipped_remote = True
                            remote_span.status = 'skipped'
                            remote_span.detail = 'same_file'
                        elif remote_cache is not None:
                            remote_span.status = 'ok'
                            remote_span.detail = remote_variant
                        else:
                            skipped_remote = True
                            remote_span.status = 'not_found'
                    except Exception as e:
                        last_error = e
                        is_404 = isinstance(e, HTTPError) and getattr(e, 'code', None) == 404
                        remote_span.status = 'not_found' if is_404 else 'failed'
                        if local_cache is not None:
                            remote_span.detail = 'fallback to local (%s)' % e
                            logger.debug(
                                'Failed to fetch remote cache for "%s", using local cache only: %s'
                                % (dist_name, e)
                            )
                        else:
                            remote_span.detail = 'fallback (%s)' % e
                            logger.debug('Failed to fetch remote cache for "%s": %s' % (dist_name, e))
                    remote_span.emit_report = not skipped_remote and (
                        remote_cache is not None or local_cache is not None or cache_only
                    )

        if local_cache is None and remote_cache is None:
            if cache_only:
                msg = 'No local or remote cache available for "%s" in cache-only mode' % dist_name
                if last_error is not None:
                    msg += ' (%s)' % last_error
                raise RuntimeError(msg)
            scratch_detail = ('fallback (%s)' % last_error) if last_error is not None else None
            with trace_fetch(
                'cache:load', dist_name, 'scratch', dist_name=dist_name, detail=scratch_detail
            ):
                pass

    with trace_span('phase:update_cache', kind='phase', dist_name=dist_name):
        if cache_only:
            if local_cache is not None and remote_cache is not None:
                with trace_operation('cache:merge_offline', target=dist_name):
                    cache = DistributionCache.merge_caches(local_cache, remote_cache)
            else:
                cache = local_cache if local_cache is not None else remote_cache
            _sync_distribution_metadata(cache, index, dist_name)
        else:
            rosdep_candidates = []
            if cache_config['rosdep'].get('enabled'):
                for cand in (local_cache, remote_cache):
                    if (
                        cand is not None
                        and isinstance(getattr(cand, 'rosdep_resources', None), dict)
                        and cand.rosdep_resources
                    ):
                        rosdep_candidates.append(
                            (cand.rosdep_resources, copy.deepcopy(cand.config['rosdep']))
                        )

            if local_cache is not None and remote_cache is not None:
                primary_cache = local_cache
                secondary_caches = [('remote', remote_cache)]
            elif local_cache is not None:
                primary_cache = local_cache
                secondary_caches = None
            elif remote_cache is not None:
                primary_cache = remote_cache
                secondary_caches = None
            else:
                primary_cache = None
                secondary_caches = None

            if primary_cache is not None:
                with trace_operation('cache:apply_config', target=dist_name):
                    primary_cache.apply_config(cache_config)
                    if secondary_caches:
                        for _, sec_cache in secondary_caches:
                            sec_cache.apply_config(cache_config)
                # get current distribution file
                with trace_operation('cache:fetch_dist_file', target=dist_name):
                    rel_file_data = _get_dist_file_data(index, dist_name, 'distribution')
                # since format 2 of the index file might contain a single value rather than a list
                if not isinstance(rel_file_data, list):
                    rel_file_data = [rel_file_data]
                # if we're not including the source portion of the cache, strip it out of the existing cache
                # in order to skip the potentially lengthy cache invalidation process.
                if not (include_source or cache_config.has_any_source_enabled()):
                    primary_cache.source_repo_resources = {}
                    primary_cache.failed_source_repos = {}
                    if secondary_caches:
                        for _, sec_cache in secondary_caches:
                            sec_cache.source_repo_resources = {}
                            sec_cache.failed_source_repos = {}
                # update cache with current distribution file, validating and merging candidates.
                update_kwargs = {
                    'known_remote_refs': known_remote_refs,
                    'max_workers': max_workers,
                }
                if secondary_caches:
                    update_kwargs['secondary_caches'] = secondary_caches
                primary_cache.update_distribution(rel_file_data, **update_kwargs)
                cache = primary_cache
                if rosdep_candidates:
                    cache._rosdep_merge_candidates = rosdep_candidates
            else:
                # get empty cache with distribution file
                with trace_operation('cache:fetch_dist_file', target=dist_name):
                    distribution_file_data = _get_dist_file_data(index, dist_name, 'distribution')
                cache = DistributionCache(dist_name, distribution_file_data=distribution_file_data, config=cache_config)

            _sync_distribution_metadata(cache, index, dist_name)

    # get distribution
    return get_cached_distribution(index, dist_name, cache=cache, allow_lazy_load=not cache_only), cache
