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

import datetime
import threading
import time

from rosdistro import logger
from rosdistro.cache_profiler import trace_operation, trace_span
from rosdistro.fetch_reporter import get_active_reporter, get_provider_name, report_fetch
from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
from rosdistro.manifest_provider.chain import (
    ProviderAttempt,
    REJECT,
    call_release_provider,
    call_source_provider,
    format_attempts,
    provider_display_name,
    run_provider_chain,
    select_relevant_attempts,
)
from rosdistro.manifest_provider.engine import (
    ManifestQuery,
    execute_query,
    provider_for,
)
from rosdistro.manifest_provider.sanitize import (  # noqa: F401
    DOC_METADATA_FILENAME_MAP,
    DOC_METADATA_KEYS,
    TRUNCATION_KEY,
    get_truncation_entry,
    sanitize_and_truncate_docs,
    sanitize_interface_definition,
    sanitize_xml,
    set_truncation_entry,
    truncate_doc_with_metadata,
)
from rosdistro.manifest_provider.tree import (  # noqa: F401
    DEFAULT_SOURCE_FILEPATHS,
    IGNORE_MARKERS,
    PACKAGE_ASSET_LIST_RESOURCES,
    PACKAGE_DICT_RESOURCES,
    PACKAGE_INTERFACE_DEFINITION_RESOURCES,
    PACKAGE_LAUNCH_SUMMARIES_RESOURCE,
    PACKAGE_PLUGIN_DEFINITIONS_RESOURCE,
    ROOT_DOC_CANDIDATES,
    is_launch_file,
    list_local_repo_files,
    partition_repo_tree,
)
from rosdistro.rate_limiter import HostRateLimitError


class _CachedProviderBase(object):

    def __init__(self, distribution_cache):
        self._distribution_cache = distribution_cache
        self._local = threading.local()
        self.last_fetch_info = None

    @property
    def last_fetch_info(self):
        return getattr(self._local, 'last_fetch_info', None)

    @last_fetch_info.setter
    def last_fetch_info(self, value):
        self._local.last_fetch_info = value

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop('_local', None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._local = threading.local()

    def _get_max_lines(self, filepath):
        return 100

    def _sanitize_resource_with_metadata(self, filepath, content, existing_truncation=None):
        if content is None:
            return None, None
        if isinstance(content, list):
            return list(content), None
        if isinstance(content, dict):
            if filepath == PACKAGE_PLUGIN_DEFINITIONS_RESOURCE:
                with trace_operation('sanitize:xml', target=filepath):
                    normalized_items = []
                    for k, v in content.items():
                        norm_k = (k if isinstance(k, str) else str(k)).replace('\\', '/')
                        if isinstance(v, str):
                            try:
                                norm_v = sanitize_xml(v)
                            except Exception as e:
                                logger.warning(
                                    'Unable to sanitize malformed plugin XML "%s": %s' % (norm_k, e)
                                )
                                norm_v = None
                        else:
                            norm_v = v
                        normalized_items.append((norm_k, norm_v))
                    normalized_items.sort(key=lambda kv: kv[0])
                    return dict(normalized_items), None
            if filepath == PACKAGE_LAUNCH_SUMMARIES_RESOURCE:
                normalized_items = [
                    ((k if isinstance(k, str) else str(k)).replace('\\', '/'), v)
                    for k, v in content.items()
                ]
                normalized_items.sort(key=lambda kv: kv[0])
                return dict(normalized_items), None
            with trace_operation('sanitize:interface', target=filepath):
                normalized_items = [
                    (
                        (k if isinstance(k, str) else str(k)).replace('\\', '/'),
                        sanitize_interface_definition(v) if isinstance(v, str) else v,
                    )
                    for k, v in content.items()
                ]
                normalized_items.sort(key=lambda kv: kv[0])
                return dict(normalized_items), None
        if filepath == 'package.xml':
            with trace_operation('sanitize:xml', target=filepath):
                return sanitize_xml(content), None
        with trace_operation('sanitize:docs', target=filepath):
            return truncate_doc_with_metadata(
                content,
                max_length=self._get_max_lines(filepath),
                existing_truncation=existing_truncation,
            )

    def _sanitize_resource(self, filepath, content):
        return self._sanitize_resource_with_metadata(filepath, content)[0]

    def _record_and_report(
        self,
        resource_type,
        target,
        fetch_type,
        status,
        start_s,
        provider=None,
        dist_name=None,
        detail=None,
        emit_report=True,
    ):
        info = {
            'fetch_type': fetch_type,
            'status': status,
            'provider': provider,
        }
        self.last_fetch_info = info
        if not emit_report:
            return info
        reporter = get_active_reporter()
        if reporter is not None and reporter.has_enclosing_fetch():
            return info
        report_fetch(
            resource_type,
            target,
            fetch_type,
            status=status,
            duration_s=time.perf_counter() - start_s,
            dist_name=dist_name,
            detail=detail,
            level='top',
        )
        return info


class CachedManifestProvider(_CachedProviderBase):

    def __init__(self, distribution_cache, manifest_providers=None):
        super(CachedManifestProvider, self).__init__(distribution_cache)
        self._manifest_providers = manifest_providers
        self._failed_requests = set()
        self._failed_tags = set()
        self._lock = threading.RLock()
        self._inflight_locks = {}
        self.last_fetch_infos = {}

    def __getstate__(self):
        state = super(CachedManifestProvider, self).__getstate__()
        state.pop('_lock', None)
        state.pop('_inflight_locks', None)
        return state

    def __setstate__(self, state):
        super(CachedManifestProvider, self).__setstate__(state)
        self._lock = threading.RLock()
        self._inflight_locks = {}

    def _get_cache_lock(self):
        lock = getattr(self._distribution_cache, '_lock', None)
        if lock is not None and hasattr(lock, '__enter__') and hasattr(lock, '__exit__'):
            return lock
        return self._lock

    def _get_tag_lock(self, tag_key):
        with self._lock:
            lock = self._inflight_locks.get(tag_key)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[tag_key] = lock
            return lock

    @property
    def last_fetch_infos(self):
        infos = getattr(self._local, 'last_fetch_infos', None)
        if infos is None:
            infos = {}
            self._local.last_fetch_infos = infos
        return infos

    @last_fetch_infos.setter
    def last_fetch_infos(self, value):
        self._local.last_fetch_infos = value

    @staticmethod
    def _get_release_tag_safe(repo, pkg_name):
        try:
            return repo.get_release_tag(pkg_name)
        except Exception:
            return None

    @staticmethod
    def _get_release_failure_key(repo, pkg_name):
        try:
            tag = repo.get_release_tag(pkg_name)
        except Exception:
            tag = (repo.version, pkg_name)
        return (repo.url, tag)

    @staticmethod
    def _is_rate_limited_attempts(attempts, permanent):
        relevant = select_relevant_attempts(attempts)
        return (
            not permanent
            and bool(relevant)
            and isinstance(relevant[-1][1], HostRateLimitError)
        )

    def _is_cached_release_failure(self, repo, pkg_name):
        if not hasattr(self._distribution_cache, 'is_release_package_failed'):
            return False
        tag = self._get_release_tag_safe(repo, pkg_name)
        return bool(
            self._distribution_cache.is_release_package_failed(
                pkg_name, repo.url, repo.version, tag=tag,
            )
        )

    def _record_cached_release_failure(self, repo, pkg_name, attempts, permanent):
        if hasattr(self._distribution_cache, 'record_release_package_failure'):
            summary = format_attempts(attempts, multiline=False) or None
            tag = self._get_release_tag_safe(repo, pkg_name)
            self._distribution_cache.record_release_package_failure(
                pkg_name,
                repo.url,
                repo.version,
                tag=tag,
                error=summary,
                permanent=permanent,
            )

    def _clear_cached_release_failure(self, repo, pkg_name):
        if hasattr(self._distribution_cache, 'clear_release_package_failure'):
            tag = self._get_release_tag_safe(repo, pkg_name)
            self._distribution_cache.clear_release_package_failure(
                pkg_name, url=repo.url, version=repo.version, tag=tag,
            )

    def _get_max_lines(self, filepath):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and hasattr(config, 'get_release_resource_max_lines'):
            return config.get_release_resource_max_lines(filepath)
        return 100

    def _log_release_failure(self, filepath, pkg_name, repo_url, attempts):
        details = format_attempts(attempts, multiline=True)
        if details:
            logger.error(
                'Failed to fetch %s for package "%s" from "%s":\n%s' %
                (filepath, pkg_name, repo_url, details))
        else:
            logger.error(
                'Failed to fetch %s for package "%s" from "%s"' %
                (filepath, pkg_name, repo_url))

    def _has_unified_providers(self):
        return any(provider_for(mp) is not None for mp in (self._manifest_providers or ()))

    def _fetch_legacy_release_cache(self, dist_name, repo, pkg_name, ordered_fps, start_s):
        results = {}
        cache_lock = self._get_cache_lock()
        for filepath in ordered_fps:
            resource_type = 'release:%s' % filepath
            if filepath != 'package.xml':
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'unsupported', 'not_found', start_s,
                    dist_name=dist_name, emit_report=False,
                )
                results[filepath] = None
                continue
            with cache_lock:
                package_xml = self._distribution_cache.release_package_xmls.get(pkg_name, None)
            if package_xml:
                package_xml = self._sanitize_resource(filepath, package_xml)
                with cache_lock:
                    self._distribution_cache.release_package_xmls[pkg_name] = package_xml
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cache', 'ok', start_s, dist_name=dist_name,
                )
                results[filepath] = package_xml
                continue
            if not self._manifest_providers:
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cache_miss', 'not_found', start_s,
                    dist_name=dist_name, emit_report=False,
                )
                results[filepath] = None
                continue
            tag_key = self._get_release_failure_key(repo, pkg_name)
            req_key = (tag_key[0], tag_key[1], filepath)
            with self._lock:
                is_failed = tag_key in self._failed_tags or req_key in self._failed_requests
            if not is_failed:
                is_failed = self._is_cached_release_failure(repo, pkg_name)
            if is_failed:
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cached_failure', 'skipped', start_s,
                    dist_name=dist_name,
                )
                results[filepath] = None
                continue

            outcome = run_provider_chain(
                self._manifest_providers,
                lambda mp: call_release_provider(mp, dist_name, repo, pkg_name, 'package.xml'),
                target=pkg_name,
                dist_name=dist_name,
                accept=lambda raw: REJECT if raw is None else self._sanitize_resource('package.xml', raw),
            )
            if not outcome.succeeded:
                if not self._is_rate_limited_attempts(outcome.attempts, outcome.permanent):
                    with self._lock:
                        self._failed_requests.add(req_key)
                        self._failed_tags.add(tag_key)
                    self._record_cached_release_failure(repo, pkg_name, outcome.attempts, outcome.permanent)
                self._log_release_failure('package.xml', pkg_name, repo.url, outcome.attempts)
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
                )
                results[filepath] = None
                continue
            with cache_lock:
                self._distribution_cache.release_package_xmls[pkg_name] = outcome.result
            self._clear_cached_release_failure(repo, pkg_name)
            self.last_fetch_infos[filepath] = self._record_and_report(
                resource_type, pkg_name, outcome.provider_name, 'ok', start_s,
                provider=outcome.provider_name, dist_name=dist_name,
            )
            results[filepath] = outcome.result
        return results

    def _fetch_pending_single(self, dist_name, repo, pkg_name, filepath, tag_key, start_s):
        resource_type = 'release:%s' % filepath
        req_key = (tag_key[0], tag_key[1], filepath)
        cache_lock = self._get_cache_lock()
        outcome = run_provider_chain(
            self._manifest_providers,
            lambda mp: call_release_provider(mp, dist_name, repo, pkg_name, filepath),
            target=pkg_name,
            dist_name=dist_name,
            accept=lambda raw: self._sanitize_resource_with_metadata(filepath, raw),
        )
        content, trunc_meta = outcome.result if outcome.succeeded else (None, None)
        if not outcome.succeeded or (filepath == 'package.xml' and content is None):
            if not self._is_rate_limited_attempts(outcome.attempts, outcome.permanent):
                with self._lock:
                    self._failed_requests.add(req_key)
                    if outcome.permanent or filepath == 'package.xml':
                        self._failed_tags.add(tag_key)
                if filepath == 'package.xml':
                    self._record_cached_release_failure(
                        repo, pkg_name, outcome.attempts, outcome.permanent
                    )
            self._log_release_failure(filepath, pkg_name, repo.url, outcome.attempts)
            self.last_fetch_infos[filepath] = self._record_and_report(
                resource_type, pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
            )
            return None

        with cache_lock:
            pkg_entry = self._distribution_cache.release_resources.setdefault(pkg_name, {})
            pkg_entry[filepath] = content
            set_truncation_entry(pkg_entry, filepath, trunc_meta)
        if filepath == 'package.xml' and content is not None:
            self._clear_cached_release_failure(repo, pkg_name)
        status = 'ok' if content is not None else 'not_found'
        self.last_fetch_infos[filepath] = self._record_and_report(
            resource_type, pkg_name, outcome.provider_name, status, start_s,
            provider=outcome.provider_name, dist_name=dist_name,
        )
        return content

    def _fetch_pending_batched(self, dist_name, repo, pkg_name, pending, tag_key, start_s):
        ordered = (
            ['package.xml'] + [fp for fp in pending if fp != 'package.xml']
            if 'package.xml' in pending else list(pending)
        )
        attempts_by_fp = {fp: [] for fp in ordered}
        permanent_by_fp = {fp: False for fp in ordered}
        resolved = {}

        for mp in self._manifest_providers:
            remaining = [
                fp for fp in ordered
                if fp not in resolved and not permanent_by_fp[fp]
            ]
            if not remaining:
                break

            provider_name = get_provider_name(mp)
            mp_name = provider_display_name(mp)
            unified = provider_for(mp)

            if unified is not None:
                with trace_span(
                    'provider:%s' % provider_name,
                    kind='provider',
                    fetch_type=provider_name,
                    target=pkg_name,
                    dist_name=dist_name,
                ) as pspan:
                    try:
                        unified.accepts(repo)
                        query = ManifestQuery.for_release(repo, pkg_name, filepaths=tuple(remaining))
                        query_result = execute_query(unified, query)
                    except PermanentManifestError as e:
                        pspan.status = 'failed'
                        logger.debug(
                            'Permanent failure in "%s()": %s; skipping fallback providers' % (mp_name, e)
                        )
                        for fp in remaining:
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, False))
                            permanent_by_fp[fp] = True
                        break
                    except SkipManifestProvider as e:
                        pspan.status = 'skip'
                        logger.debug('Skipped "%s()": %s' % (mp_name, e))
                        for fp in remaining:
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, True))
                        continue
                    except Exception as e:
                        pspan.status = 'failed'
                        logger.debug('Skipped "%s()": %s' % (mp_name, e))
                        for fp in remaining:
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, False))
                        continue

                    pkg_manifest = query_result.packages.get(pkg_name)
                    pkg_files = pkg_manifest.files if pkg_manifest is not None else {}
                    if not query_result.errors and all(pkg_files.get(fp) is None for fp in remaining):
                        pspan.status = 'not_found'

                for fp in remaining:
                    if fp in query_result.errors:
                        err = query_result.errors[fp]
                        if isinstance(err, PermanentManifestError):
                            logger.debug(
                                'Permanent failure in "%s()": %s; skipping fallback providers'
                                % (mp_name, err)
                            )
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, err, False))
                            permanent_by_fp[fp] = True
                        else:
                            logger.debug('Skipped "%s()": %s' % (mp_name, err))
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, err, False))
                        continue
                    raw_content = pkg_files.get(fp)
                    try:
                        sanitized, trunc_meta = self._sanitize_resource_with_metadata(fp, raw_content)
                    except Exception as e:
                        logger.debug('Skipped "%s()": %s' % (mp_name, e))
                        attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, False))
                        if fp == 'package.xml':
                            break
                        continue
                    if fp == 'package.xml' and sanitized is None:
                        attempts_by_fp[fp].append(
                            ProviderAttempt(mp_name, RuntimeError('Missing package.xml'), False)
                        )
                        break
                    resolved[fp] = (sanitized, trunc_meta, provider_name)
            else:
                # Legacy callable: invoke per remaining filepath preserving exact legacy semantics.
                for fp in remaining:
                    with trace_span(
                        'provider:%s' % provider_name,
                        kind='provider',
                        fetch_type=provider_name,
                        target=pkg_name,
                        dist_name=dist_name,
                    ) as pspan:
                        try:
                            raw_content = call_release_provider(mp, dist_name, repo, pkg_name, fp)
                            if raw_content is None:
                                pspan.status = 'not_found'
                        except PermanentManifestError as e:
                            pspan.status = 'failed'
                            logger.debug(
                                'Permanent failure in "%s()": %s; skipping fallback providers'
                                % (mp_name, e)
                            )
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, False))
                            permanent_by_fp[fp] = True
                            if fp == 'package.xml':
                                for other_fp in remaining:
                                    if other_fp != fp and other_fp not in resolved:
                                        attempts_by_fp[other_fp].append(ProviderAttempt(mp_name, e, False))
                                        permanent_by_fp[other_fp] = True
                                break
                            continue
                        except SkipManifestProvider as e:
                            pspan.status = 'skip'
                            logger.debug('Skipped "%s()": %s' % (mp_name, e))
                            for other_fp in remaining:
                                if other_fp not in resolved:
                                    attempts_by_fp[other_fp].append(ProviderAttempt(mp_name, e, True))
                            break
                        except Exception as e:
                            pspan.status = 'failed'
                            logger.debug('Skipped "%s()": %s' % (mp_name, e))
                            attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, False))
                            continue

                    try:
                        sanitized, trunc_meta = self._sanitize_resource_with_metadata(fp, raw_content)
                    except Exception as e:
                        logger.debug('Skipped "%s()": %s' % (mp_name, e))
                        attempts_by_fp[fp].append(ProviderAttempt(mp_name, e, False))
                        continue
                    resolved[fp] = (sanitized, trunc_meta, provider_name)

        results = {}
        cache_lock = self._get_cache_lock()
        pkg_xml_failed = (
            'package.xml' in ordered
            and ('package.xml' not in resolved or resolved['package.xml'][0] is None)
        )
        if pkg_xml_failed:
            pkg_xml_permanent = permanent_by_fp['package.xml']
            if not self._is_rate_limited_attempts(attempts_by_fp['package.xml'], pkg_xml_permanent):
                with self._lock:
                    self._failed_tags.add(tag_key)
                    self._failed_requests.add((tag_key[0], tag_key[1], 'package.xml'))
                self._record_cached_release_failure(
                    repo, pkg_name, attempts_by_fp['package.xml'], pkg_xml_permanent
                )
            self._log_release_failure('package.xml', pkg_name, repo.url, attempts_by_fp['package.xml'])
            self.last_fetch_infos['package.xml'] = self._record_and_report(
                'release:package.xml', pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
            )
            for fp in ordered:
                results[fp] = None
                if fp != 'package.xml':
                    self.last_fetch_infos[fp] = {
                        'fetch_type': 'cached_failure',
                        'status': 'skipped',
                        'provider': None,
                    }
            self.last_fetch_info = self.last_fetch_infos['package.xml']
            return results

        for fp in ordered:
            resource_type = 'release:%s' % fp
            req_key = (tag_key[0], tag_key[1], fp)
            if fp not in resolved:
                if not self._is_rate_limited_attempts(attempts_by_fp[fp], permanent_by_fp[fp]):
                    with self._lock:
                        self._failed_requests.add(req_key)
                        if permanent_by_fp[fp]:
                            self._failed_tags.add(tag_key)
                self._log_release_failure(fp, pkg_name, repo.url, attempts_by_fp[fp])
                self.last_fetch_infos[fp] = self._record_and_report(
                    resource_type, pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
                )
                results[fp] = None
                continue

            content, trunc_meta, fetched_provider = resolved[fp]
            with cache_lock:
                pkg_entry = self._distribution_cache.release_resources.setdefault(pkg_name, {})
                pkg_entry[fp] = content
                set_truncation_entry(pkg_entry, fp, trunc_meta)
            if fp == 'package.xml' and content is not None:
                self._clear_cached_release_failure(repo, pkg_name)
            status = 'ok' if content is not None else 'not_found'
            self.last_fetch_infos[fp] = self._record_and_report(
                resource_type, pkg_name, fetched_provider, status, start_s,
                provider=fetched_provider, dist_name=dist_name,
            )
            results[fp] = content

        return results

    def fetch_many(self, dist_name, repo, pkg_name, filepaths):
        """Fetch multiple release resources for *pkg_name*, using one query per unified provider."""
        assert repo.version
        tag_key = self._get_release_failure_key(repo, pkg_name)
        with self._get_tag_lock(tag_key):
            return self._fetch_many_locked(dist_name, repo, pkg_name, filepaths, tag_key)

    def _fetch_many_locked(self, dist_name, repo, pkg_name, filepaths, tag_key):
        start_s = time.perf_counter()
        self.last_fetch_info = None
        self.last_fetch_infos = {}

        ordered_fps = list(dict.fromkeys(filepaths))
        if not ordered_fps:
            return {}

        if not hasattr(self._distribution_cache, 'release_resources'):
            return self._fetch_legacy_release_cache(dist_name, repo, pkg_name, ordered_fps, start_s)

        results = {}
        pending = []
        cache_lock = self._get_cache_lock()

        for filepath in ordered_fps:
            resource_type = 'release:%s' % filepath
            with cache_lock:
                pkg_resources = self._distribution_cache.release_resources.get(pkg_name, {})
                has_cached = filepath in pkg_resources
                raw_cached = pkg_resources.get(filepath) if has_cached else None
                existing_trunc = get_truncation_entry(pkg_resources, filepath) if has_cached else None
            if has_cached:
                manifest_content, trunc_meta = self._sanitize_resource_with_metadata(
                    filepath, raw_cached, existing_truncation=existing_trunc
                )
                with cache_lock:
                    pkg_entry = self._distribution_cache.release_resources[pkg_name]
                    if manifest_content is not None:
                        pkg_entry[filepath] = manifest_content
                        set_truncation_entry(pkg_entry, filepath, trunc_meta)
                    else:
                        set_truncation_entry(pkg_entry, filepath, None)
                status = 'ok' if manifest_content is not None else 'not_found'
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cache', status, start_s, dist_name=dist_name,
                )
                results[filepath] = manifest_content
                continue
            if not self._manifest_providers:
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cache_miss', 'not_found', start_s,
                    dist_name=dist_name, emit_report=False,
                )
                results[filepath] = None
                continue
            req_key = (tag_key[0], tag_key[1], filepath)
            with self._lock:
                is_failed = tag_key in self._failed_tags or req_key in self._failed_requests
            if not is_failed:
                is_failed = self._is_cached_release_failure(repo, pkg_name)
            if is_failed:
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cached_failure', 'skipped', start_s,
                    dist_name=dist_name,
                )
                results[filepath] = None
                continue
            pending.append(filepath)

        if len(pending) == 1:
            fp = pending[0]
            results[fp] = self._fetch_pending_single(dist_name, repo, pkg_name, fp, tag_key, start_s)
        elif len(pending) > 1:
            results.update(
                self._fetch_pending_batched(dist_name, repo, pkg_name, pending, tag_key, start_s)
            )

        self.last_fetch_info = self.last_fetch_infos.get(ordered_fps[-1])
        return results

    def __call__(self, dist_name, repo, pkg_name, filepath='package.xml'):
        results = self.fetch_many(dist_name, repo, pkg_name, (filepath,))
        self.last_fetch_info = self.last_fetch_infos.get(filepath)
        return results.get(filepath)


class CachedSourceManifestProvider(_CachedProviderBase):

    def __init__(self, distribution_cache, source_manifest_providers=None):
        super(CachedSourceManifestProvider, self).__init__(distribution_cache)
        self._source_manifest_providers = source_manifest_providers
        self._failed_source_keys = set()
        self._lock = threading.RLock()
        self._inflight_locks = {}

    def __getstate__(self):
        state = super(CachedSourceManifestProvider, self).__getstate__()
        state.pop('_lock', None)
        state.pop('_inflight_locks', None)
        return state

    def __setstate__(self, state):
        super(CachedSourceManifestProvider, self).__setstate__(state)
        self._lock = threading.RLock()
        self._inflight_locks = {}

    def _get_cache_lock(self):
        lock = getattr(self._distribution_cache, '_lock', None)
        if lock is not None and hasattr(lock, '__enter__') and hasattr(lock, '__exit__'):
            return lock
        return self._lock

    def _get_source_key_lock(self, source_key):
        with self._lock:
            lock = self._inflight_locks.get(source_key)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[source_key] = lock
            return lock

    def _get_source_query_params(self):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and config.has_any_source_enabled():
            filepaths = [fp for fp in config.enabled_source_resources() if fp != 'package.xml']
            metadata = config.enabled_source_metadata()
            return filepaths, metadata
        return list(DEFAULT_SOURCE_FILEPATHS), None

    def _get_max_lines(self, filepath):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and hasattr(config, 'get_source_resource_max_lines'):
            return config.get_source_resource_max_lines(filepath)
        return 100

    def _get_metadata_max_lines(self, key):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and hasattr(config, 'get_source_metadata_max_lines'):
            return config.get_source_metadata_max_lines(key)
        return 100

    def __call__(self, repo):
        assert repo.url
        with self._get_source_key_lock((repo.url, repo.version)):
            return self._fetch_repo(repo)

    def _fetch_repo(self, repo):
        start_s = time.perf_counter()
        self.last_fetch_info = None
        fetched_provider = 'cache'
        cache_lock = self._get_cache_lock()

        with cache_lock:
            repo_cache = self._distribution_cache.source_repo_resources.get(repo.name, None)
        if repo_cache is None:
            if not self._source_manifest_providers:
                self._record_and_report(
                    'source:repo', repo.name, 'cache_miss', 'not_found', start_s, emit_report=False,
                )
                return None
            source_key = (repo.url, repo.version)
            with self._lock:
                in_failed_keys = source_key in self._failed_source_keys
            is_cached_failure = (
                in_failed_keys or (
                    hasattr(self._distribution_cache, 'is_source_repo_failed') and
                    self._distribution_cache.is_source_repo_failed(repo.name, repo.url, repo.version)
                )
            )
            if is_cached_failure:
                self._record_and_report(
                    'source:repo', repo.name, 'cached_failure', 'skipped', start_s,
                )
                return None

            filepaths, metadata = self._get_source_query_params()
            outcome = run_provider_chain(
                self._source_manifest_providers,
                lambda mp: call_source_provider(mp, repo, filepaths=filepaths, metadata=metadata),
                target=repo.name,
                accept=lambda raw: REJECT if raw is None else raw,
            )
            if outcome.succeeded:
                repo_cache = outcome.result
                fetched_provider = outcome.provider_name
                if hasattr(repo_cache, 'last_update_time') and repo_cache.last_update_time() is None:
                    repo_cache.set_last_update_time(datetime.datetime.now(datetime.timezone.utc))
                with cache_lock:
                    self._distribution_cache.source_repo_resources[repo.name] = repo_cache
                    if hasattr(self._distribution_cache, 'clear_source_repo_failure'):
                        self._distribution_cache.clear_source_repo_failure(
                            repo.name, repo.url, repo.version
                        )
            else:
                details = format_attempts(outcome.attempts, multiline=True)
                if details:
                    logger.error(
                        'Failed to fetch source package.xml files for repo "%s" from "%s":\n%s' %
                        (repo.name, repo.url, details))
                else:
                    logger.error(
                        'Failed to fetch source package.xml files for repo "%s" from "%s"' %
                        (repo.name, repo.url))
                relevant = select_relevant_attempts(outcome.attempts)
                rate_limited = (
                    not outcome.permanent
                    and bool(relevant)
                    and isinstance(relevant[-1][1], HostRateLimitError)
                )
                if not rate_limited:
                    with self._lock:
                        self._failed_source_keys.add(source_key)
                    if hasattr(self._distribution_cache, 'record_source_repo_failure'):
                        summary = format_attempts(outcome.attempts, multiline=False) or None
                        self._distribution_cache.record_source_repo_failure(
                            repo.name,
                            repo.url,
                            repo.version,
                            error=summary,
                            permanent=outcome.permanent,
                        )
                self._record_and_report('source:repo', repo.name, 'failed', 'failed', start_s)
                return None

        # Sanitize/truncate and de-duplicate with the release resources so the YAML writer uses aliases
        if repo_cache is not None:
            with trace_operation('source:sanitize', fetch_type=fetched_provider, target=repo.name):
                for meta_doc in DOC_METADATA_KEYS:
                    meta_key = '_' + meta_doc
                    meta_val = repo_cache.get_metadata(meta_doc)
                    if isinstance(meta_val, str):
                        existing_trunc = get_truncation_entry(repo_cache._data, meta_key)
                        with trace_operation('sanitize:docs', target='metadata:%s' % meta_doc):
                            sanitized_meta, trunc_meta = truncate_doc_with_metadata(
                                meta_val,
                                max_length=self._get_metadata_max_lines(meta_doc),
                                existing_truncation=existing_trunc,
                            )
                        repo_cache.set_metadata(meta_doc, sanitized_meta)
                        set_truncation_entry(repo_cache._data, meta_key, trunc_meta)
                    else:
                        set_truncation_entry(repo_cache._data, meta_key, None)
                        filename_key = DOC_METADATA_FILENAME_MAP.get(meta_doc)
                        if filename_key:
                            repo_cache._data.pop('_' + filename_key, None)
                for package_name, pkg_entries in repo_cache._data.items():
                    if package_name.startswith('_') or not isinstance(pkg_entries, dict):
                        continue
                    for resource_type in list(pkg_entries.keys()):
                        if resource_type in ('package_path', TRUNCATION_KEY):
                            continue
                        if pkg_entries[resource_type] is None:
                            set_truncation_entry(pkg_entries, resource_type, None)
                            continue
                        existing_trunc = get_truncation_entry(pkg_entries, resource_type)
                        content, trunc_meta = self._sanitize_resource_with_metadata(
                            resource_type,
                            pkg_entries[resource_type],
                            existing_truncation=existing_trunc,
                        )
                        if isinstance(content, str):
                            release_content = self._distribution_cache.release_resources.get(
                                package_name, {}
                            ).get(resource_type, None)
                            if content == release_content and release_content is not None:
                                logger.debug(
                                    f'{package_name} Linking {resource_type} of source cache entry for compaction. '
                                    f'Lines saved: {len(content.splitlines())}'
                                )
                                content = release_content
                        repo_cache.add(
                            package_name, pkg_entries['package_path'],
                            content, resource_type, increment_update_time=False
                        )
                        set_truncation_entry(repo_cache._data[package_name], resource_type, trunc_meta)
            self._record_and_report(
                'source:repo',
                repo.name,
                fetched_provider,
                'ok',
                start_s,
                provider=fetched_provider if fetched_provider != 'cache' else None,
                detail='packages=%d' % len(repo_cache),
            )
        return repo_cache
