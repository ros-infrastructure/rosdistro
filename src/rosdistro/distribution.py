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

from contextlib import nullcontext
import threading
from .distribution_cache import ResourceNotCrawledError, _build_package_condition_context
from .manifest_provider import SkipManifestProvider
from .manifest_provider.bitbucket import BITBUCKET, bitbucket_manifest_provider
from .manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider
from .manifest_provider.chain import (
    REJECT,
    call_source_provider,
    run_batched_release_chain,
    run_provider_chain,
)
from .manifest_provider.engine import provider_for
from .manifest_provider.git import GIT, git_manifest_provider, git_source_manifest_provider
from .manifest_provider.github import GITHUB, github_manifest_provider, github_source_manifest_provider
from .manifest_provider.gitlab import GITLAB, gitlab_manifest_provider, gitlab_source_manifest_provider
from .manifest_provider.sanitize import get_truncation_entry
from .manifest_provider.tar import TAR, tar_manifest_provider, tar_source_manifest_provider
from .package import Package
from . import logger

_UNRESOLVED_FETCH_TYPES = frozenset(('cache_miss', 'cached_failure', 'failed', 'unsupported', None))


def _last_non_skipped_error(attempts):
    return next((a.error for a in reversed(attempts) if not a.skipped), None)


def _has_lazy_providers(providers, attr):
    return any((bool(getattr(mp, attr)) if hasattr(mp, attr) else True) for mp in (providers or ()))


class Distribution(object):

    default_providers = [GITHUB, GITLAB, BITBUCKET, GIT, TAR]
    default_manifest_providers = [github_manifest_provider, gitlab_manifest_provider, bitbucket_manifest_provider, git_manifest_provider, tar_manifest_provider]
    default_source_manifest_providers = [github_source_manifest_provider, gitlab_source_manifest_provider, git_source_manifest_provider, tar_source_manifest_provider]

    def __init__(self, distribution_file, manifest_providers=None, source_manifest_providers=None, providers=None):
        self._distribution_file = distribution_file

        # Use default
        self._manifest_providers = Distribution.default_manifest_providers
        self._source_manifest_providers = Distribution.default_source_manifest_providers

        # Override default if given
        if providers is not None:
            self._manifest_providers = providers
            self._source_manifest_providers = providers
        if manifest_providers is not None:
            self._manifest_providers = manifest_providers
        if source_manifest_providers is not None:
            self._source_manifest_providers = source_manifest_providers

        self._release_resources = {}
        self._source_repo_resources = {}
        self._lock = threading.RLock()

        self._cache = None
        for mp in (self._manifest_providers or []) + (self._source_manifest_providers or []):
            if hasattr(mp, '_distribution_cache'):
                self._cache = mp._distribution_cache
                break

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop('_lock', None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._lock = threading.RLock()

    def __getattr__(self, name):
        return getattr(self._distribution_file, name)

    @property
    def cache(self):
        return self._cache

    @property
    def cache_config(self):
        return getattr(self._cache, 'config', None)

    @property
    def distribution_type(self):
        return getattr(self._cache, 'distribution_type', None)

    @property
    def distribution_status(self):
        return getattr(self._cache, 'distribution_status', None)

    @property
    def python_version(self):
        return getattr(self._cache, 'python_version', None)

    def get_package_condition_context(self):
        """Return REP-149 ``package.xml`` condition context derived from the attached cache metadata."""
        if self._cache is not None and hasattr(self._cache, 'get_package_condition_context'):
            return self._cache.get_package_condition_context()
        return _build_package_condition_context(self._distribution_file.name)

    def _has_lazy_release_providers(self):
        return _has_lazy_providers(self._manifest_providers, '_manifest_providers')

    def _has_lazy_source_providers(self):
        return _has_lazy_providers(self._source_manifest_providers, '_source_manifest_providers')

    def is_release_resource_crawled(self, filepath, pkg_name=None):
        if self._cache is not None and hasattr(self._cache, 'is_release_resource_crawled'):
            if self._cache.is_release_resource_crawled(filepath, pkg_name=pkg_name):
                return True
            if not self._has_lazy_release_providers():
                return False
        if pkg_name is not None:
            return filepath in self._release_resources.get(pkg_name, {})
        return any(filepath in pkg_data for pkg_data in self._release_resources.values())

    def is_source_resource_crawled(self, filepath, pkg_name=None):
        if self._cache is not None and hasattr(self._cache, 'is_source_resource_crawled'):
            if self._cache.is_source_resource_crawled(filepath, pkg_name=pkg_name):
                return True
            if not self._has_lazy_source_providers():
                return False
        if pkg_name is not None:
            for repo_cache in self._source_repo_resources.values():
                if repo_cache is not None and pkg_name in repo_cache and filepath in repo_cache.get_package_resources(pkg_name):
                    return True
            return False
        return any(
            filepath in pkg_data
            for repo_cache in self._source_repo_resources.values() if repo_cache is not None
            for _, pkg_data in repo_cache.resource_items()
        )

    def is_source_metadata_crawled(self, key, repo_name=None):
        if self._cache is not None and hasattr(self._cache, 'is_source_metadata_crawled'):
            if self._cache.is_source_metadata_crawled(key, repo_name=repo_name):
                return True
            if not self._has_lazy_source_providers():
                return False
        clean_key = key[1:] if key.startswith('_') else key
        meta_key = '_' + clean_key
        if repo_name is not None:
            repo_cache = self._source_repo_resources.get(repo_name)
            return bool(repo_cache is not None and meta_key in repo_cache._data)
        return any(
            meta_key in repo_cache._data
            for repo_cache in self._source_repo_resources.values() if repo_cache is not None
        )

    def get_release_resource(self, pkg_name, filepath='package.xml', require_crawled=False, include_truncation=False):
        content = self.get_release_resources(pkg_name, (filepath,), require_crawled=require_crawled).get(filepath)
        if not include_truncation:
            return content
        truncation = None
        if self._cache is not None and hasattr(self._cache, 'release_resources'):
            lock = getattr(self._cache, '_lock', None)
            with (lock if hasattr(lock, '__enter__') and hasattr(lock, '__exit__') else nullcontext()):
                truncation = get_truncation_entry(self._cache.release_resources.get(pkg_name), filepath)
        return content, truncation

    def _supports_batched_release_fetch(self):
        return any(
            (mp._has_unified_providers() if isinstance(mp, CachedManifestProvider) else provider_for(mp) is not None)
            for mp in (self._manifest_providers or ())
        )

    def get_release_resources(self, pkg_name, filepaths=('package.xml',), require_crawled=False):
        """Fetch multiple release resources for *pkg_name* in a single provider query when possible."""
        ordered_fps = list(dict.fromkeys(filepaths))
        if require_crawled and not self._has_lazy_release_providers():
            for fp in ordered_fps:
                if not self.is_release_resource_crawled(fp, pkg_name=pkg_name):
                    raise ResourceNotCrawledError(
                        "Release resource '%s' was not crawled in the cache for '%s'"
                        % (fp, self._distribution_file.name)
                    )
        if not ordered_fps:
            return {}
        with self._lock:
            pkg_cache = self._release_resources.setdefault(pkg_name, {})
            missing = [fp for fp in ordered_fps if fp not in pkg_cache]
            if not missing or pkg_name not in self._distribution_file.release_packages:
                return {fp: pkg_cache.get(fp) for fp in ordered_fps}
            repo = self._distribution_file.repositories[self._distribution_file.release_packages[pkg_name].repository_name].release_repository
            if repo is None or repo.version is None:
                return {fp: pkg_cache.get(fp) for fp in ordered_fps}
            providers = list(self._manifest_providers or ())

        resolved, errors_by_fp, permanent = {}, {}, set()
        dist_name = self._distribution_file.name
        for mp in providers:
            remaining = [fp for fp in missing if fp not in resolved and fp not in permanent]
            if not remaining:
                break
            if isinstance(mp, CachedManifestProvider):
                try:
                    fetched = mp.fetch_many(dist_name, repo, pkg_name, remaining)
                except SkipManifestProvider as e:
                    logger.debug('Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e))
                    continue
                except Exception as e:
                    logger.debug('Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e))
                    for fp in remaining:
                        errors_by_fp[fp] = e
                    continue
                infos = getattr(mp, 'last_fetch_infos', {}) or {}
                for fp in remaining:
                    val = fetched.get(fp)
                    if val is not None or (infos.get(fp) or {}).get('fetch_type') not in _UNRESOLVED_FETCH_TYPES:
                        resolved[fp] = val
                        errors_by_fp.pop(fp, None)
                continue
            is_unified = provider_for(mp) is not None
            rejected_none = set()

            def _accept(fp, raw):
                if raw is None:
                    if is_unified and fp != 'package.xml':
                        return None
                    rejected_none.add(fp)
                    return REJECT
                return raw

            mp_resolved, attempts_by_fp, perm_by_fp = run_batched_release_chain(
                (mp,), dist_name, repo, pkg_name, remaining, accept_file=_accept,
            )
            for fp, (val, _) in mp_resolved.items():
                resolved[fp] = val
                errors_by_fp.pop(fp, None)
            for fp in remaining:
                if fp in mp_resolved:
                    continue
                if fp in rejected_none:
                    if fp != 'package.xml':
                        errors_by_fp.pop(fp, None)
                    continue
                fp_attempts = attempts_by_fp.get(fp, ())
                err = _last_non_skipped_error(fp_attempts)
                if err is not None:
                    errors_by_fp[fp] = err
                    if perm_by_fp.get(fp):
                        permanent.add(fp)

        if errors_by_fp:
            raise next(errors_by_fp[fp] for fp in missing if fp in errors_by_fp)
        with self._lock:
            pkg_cache = self._release_resources.setdefault(pkg_name, {})
            for fp in missing:
                pkg_cache[fp] = resolved.get(fp)
            return {fp: pkg_cache.get(fp) for fp in ordered_fps}

    def get_release_package_xml(self, pkg_name):
        return self.get_release_resource(pkg_name, 'package.xml')

    def get_source_resource(self, pkg_name, filepath='package.xml', require_crawled=False, include_truncation=False):
        if require_crawled and not self._has_lazy_source_providers():
            if not self.is_source_resource_crawled(filepath, pkg_name=pkg_name):
                raise ResourceNotCrawledError(
                    "Source resource '%s' was not crawled in the cache for '%s'" % (filepath, self._distribution_file.name)
                )
        if pkg_name not in self._distribution_file.source_packages and self._has_lazy_source_providers():
            inferred_repo = None
            if pkg_name in self._distribution_file.release_packages:
                inferred_repo = self._distribution_file.release_packages[pkg_name].repository_name
            elif pkg_name in self._distribution_file.repositories:
                inferred_repo = pkg_name
            if inferred_repo is not None:
                self.get_source_repo_resources(inferred_repo)
        if pkg_name not in self._distribution_file.source_packages:
            return (None, None) if include_truncation else None
        repo_name = self._distribution_file.source_packages[pkg_name].repository_name
        repo_cache = self.get_source_repo_resources(repo_name)
        if repo_cache is not None and pkg_name in repo_cache:
            content = repo_cache.get_package_resources(pkg_name).get(filepath)
            if not include_truncation:
                return content
            truncation = (
                repo_cache.get_resource_truncation(pkg_name, filepath)
                if hasattr(repo_cache, 'get_resource_truncation')
                else None
            )
            return content, truncation
        return (None, None) if include_truncation else None

    def get_source_package_xml(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'package.xml', require_crawled=require_crawled)

    def get_source_repo_package_xmls(self, repo_name):
        return self.get_source_repo_resources(repo_name)

    def get_source_repo_metadata(self, repo_name, key=None, require_crawled=False, include_truncation=False):
        if repo_name not in self._distribution_file.repositories:
            if repo_name in self._distribution_file.source_packages:
                repo_name = self._distribution_file.source_packages[repo_name].repository_name
            elif repo_name in self._distribution_file.release_packages:
                repo_name = self._distribution_file.release_packages[repo_name].repository_name
        if require_crawled and not self._has_lazy_source_providers():
            if key is not None:
                if not self.is_source_metadata_crawled(key, repo_name=repo_name):
                    raise ResourceNotCrawledError(
                        "Source repository metadata '%s' was not crawled in the cache for '%s'" % (key, self._distribution_file.name)
                    )
            elif self.cache_config is not None and not self.cache_config.enabled_source_metadata():
                raise ResourceNotCrawledError(
                    "Source repository metadata was not crawled in the cache for '%s'" % self._distribution_file.name
                )
        repo_cache = self.get_source_repo_resources(repo_name)
        if repo_cache is None:
            return (None, None) if include_truncation else None
        if key is None:
            metadata = repo_cache.get_all_metadata()
            if not include_truncation:
                return metadata
            trunc_map = {}
            if hasattr(repo_cache, 'get_metadata_truncation'):
                for meta_key in metadata:
                    entry = repo_cache.get_metadata_truncation(meta_key)
                    if entry is not None:
                        trunc_map[meta_key] = entry
            return metadata, (trunc_map or None)
        value = repo_cache.get_metadata(key)
        if not include_truncation:
            return value
        truncation = (
            repo_cache.get_metadata_truncation(key)
            if hasattr(repo_cache, 'get_metadata_truncation')
            else None
        )
        return value, truncation

    def get_source_repo_resources(self, repo_name):
        with self._lock:
            if repo_name in self._source_repo_resources:
                return self._source_repo_resources[repo_name]
            if repo_name not in self._distribution_file.repositories:
                return None
            fallback_to_doc = (
                self.cache_config.fallback_src_to_doc
                if self.cache_config is not None
                else True
            )
            repo_entry = self._distribution_file.repositories[repo_name]
            repo = (
                repo_entry.source_repository
                if repo_entry.source_repository is not None or not fallback_to_doc
                else getattr(repo_entry, 'doc_repository', None)
            )
            if repo is None:
                return None
            providers = list(self._source_manifest_providers)

        final_err = None
        for mp in providers:
            if isinstance(mp, CachedSourceManifestProvider):
                try:
                    repo_cache = mp(repo)
                except SkipManifestProvider:
                    continue
                except Exception as e:
                    final_err = e
                    continue
            else:
                outcome = run_provider_chain(
                    (mp,), lambda p: call_source_provider(p, repo),
                    target=repo_name, dist_name=self._distribution_file.name,
                    accept=lambda raw: REJECT if raw is None else raw,
                )
                if not outcome.succeeded:
                    err = _last_non_skipped_error(outcome.attempts)
                    if err is not None:
                        final_err = err
                        if outcome.permanent:
                            break
                    continue
                repo_cache = outcome.result
            if repo_cache is not None:
                with self._lock:
                    self._source_repo_resources[repo_name] = repo_cache
                    for pkg_name in repo_cache:
                        if pkg_name[0] != '_':
                            self._distribution_file.source_packages[pkg_name] = Package(pkg_name, repo_name)
                    return self._source_repo_resources[repo_name]
        if final_err is not None:
            raise final_err

        with self._lock:
            self._source_repo_resources[repo_name] = None
        return None

    def _rosdep_entry(self, key, require_crawled=False):
        res = getattr(self._cache, 'rosdep_resources', None) if self._cache is not None else None
        keys = res.get('keys') if isinstance(res, dict) else None
        if not res or not isinstance(keys, dict):
            if require_crawled:
                raise ResourceNotCrawledError("rosdep_resources was not crawled for '%s'" % self._distribution_file.name)
            return None
        return keys.get(key)

    def get_rosdep_raw(self, key, require_crawled=False):
        entry = self._rosdep_entry(key, require_crawled=require_crawled)
        return entry.get('raw') if isinstance(entry, dict) else None

    def get_rosdep_resolved(self, key, os_name=None, os_version=None, require_crawled=False):
        entry = self._rosdep_entry(key, require_crawled=require_crawled)
        resolved = entry.get('resolved') if isinstance(entry, dict) else None
        if not isinstance(resolved, dict) or os_name is None:
            return resolved
        os_entry = resolved[os_name] if os_name in resolved else resolved.get('*')
        if not isinstance(os_entry, dict) or os_version is None:
            return os_entry
        if os_version in os_entry or '*' in os_entry:
            return os_entry[os_version] if os_version in os_entry else os_entry['*']
        wild = resolved.get('*') if os_name != '*' else None
        return (wild[os_version] if os_version in wild else wild.get('*')) if isinstance(wild, dict) else None

    def get_rosdep_description(self, key, preferred_platforms=('debian', 'ubuntu'), require_crawled=False):
        resolved = self.get_rosdep_resolved(key, require_crawled=require_crawled)
        if not isinstance(resolved, dict):
            return None
        for os_name in list(preferred_platforms) + [p for p in resolved if p not in preferred_platforms]:
            vers = resolved.get(os_name)
            for insts in (vers.values() if isinstance(vers, dict) else ()):
                for inst in (insts.values() if isinstance(insts, dict) else ()):
                    pkgs = inst.get('packages') if isinstance(inst, dict) else None
                    for meta in (pkgs.values() if isinstance(pkgs, dict) else ()):
                        desc = meta.get('description') if isinstance(meta, dict) else None
                        if isinstance(desc, str) and desc.strip():
                            return desc
        return None
