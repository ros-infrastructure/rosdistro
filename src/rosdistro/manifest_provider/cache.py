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
import threading
import time
from urllib.error import HTTPError
from xml.parsers import expat

from rosdistro import logger
from rosdistro.cache_profiler import trace_operation
from rosdistro.common import format_utc_timestamp
from rosdistro.distribution_cache import _is_release_entry_complete
from rosdistro.fetch_reporter import get_active_reporter, report_fetch
from rosdistro.manifest_provider import (
    PermanentManifestError,
    get_http_header,
    is_permanent_network_error,
    read_http_error_body,
)
from rosdistro.manifest_provider.chain import (
    REJECT,
    _UnsupportedFilepath,
    call_release_provider,
    call_source_provider,
    format_attempts,
    run_batched_release_chain,
    run_provider_chain,
)
from rosdistro.manifest_provider.engine import provider_for
from rosdistro.manifest_provider.git import has_host_api_credentials
from rosdistro.manifest_provider.github import _RATE_LIMIT_BODY_TOKENS, _is_http_retryable
from rosdistro.manifest_provider.sanitize import (
    TRUNCATION_KEY,
    get_truncation_entry,
    sanitize_xml,
    set_truncation_entry,
)
from rosdistro.rate_limiter import HostRateLimitError, is_git_rate_limit_error
from rosdistro.resource_scanners import FALLBACK_PACKAGE_FILE_SCANNER, get_resource_registry

_MISSING = object()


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


def _is_rate_limit_error(err):
    visited, stack = set(), [err]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in visited:
            continue
        visited.add(id(cur))
        if isinstance(cur, HostRateLimitError):
            return True
        if isinstance(cur, HTTPError):
            retry_after = get_http_header(getattr(cur, 'headers', None), 'Retry-After')
            if (
                _is_http_retryable(cur, retry_after, 'X-RateLimit-Remaining')
                or _is_http_retryable(cur, retry_after, 'RateLimit-Remaining')
                or (
                    cur.code in (403, 503)
                    and any(t in (str(cur) + ' ' + read_http_error_body(cur)).lower() for t in _RATE_LIMIT_BODY_TOKENS)
                )
            ):
                return True
        elif is_git_rate_limit_error(str(cur)):
            return True
        for attr in ('reason', '__cause__', '__context__'):
            nxt = getattr(cur, attr, None)
            if nxt is not None:
                stack.append(nxt)
    return False


def _classify_failure_attempts(attempts, permanent, repo_url=None):
    non_skipped = [a for a in attempts if not a.skipped]
    has_api_creds = bool(repo_url and has_host_api_credentials(repo_url))
    saw_api_transient = False
    effective_permanent = bool(permanent and not non_skipped and attempts)
    repo_level = False
    for a in non_skipped:
        name = (a.mp_name or '').lower()
        is_api = name.startswith(('github', 'gitlab'))
        is_git = name == 'git' or name.startswith('git_')
        if isinstance(a.error, PermanentManifestError):
            if is_git and has_api_creds and saw_api_transient and not is_permanent_network_error(a.error):
                continue
            effective_permanent = True
            if getattr(a.error, 'repo_level', False):
                repo_level = True
        elif is_api:
            saw_api_transient = True
    rate_limited = not effective_permanent and any(_is_rate_limit_error(a.error) for a in non_skipped)
    return rate_limited, effective_permanent, repo_level


class _CachedProviderBase(object):

    def __init__(self, distribution_cache, run_failures=None):
        self._distribution_cache = distribution_cache
        self._run_failures = run_failures
        self._lock = threading.RLock()
        self._inflight_locks = {}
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
        for attr in ('_local', '_lock', '_inflight_locks', '_run_failures'):
            state.pop(attr, None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._run_failures = None
        self._lock = threading.RLock()
        self._inflight_locks = {}
        self._local = threading.local()

    def _get_cache_lock(self):
        lock = getattr(self._distribution_cache, '_lock', None)
        return lock if lock is not None and hasattr(lock, '__enter__') and hasattr(lock, '__exit__') else self._lock

    def _get_key_lock(self, key):
        with self._lock:
            lock = self._inflight_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[key] = lock
            return lock

    def _get_max_lines(self, filepath):
        return 100

    def _sanitize_resource_with_metadata(self, filepath, content, existing_truncation=None, max_lines=_MISSING, read_only_hit=False):
        if content is None:
            return None, None
        if filepath == 'package.xml':
            with trace_operation('sanitize:xml', target=filepath):
                return sanitize_xml(content), None
        registry = get_resource_registry()
        eff_max = self._get_max_lines(filepath) if max_lines is _MISSING else max_lines
        if read_only_hit and eff_max is None and not registry.is_package_resource_registered(filepath):
            return content, existing_truncation
        handler = registry.get_package_resource(filepath)
        scanner = handler[0] if handler is not None else FALLBACK_PACKAGE_FILE_SCANNER
        return scanner.sanitize(filepath, content, max_lines=eff_max, existing_truncation=existing_truncation)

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
        super(CachedManifestProvider, self).__init__(distribution_cache, run_failures=run_failures)
        self._manifest_providers = manifest_providers
        self._failed_requests = set()
        self._failed_tags = set()
        self._failed_repos = {}
        self.last_fetch_infos = {}

    def __setstate__(self, state):
        super(CachedManifestProvider, self).__setstate__(state)
        self.__dict__.setdefault('_failed_repos', {})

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
        msg = 'Failed to fetch %s for package "%s" from "%s"' % (filepath, pkg_name, repo_url)
        logger.error('%s:\n%s' % (msg, details) if details else msg)

    def _has_unified_providers(self):
        return any(provider_for(mp) is not None for mp in (self._manifest_providers or ()))

    def _record_pkg_xml_failure(self, dist_name, repo, pkg_name, tag_key, attempts, permanent, start_s):
        repo_url = getattr(repo, 'url', None)
        rate_limited, eff_perm, repo_level = _classify_failure_attempts(attempts, permanent, repo_url)
        if not rate_limited:
            with self._lock:
                self._failed_tags.add(tag_key)
                self._failed_requests.add((tag_key[0], tag_key[1], 'package.xml'))
            self._record_cached_release_failure(repo, pkg_name, attempts, eff_perm)
            if repo_level:
                self._record_failed_repo(repo.url, attempts)
        self._log_release_failure('package.xml', pkg_name, repo.url, attempts)
        self.last_fetch_infos['package.xml'] = self._record_and_report(
            'release:package.xml', pkg_name, 'failed', 'failed', start_s, dist_name=dist_name,
        )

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
                try:
                    package_xml = self._sanitize_resource(filepath, package_xml)
                except (ValueError, expat.ExpatError) as e:
                    logger.warning('Invalid cached %s for package "%s": %s' % (filepath, pkg_name, e))
                    with cache_lock:
                        self._distribution_cache.release_package_xmls.pop(pkg_name, None)
                    package_xml = None
            if package_xml:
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
                self._record_pkg_xml_failure(dist_name, repo, pkg_name, tag_key, outcome.attempts, outcome.permanent, start_s)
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
            if fp == 'package.xml' and sanitized is None:
                return REJECT
            return sanitized, trunc_meta

        resolved, attempts_by_fp, permanent_by_fp = run_batched_release_chain(
            self._manifest_providers, dist_name, repo, pkg_name, ordered, accept_file=_accept_file
        )

        results = {}
        cache_lock = self._get_cache_lock()
        repo_url = getattr(repo, 'url', None)
        pkg_xml_failed = (
            'package.xml' in ordered
            and ('package.xml' not in resolved or resolved['package.xml'][0][0] is None)
        )
        if pkg_xml_failed:
            self._record_pkg_xml_failure(
                dist_name, repo, pkg_name, tag_key, attempts_by_fp['package.xml'], permanent_by_fp['package.xml'], start_s,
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
                fp_attempts = attempts_by_fp[fp]
                if fp != 'package.xml' and fp_attempts and all(a.skipped for a in fp_attempts) and any(isinstance(a.error, _UnsupportedFilepath) for a in fp_attempts):
                    self.last_fetch_infos[fp] = self._record_and_report(
                        resource_type, pkg_name, 'unsupported', 'not_found', start_s,
                        dist_name=dist_name, emit_report=False,
                    )
                    results[fp] = None
                    continue
                any_failed = True
                rate_limited, eff_perm, repo_level = _classify_failure_attempts(
                    fp_attempts, permanent_by_fp[fp], repo_url
                )
                if not rate_limited:
                    with self._lock:
                        self._failed_requests.add(req_key)
                        if eff_perm:
                            self._failed_tags.add(tag_key)
                    failed_fps.append((fp, eff_perm, repo_level))
                self._log_release_failure(fp, pkg_name, repo.url, fp_attempts)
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
            all_permanent = all(eff_perm for _, eff_perm, _ in failed_fps)
            rep_fp = next((fp for fp, eff_perm, _ in failed_fps if eff_perm), failed_fps[0][0])
            self._record_cached_release_failure(repo, pkg_name, attempts_by_fp[rep_fp], all_permanent)
            repo_level_fp = next((fp for fp, _, rl in failed_fps if rl), None)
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
        with self._get_key_lock(tag_key):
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
                try:
                    manifest_content, trunc_meta = self._sanitize_resource_with_metadata(
                        filepath, raw_cached, existing_truncation=existing_trunc
                    )
                except (ValueError, expat.ExpatError) as e:
                    logger.warning('Invalid cached %s for package "%s": %s' % (filepath, pkg_name, e))
                    with cache_lock:
                        pkg_entry = self._distribution_cache.release_resources.get(pkg_name)
                        if isinstance(pkg_entry, dict):
                            pkg_entry.pop(filepath, None)
                            set_truncation_entry(pkg_entry, filepath, None)
                            if not pkg_entry:
                                self._distribution_cache.release_resources.pop(pkg_name, None)
                    has_cached = False
            if has_cached:
                with cache_lock:
                    pkg_entry = self._distribution_cache.release_resources.setdefault(pkg_name, {})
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


class CachedSourceManifestProvider(_CachedProviderBase):

    def __init__(self, distribution_cache, source_manifest_providers=None, run_failures=None):
        super(CachedSourceManifestProvider, self).__init__(distribution_cache, run_failures=run_failures)
        self._source_manifest_providers = source_manifest_providers
        self._failed_source_keys = set()
        self._failed_source_repos = {}

    def __setstate__(self, state):
        super(CachedSourceManifestProvider, self).__setstate__(state)
        self.__dict__.setdefault('_failed_source_repos', {})

    def _get_shared_source_failure(self, url, version):
        if not url:
            return None
        with self._lock:
            entry = self._failed_source_repos.get(url)
        if entry is not None:
            return dict(entry)
        return self._run_failures.get_source_failure(url, version) if self._run_failures is not None else None

    def _get_source_query_params(self):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and config.has_any_source_enabled():
            filepaths = [fp for fp in config.enabled_source_resources() if fp != 'package.xml']
            return filepaths, config.enabled_source_metadata()
        return list(get_resource_registry().default_source_filepaths()), None

    def _get_max_lines(self, filepath, default=100):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and hasattr(config, 'get_source_resource_max_lines'):
            return config.get_source_resource_max_lines(filepath, default=default)
        return default

    def _get_metadata_max_lines(self, key, default=100):
        config = getattr(self._distribution_cache, 'config', None)
        if config is not None and hasattr(config, 'get_source_metadata_max_lines'):
            return config.get_source_metadata_max_lines(key, default=default)
        return default

    def _sanitize_repo_cache(self, repo_name, repo_cache, cache_lock, in_place):
        read_only_hit = (not in_place) and (not self._source_manifest_providers)
        default_max = None if read_only_hit else 100
        release_resources = getattr(self._distribution_cache, 'release_resources', None)
        edits = []
        with trace_operation('source:sanitize', target=repo_name):
            registry = get_resource_registry()
            for spec in registry.repository_specs():
                handler = registry.get_repository_resource(spec.name)
                if handler is None:
                    continue
                scanner, _ = handler
                meta_val = repo_cache.get_metadata(spec.name, _MISSING)
                existing_trunc = repo_cache.get_metadata_truncation(spec.name)
                if meta_val is not _MISSING and meta_val is not None:
                    max_lines = self._get_metadata_max_lines(spec.name, default=default_max) if spec.supports_max_lines else None
                    sanitized_meta, trunc_meta = scanner.sanitize(spec.name, meta_val, max_lines=max_lines, existing_truncation=existing_trunc)
                    if sanitized_meta != meta_val:
                        edits.append(('set_metadata', spec.name, sanitized_meta))
                    if trunc_meta != existing_trunc:
                        edits.append(('set_metadata_truncation', spec.name, trunc_meta))
                    clear_companions = sanitized_meta is None
                else:
                    if existing_trunc is not None:
                        edits.append(('set_metadata_truncation', spec.name, None))
                    clear_companions = True
                if clear_companions:
                    for comp_key in spec.companion_keys:
                        if repo_cache.get_metadata(comp_key, _MISSING) is not _MISSING:
                            edits.append(('pop_metadata', comp_key, None))
            for package_name, pkg_entries in list(repo_cache.resource_items()):
                if not isinstance(pkg_entries, dict):
                    continue
                pkg_path = pkg_entries.get('package_path', '')
                for resource_type, raw_val in list(pkg_entries.items()):
                    if resource_type in ('package_path', TRUNCATION_KEY):
                        continue
                    existing_trunc = repo_cache.get_resource_truncation(package_name, resource_type)
                    if raw_val is None:
                        if existing_trunc is not None:
                            edits.append(('set_resource_truncation', package_name, resource_type, None))
                        continue
                    content, trunc_meta = self._sanitize_resource_with_metadata(
                        resource_type, raw_val, existing_truncation=existing_trunc,
                        max_lines=self._get_max_lines(resource_type, default=default_max),
                        read_only_hit=read_only_hit,
                    )
                    if isinstance(content, str) and isinstance(release_resources, dict):
                        with cache_lock:
                            release_content = release_resources.get(package_name, {}).get(resource_type)
                        if release_content is not None and content == release_content:
                            content = release_content
                    if content != raw_val or (in_place and content is not raw_val):
                        edits.append(('add', package_name, pkg_path, content, resource_type, False))
                    if trunc_meta != existing_trunc:
                        edits.append(('set_resource_truncation', package_name, resource_type, trunc_meta))
        if not edits:
            return repo_cache
        target = repo_cache if in_place else copy.deepcopy(repo_cache)
        for op, *args in edits:
            getattr(target, op)(*args)
        return target

    def __call__(self, repo):
        assert repo.url
        with self._get_key_lock((repo.url, repo.version)):
            return self._fetch_repo(repo)

    def _fetch_repo(self, repo):
        start_s = time.perf_counter()
        self.last_fetch_info = None
        fetched_provider = 'cache'
        cache_lock = self._get_cache_lock()

        with cache_lock:
            repo_cache = self._distribution_cache.source_repo_resources.get(repo.name, None)
        if repo_cache is not None:
            try:
                sanitized = self._sanitize_repo_cache(repo.name, repo_cache, cache_lock, in_place=False)
            except (ValueError, expat.ExpatError) as e:
                logger.warning('Invalid cached source package.xml for repo "%s": %s' % (repo.name, e))
                with cache_lock:
                    if self._distribution_cache.source_repo_resources.get(repo.name) is repo_cache:
                        self._distribution_cache.source_repo_resources.pop(repo.name, None)
                repo_cache = None
            else:
                if sanitized is not repo_cache:
                    with cache_lock:
                        self._distribution_cache.source_repo_resources[repo.name] = sanitized
                    repo_cache = sanitized

        if repo_cache is None:
            if not self._source_manifest_providers:
                self._record_and_report(
                    'source:repo', repo.name, 'cache_miss', 'not_found', start_s, emit_report=False,
                )
                return None
            source_key = (repo.url, repo.version)
            with self._lock:
                in_failed_keys = source_key in self._failed_source_keys
            is_cached_failure = in_failed_keys or (
                hasattr(self._distribution_cache, 'is_source_repo_failed')
                and self._distribution_cache.is_source_repo_failed(repo.name, repo.url, repo.version)
            )
            if not is_cached_failure:
                shared_failure = self._get_shared_source_failure(repo.url, repo.version)
                if shared_failure is not None:
                    with self._lock:
                        self._failed_source_keys.add(source_key)
                    if hasattr(self._distribution_cache, 'record_source_repo_failure'):
                        self._distribution_cache.record_source_repo_failure(
                            repo.name, repo.url, repo.version,
                            error=shared_failure.get('error'),
                            permanent=shared_failure.get('permanent', False),
                            failed_at=shared_failure.get('failed_at'),
                        )
                    is_cached_failure = True
            if is_cached_failure:
                self._record_and_report('source:repo', repo.name, 'cached_failure', 'skipped', start_s)
                return None

            filepaths, metadata = self._get_source_query_params()
            outcome = run_provider_chain(
                self._source_manifest_providers,
                lambda mp: call_source_provider(mp, repo, filepaths=filepaths, metadata=metadata),
                target=repo.name,
                accept=lambda raw: REJECT if raw is None else self._sanitize_repo_cache(repo.name, raw, cache_lock, in_place=True),
            )
            if not outcome.succeeded:
                details = format_attempts(outcome.attempts, multiline=True)
                msg = 'Failed to fetch source package.xml files for repo "%s" from "%s"' % (repo.name, repo.url)
                logger.error('%s:\n%s' % (msg, details) if details else msg)
                rate_limited, eff_perm, repo_level = _classify_failure_attempts(
                    outcome.attempts, outcome.permanent, repo.url
                )
                if not rate_limited:
                    summary = format_attempts(outcome.attempts, multiline=False) or None
                    ts = format_utc_timestamp()
                    with self._lock:
                        self._failed_source_keys.add(source_key)
                        if eff_perm and repo_level:
                            self._failed_source_repos[repo.url] = {'error': summary, 'permanent': True, 'failed_at': ts}
                    if hasattr(self._distribution_cache, 'record_source_repo_failure'):
                        self._distribution_cache.record_source_repo_failure(
                            repo.name, repo.url, repo.version, error=summary, permanent=eff_perm, failed_at=ts,
                        )
                    if self._run_failures is not None:
                        self._run_failures.record_source_failure(
                            repo.url, repo.version, error=summary, permanent=eff_perm,
                            repo_level=eff_perm and repo_level, failed_at=ts,
                        )
                self._record_and_report('source:repo', repo.name, 'failed', 'failed', start_s)
                return None

            repo_cache = outcome.result
            fetched_provider = outcome.provider_name
            if hasattr(repo_cache, 'last_update_time') and repo_cache.last_update_time() is None:
                repo_cache.set_last_update_time(datetime.datetime.now(datetime.timezone.utc))
            with cache_lock:
                self._distribution_cache.source_repo_resources[repo.name] = repo_cache
                if hasattr(self._distribution_cache, 'clear_source_repo_failure'):
                    self._distribution_cache.clear_source_repo_failure(repo.name, repo.url, repo.version)

        self._record_and_report(
            'source:repo', repo.name, fetched_provider, 'ok', start_s,
            provider=fetched_provider if fetched_provider != 'cache' else None,
            detail='packages=%d' % len(repo_cache),
        )
        return repo_cache
