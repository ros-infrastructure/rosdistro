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
import sys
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


def generate_distribution_caches(
    index, dist_names=None, preclean=False,
    ignore_local=False, include_source=False, debug=False
):
    if os.path.isfile(index):
        index = 'file://' + os.path.abspath(index)
    index = get_index(index)

    if not dist_names:
        dist_names = sorted(index.distributions.keys())

    errors = []
    caches = {}
    for dist_name in dist_names:
        try:
            cache = generate_distribution_cache(
                index, dist_name, preclean=preclean,
                ignore_local=ignore_local, include_source=include_source, debug=debug)
        except RuntimeError as e:
            errors.append(str(e))
            continue
        caches[dist_name] = cache
    if errors:
        raise RuntimeError('\n'.join(errors))
    return caches


def generate_distribution_cache(index, dist_name, preclean=False, ignore_local=False,
                                include_source=False, debug=False):
    dist, cache = _get_cached_distribution(
        index, dist_name, preclean=preclean, ignore_local=ignore_local,
        include_source=include_source)

    print('- fetch missing release manifests')
    errors = []
    for pkg_name in sorted(dist.release_packages.keys()):
        repo = dist.repositories[dist.release_packages[pkg_name].repository_name].release_repository
        if repo.version is None:
            if debug:
                print('  - skip "%s" since it has no version' % pkg_name)
            continue
        if debug:
            print('  - fetch "%s"' % pkg_name)
        else:
            sys.stdout.write('.')
            sys.stdout.flush()
        # check that package.xml is fetchable
        old_package_xml = None
        if cache and pkg_name in cache.release_package_xmls:
            old_package_xml = cache.release_package_xmls[pkg_name]
        package_xml = dist.get_release_package_xml(pkg_name)
        if not package_xml:
            errors.append('%s: missing package.xml file for package "%s"' % (dist_name, pkg_name))
            continue
        # check that package.xml is parseable
        try:
            pkg = parse_package_string(package_xml)
        except InvalidPackage as e:
            errors.append('%s: invalid package.xml file for package "%s": %s' % (dist_name, pkg_name, e))
            continue
        # check that version numbers match (at least without deb inc)
        if not re.match(r'^%s(-[\dA-z~\+\.]+)?$' % re.escape(pkg.version), repo.version):
            errors.append('%s: different version in package.xml (%s) for package "%s" than for the repository (%s) (after removing the debian increment)' % (dist_name, pkg.version, pkg_name, repo.version))

        if package_xml != old_package_xml:
            print("  - updated manifest of package '%s' to version '%s'" % (pkg_name, pkg.version))

    if not debug:
        print('')

    if include_source:
        print('- fetch source repository manifests')
        for repo_name in sorted(dist.repositories.keys()):
            if dist.repositories[repo_name].source_repository:
                dist.get_source_repo_package_xmls(repo_name)
                if debug:
                    print('  - fetch "%s"' % repo_name)
                else:
                    sys.stdout.write('.')
                    sys.stdout.flush()
            else:
                if debug:
                    print('  - skip "%s" since it has no source entry.' % repo_name)
                continue

    if not debug:
        print('')

    if errors:
        raise RuntimeError('\n'.join(errors))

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
