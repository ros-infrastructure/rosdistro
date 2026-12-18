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
from rosdistro.cache_profiler import trace_operation
from rosdistro.common import format_utc_timestamp
from rosdistro.fetch_reporter import get_active_reporter, report_fetch
from rosdistro.manifest_provider import PermanentManifestError
from rosdistro.manifest_provider.chain import (
    REJECT,
    call_release_provider,
    call_source_provider,
    format_attempts,
    run_batched_release_chain,
    run_provider_chain,
    select_relevant_attempts,
)
from rosdistro.manifest_provider.engine import provider_for
from rosdistro.manifest_provider.sanitize import (
    TRUNCATION_KEY,
    get_truncation_entry,
    sanitize_xml,
    set_truncation_entry,
)
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.resource_scanners import FALLBACK_PACKAGE_FILE_SCANNER, get_resource_registry


class RunFailureRegistry(object):
    """Thread-safe within-run failure cache shared across distros in a single cache build.

    - ``_source_ref_failures`` deduplicates identical ``(url, version)`` source failures
      (both permanent and transient, excluding rate limits) across distros in the same run.
    - ``_source_repo_failures`` deduplicates repo-level permanent source failures by ``url``.
    - ``_release_repo_failures`` deduplicates repo-level permanent release failures by ``url``.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._source_ref_failures = {}
        self._source_repo_failures = {}
        self._release_repo_failures = {}

    def record_source_failure(
        self, url, version, error=None, permanent=False, repo_level=False, failed_at=None
    ):
        if not url:
            return
        ts = format_utc_timestamp(failed_at)
        entry = {
            'error': error,
            'permanent': bool(permanent),
            'failed_at': ts,
        }
        with self._lock:
            self._source_ref_failures[(url, version)] = entry
            if permanent and repo_level:
                self._source_repo_failures[url] = {
                    'error': error,
                    'permanent': True,
                    'failed_at': ts,
                }

    def get_source_failure(self, url, version):
        if not url:
            return None
        with self._lock:
            entry = self._source_ref_failures.get((url, version))
            if entry is not None:
                return dict(entry)
            entry = self._source_repo_failures.get(url)
            if entry is not None:
                return dict(entry)
        return None

    def record_release_repo_failure(self, url, error=None, failed_at=None):
        if not url:
            return
        ts = format_utc_timestamp(failed_at)
        entry = {
            'error': error,
            'permanent': True,
            'failed_at': ts,
        }
        with self._lock:
            self._release_repo_failures[url] = entry

    def get_release_repo_failure(self, url):
        if not url:
            return None
        with self._lock:
            entry = self._release_repo_failures.get(url)
            if entry is not None:
                return dict(entry)
        return None


def _is_repo_level_attempts(attempts):
    return any(
        not a.skipped
        and isinstance(a.error, PermanentManifestError)
        and getattr(a.error, 'repo_level', False)
        for a in attempts
    )


def _is_release_entry_complete(rel_entry, config):
    if not isinstance(rel_entry, dict):
        return False
    if config is None or not hasattr(config, 'enabled_release_resources'):
        return bool(rel_entry.get('package.xml'))
    for res_key in config.enabled_release_resources():
        if res_key == 'package.xml':
            if not (isinstance(rel_entry.get('package.xml'), str) and rel_entry['package.xml']):
                return False
        elif res_key not in rel_entry:
            return False
    return True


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
        if filepath == 'package.xml':
            with trace_operation('sanitize:xml', target=filepath):
                return sanitize_xml(content), None
        registry = get_resource_registry()
        handler = registry.get_package_resource(filepath)
        scanner = handler[0] if handler is not None else FALLBACK_PACKAGE_FILE_SCANNER
        return scanner.sanitize(
            filepath,
            content,
            max_lines=self._get_max_lines(filepath),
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

    def __init__(self, distribution_cache, manifest_providers=None, run_failures=None):
        super(CachedManifestProvider, self).__init__(distribution_cache)
        self._manifest_providers = manifest_providers
        self._failed_requests = set()
        self._failed_tags = set()
        self._failed_repos = {}
        self._run_failures = run_failures
        self._lock = threading.RLock()
        self._inflight_locks = {}
        self.last_fetch_infos = {}

    def __getstate__(self):
        state = super(CachedManifestProvider, self).__getstate__()
        state.pop('_lock', None)
        state.pop('_inflight_locks', None)
        state.pop('_run_failures', None)
        return state

    def __setstate__(self, state):
        super(CachedManifestProvider, self).__setstate__(state)
        self.__dict__.setdefault('_failed_repos', {})
        self._run_failures = None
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

    def _maybe_clear_cached_release_failure(self, repo, pkg_name, fetched_package_xml=False):
        if fetched_package_xml:
            self._clear_cached_release_failure(repo, pkg_name)
            return
        if not hasattr(self._distribution_cache, 'release_resources'):
            return
        with self._get_cache_lock():
            pkg_entry = self._distribution_cache.release_resources.get(pkg_name)
        config = getattr(self._distribution_cache, 'config', None)
        if _is_release_entry_complete(pkg_entry, config):
            self._clear_cached_release_failure(repo, pkg_name)

    def _get_failed_repo_info(self, url):
        if not url:
            return None
        with self._lock:
            info = self._failed_repos.get(url)
        if info is not None:
            return dict(info)
        if self._run_failures is not None:
            return self._run_failures.get_release_repo_failure(url)
        return None

    def _record_failed_repo(self, url, attempts):
        if not url:
            return
        summary = format_attempts(attempts, multiline=False) or None
        ts = format_utc_timestamp()
        entry = {'error': summary, 'failed_at': ts}
        with self._lock:
            self._failed_repos[url] = entry
        if self._run_failures is not None:
            self._run_failures.record_release_repo_failure(url, error=summary, failed_at=ts)

    def _record_inherited_repo_failure(self, repo, pkg_name, repo_failure):
        if hasattr(self._distribution_cache, 'record_release_package_failure'):
            tag = self._get_release_tag_safe(repo, pkg_name)
            self._distribution_cache.record_release_package_failure(
                pkg_name,
                repo.url,
                repo.version,
                tag=tag,
                error=repo_failure.get('error'),
                permanent=True,
                failed_at=repo_failure.get('failed_at'),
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
            if not is_failed:
                repo_failure = self._get_failed_repo_info(repo.url)
                if repo_failure is not None:
                    with self._lock:
                        self._failed_tags.add(tag_key)
                    self._record_inherited_repo_failure(repo, pkg_name, repo_failure)
                    is_failed = True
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
                    if _is_repo_level_attempts(outcome.attempts):
                        self._record_failed_repo(repo.url, outcome.attempts)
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

    def _fetch_pending(self, dist_name, repo, pkg_name, pending, tag_key, start_s):
        ordered = (
            ['package.xml'] + [fp for fp in pending if fp != 'package.xml']
            if 'package.xml' in pending else list(pending)
        )

        def _accept_file(fp, raw_content):
            sanitized, trunc_meta = self._sanitize_resource_with_metadata(fp, raw_content)
            if fp == 'package.xml' and sanitized is None and len(ordered) > 1:
                return REJECT
            return sanitized, trunc_meta

        resolved, attempts_by_fp, permanent_by_fp = run_batched_release_chain(
            self._manifest_providers, dist_name, repo, pkg_name, ordered, accept_file=_accept_file
        )

        results = {}
        cache_lock = self._get_cache_lock()
        pkg_xml_failed = (
            'package.xml' in ordered
            and ('package.xml' not in resolved or resolved['package.xml'][0][0] is None)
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
                if _is_repo_level_attempts(attempts_by_fp['package.xml']):
                    self._record_failed_repo(repo.url, attempts_by_fp['package.xml'])
            self._log_release_failure('package.xml', pkg_name, repo.url, attempts_by_fp['package.xml'])
            self.last_fetch_infos['package.xml'] = self._record_and_report(
                'release:package.xml', pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
            )
            for fp in ordered:
                results[fp] = None
                if fp != 'package.xml':
                    self.last_fetch_infos[fp] = {
                        'fetch_type': 'cached_failure', 'status': 'skipped', 'provider': None,
                    }
            self.last_fetch_info = self.last_fetch_infos['package.xml']
            return results

        failed_fps = []
        any_failed = False
        for fp in ordered:
            resource_type = 'release:%s' % fp
            req_key = (tag_key[0], tag_key[1], fp)
            if fp not in resolved:
                any_failed = True
                if not self._is_rate_limited_attempts(attempts_by_fp[fp], permanent_by_fp[fp]):
                    with self._lock:
                        self._failed_requests.add(req_key)
                        if permanent_by_fp[fp]:
                            self._failed_tags.add(tag_key)
                    failed_fps.append(fp)
                self._log_release_failure(fp, pkg_name, repo.url, attempts_by_fp[fp])
                self.last_fetch_infos[fp] = self._record_and_report(
                    resource_type, pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
                )
                results[fp] = None
                continue

            (content, trunc_meta), fetched_provider = resolved[fp]
            with cache_lock:
                pkg_entry = self._distribution_cache.release_resources.setdefault(pkg_name, {})
                pkg_entry[fp] = content
                set_truncation_entry(pkg_entry, fp, trunc_meta)
            status = 'ok' if content is not None else 'not_found'
            self.last_fetch_infos[fp] = self._record_and_report(
                resource_type, pkg_name, fetched_provider, status, start_s,
                provider=fetched_provider, dist_name=dist_name,
            )
            results[fp] = content

        if failed_fps:
            all_permanent = all(permanent_by_fp[fp] for fp in failed_fps)
            rep_fp = next((fp for fp in failed_fps if permanent_by_fp[fp]), failed_fps[0])
            self._record_cached_release_failure(
                repo, pkg_name, attempts_by_fp[rep_fp], all_permanent
            )
            repo_level_fp = next(
                (fp for fp in failed_fps if _is_repo_level_attempts(attempts_by_fp[fp])),
                None,
            )
            if repo_level_fp is not None:
                self._record_failed_repo(repo.url, attempts_by_fp[repo_level_fp])
        elif not any_failed:
            self._maybe_clear_cached_release_failure(
                repo,
                pkg_name,
                fetched_package_xml=(
                    'package.xml' in resolved and resolved['package.xml'][0][0] is not None
                ),
            )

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
            if not is_failed:
                repo_failure = self._get_failed_repo_info(repo.url)
                if repo_failure is not None:
                    with self._lock:
                        self._failed_tags.add(tag_key)
                    self._record_inherited_repo_failure(repo, pkg_name, repo_failure)
                    is_failed = True
            if is_failed:
                self.last_fetch_infos[filepath] = self._record_and_report(
                    resource_type, pkg_name, 'cached_failure', 'skipped', start_s,
                    dist_name=dist_name,
                )
                results[filepath] = None
                continue
            pending.append(filepath)

        if pending:
            results.update(
                self._fetch_pending(dist_name, repo, pkg_name, pending, tag_key, start_s)
            )

        self.last_fetch_info = self.last_fetch_infos.get(ordered_fps[-1])
        return results

    def __call__(self, dist_name, repo, pkg_name, filepath='package.xml'):
        results = self.fetch_many(dist_name, repo, pkg_name, (filepath,))
        self.last_fetch_info = self.last_fetch_infos.get(filepath)
        return results.get(filepath)


class CachedSourceManifestProvider(object):

    def __init__(self, distribution_cache, source_manifest_providers=None):
        self._distribution_cache = distribution_cache
        self._source_manifest_providers = source_manifest_providers

    def __call__(self, repo):
        assert repo.url
        repo_cache = self._distribution_cache.source_repo_package_xmls.get(repo.name, None)
        if not repo_cache:
            # Use manifest providers to lazy load
            for mp in self._source_manifest_providers or []:
                try:
                    repo_cache = mp(repo)
                except Exception as e:
                    # pass and try next manifest provider
                    logger.debug('Skipped "%s()": %s' % (mp.__name__, e))
                    continue

                self._distribution_cache.source_repo_package_xmls[repo.name] = repo_cache
                break
        else:
            logger.debug('Load package XMLs for repo "%s" from cache' % repo.name)

        # De-duplicate with the release package XMLs. This will cause the YAML writer
        # to use references for the common strings, saving a lot of space in the cache file.
        if repo_cache:
            for package_name, package_path, package_xml in repo_cache.items():
                package_xml = sanitize_xml(package_xml)
                release_package_xml = self._distribution_cache.release_package_xmls.get(package_name, None)
                if package_xml == release_package_xml:
                    package_xml = release_package_xml
                repo_cache.add(package_name, package_path, package_xml)

        return repo_cache
