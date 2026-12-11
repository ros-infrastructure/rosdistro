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

import threading
from .distribution_cache import ResourceNotCrawledError, _build_package_condition_context
from .manifest_provider.bitbucket import BITBUCKET, bitbucket_manifest_provider
from .manifest_provider.cache import CachedManifestProvider
from .manifest_provider.chain import call_release_provider, call_source_provider
from .manifest_provider.engine import ManifestQuery, execute_query, provider_for
from .manifest_provider.git import GIT, git_manifest_provider, git_source_manifest_provider
from .manifest_provider.github import GITHUB, github_manifest_provider, github_source_manifest_provider
from .manifest_provider.gitlab import GITLAB, gitlab_manifest_provider, gitlab_source_manifest_provider
from .manifest_provider.sanitize import get_truncation_entry
from .manifest_provider.tar import TAR, tar_manifest_provider, tar_source_manifest_provider
from .package import Package
from . import logger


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
        if not self._manifest_providers:
            return False
        for mp in self._manifest_providers:
            if hasattr(mp, '_manifest_providers'):
                if mp._manifest_providers:
                    return True
            else:
                return True
        return False

    def _has_lazy_source_providers(self):
        if not self._source_manifest_providers:
            return False
        for mp in self._source_manifest_providers:
            if hasattr(mp, '_source_manifest_providers'):
                if mp._source_manifest_providers:
                    return True
            else:
                return True
        return False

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
                if repo_cache is not None and pkg_name in repo_cache and filepath in repo_cache[pkg_name]:
                    return True
            return False
        return any(
            filepath in pkg_data
            for repo_cache in self._source_repo_resources.values() if repo_cache is not None
            for _, pkg_data in repo_cache.items()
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
        if require_crawled and not self._has_lazy_release_providers():
            if not self.is_release_resource_crawled(filepath, pkg_name=pkg_name):
                raise ResourceNotCrawledError(
                    "Release resource '%s' was not crawled in the cache for '%s'" % (filepath, self._distribution_file.name)
                )
        with self._lock:
            pkg_cache = self._release_resources.setdefault(pkg_name, {})
            has_cached = filepath in pkg_cache
            cached_val = pkg_cache.get(filepath) if has_cached else None
            if not has_cached:
                if pkg_name not in self._distribution_file.release_packages:
                    return (None, None) if include_truncation else None
                pkg = self._distribution_file.release_packages[pkg_name]
                repo_name = pkg.repository_name
                repo = self._distribution_file.repositories[repo_name]
                if repo.release_repository is None:
                    return (None, None) if include_truncation else None
                repo = repo.release_repository
                if repo.version is None:
                    return (None, None) if include_truncation else None
                providers = list(self._manifest_providers)

        if not has_cached:
            content = None
            final_exception = None
            for mp in providers:
                try:
                    content = call_release_provider(
                        mp, self._distribution_file.name, repo, pkg_name, filepath
                    )
                except Exception as e:
                    # pass and try next manifest provider
                    logger.debug('Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e))
                    final_exception = e
                    continue
                if content is not None:
                    break

            if final_exception is not None and content is None:
                raise final_exception

            with self._lock:
                self._release_resources.setdefault(pkg_name, {})[filepath] = content
            cached_val = content

        content = cached_val
        if not include_truncation:
            return content
        cache_lock = getattr(self._cache, '_lock', None)
        if self._cache is not None and hasattr(self._cache, 'release_resources'):
            if cache_lock is not None and hasattr(cache_lock, '__enter__') and hasattr(cache_lock, '__exit__'):
                with cache_lock:
                    truncation = get_truncation_entry(self._cache.release_resources.get(pkg_name), filepath)
            else:
                truncation = get_truncation_entry(self._cache.release_resources.get(pkg_name), filepath)
        else:
            truncation = None
        return content, truncation

    def _supports_batched_release_fetch(self):
        if not self._manifest_providers:
            return False
        for mp in self._manifest_providers:
            if isinstance(mp, CachedManifestProvider):
                if mp._has_unified_providers():
                    return True
            elif provider_for(mp) is not None:
                return True
        return False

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
            if not missing:
                return {fp: pkg_cache.get(fp) for fp in ordered_fps}
            if pkg_name not in self._distribution_file.release_packages:
                return {fp: pkg_cache.get(fp) for fp in ordered_fps}
            pkg = self._distribution_file.release_packages[pkg_name]
            repo_entry = self._distribution_file.repositories[pkg.repository_name]
            repo = repo_entry.release_repository
            if repo is None or repo.version is None:
                return {fp: pkg_cache.get(fp) for fp in ordered_fps}
            providers = list(self._manifest_providers)

        if len(providers) == 1 and isinstance(providers[0], CachedManifestProvider):
            fetched = providers[0].fetch_many(
                self._distribution_file.name, repo, pkg_name, missing
            )
            with self._lock:
                pkg_cache = self._release_resources.setdefault(pkg_name, {})
                for fp in missing:
                    pkg_cache[fp] = fetched.get(fp)
        elif self._supports_batched_release_fetch():
            resolved = {}
            final_exception = None
            for mp in providers:
                remaining = [fp for fp in missing if fp not in resolved]
                if not remaining:
                    break
                if isinstance(mp, CachedManifestProvider):
                    try:
                        fetched = mp.fetch_many(
                            self._distribution_file.name, repo, pkg_name, remaining
                        )
                    except Exception as e:
                        logger.debug('Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e))
                        final_exception = e
                        continue
                    for fp in remaining:
                        if fp in fetched:
                            resolved[fp] = fetched[fp]
                    continue
                unified = provider_for(mp)
                if unified is not None:
                    try:
                        unified.accepts(repo)
                        query = ManifestQuery.for_release(repo, pkg_name, filepaths=tuple(remaining))
                        res = execute_query(unified, query)
                    except Exception as e:
                        logger.debug('Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e))
                        final_exception = e
                        continue
                    pkg_manifest = res.packages.get(pkg_name)
                    pkg_files = pkg_manifest.files if pkg_manifest is not None else {}
                    for fp in remaining:
                        if fp in res.errors:
                            final_exception = res.errors[fp]
                            continue
                        resolved[fp] = pkg_files.get(fp)
                else:
                    for fp in remaining:
                        try:
                            content = call_release_provider(
                                mp, self._distribution_file.name, repo, pkg_name, fp
                            )
                        except Exception as e:
                            logger.debug(
                                'Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e)
                            )
                            final_exception = e
                            continue
                        if content is not None:
                            resolved[fp] = content

            if final_exception is not None and any(fp not in resolved for fp in missing):
                raise final_exception
            with self._lock:
                pkg_cache = self._release_resources.setdefault(pkg_name, {})
                for fp in missing:
                    pkg_cache[fp] = resolved.get(fp)
        else:
            for fp in missing:
                self.get_release_resource(pkg_name, fp, require_crawled=require_crawled)

        with self._lock:
            pkg_cache = self._release_resources.get(pkg_name, {})
            return {fp: pkg_cache.get(fp) for fp in ordered_fps}

    def get_release_package_xml(self, pkg_name):
        return self.get_release_resource(pkg_name, 'package.xml')

    def get_release_readme(self, pkg_name, require_crawled=False, include_truncation=False):
        return self.get_release_resource(
            pkg_name, 'README.md', require_crawled=require_crawled, include_truncation=include_truncation
        )

    def get_release_changelog(self, pkg_name, require_crawled=False, include_truncation=False):
        return self.get_release_resource(
            pkg_name, 'CHANGELOG.rst', require_crawled=require_crawled, include_truncation=include_truncation
        )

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
            content = repo_cache[pkg_name].get(filepath)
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

    def get_source_readme(self, pkg_name, require_crawled=False, include_truncation=False):
        return self.get_source_resource(
            pkg_name, 'README.md', require_crawled=require_crawled, include_truncation=include_truncation
        )

    def get_source_changelog(self, pkg_name, require_crawled=False, include_truncation=False):
        return self.get_source_resource(
            pkg_name, 'CHANGELOG.rst', require_crawled=require_crawled, include_truncation=include_truncation
        )

    def get_source_launch_files(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'launch_files', require_crawled=require_crawled)

    def get_source_msg_files(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'msg_files', require_crawled=require_crawled)

    def get_source_srv_files(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'srv_files', require_crawled=require_crawled)

    def get_source_action_files(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'action_files', require_crawled=require_crawled)

    def get_source_msg_definitions(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'msg_definitions', require_crawled=require_crawled)

    def get_source_srv_definitions(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'srv_definitions', require_crawled=require_crawled)

    def get_source_action_definitions(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'action_definitions', require_crawled=require_crawled)

    def get_source_plugin_definitions(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'plugin_definitions', require_crawled=require_crawled)

    def get_source_launch_summaries(self, pkg_name, require_crawled=False):
        return self.get_source_resource(pkg_name, 'launch_summaries', require_crawled=require_crawled)

    def get_source_repo_package_xmls(self, repo_name):
        return self.get_source_repo_resources(repo_name)

    def get_source_repo_last_commit_time(self, repo_name, require_crawled=False):
        return self.get_source_repo_metadata(repo_name, 'last_commit_time', require_crawled=require_crawled)

    def get_source_repo_contributing(self, repo_name, require_crawled=False, include_truncation=False):
        return self.get_source_repo_metadata(
            repo_name, 'contributing', require_crawled=require_crawled, include_truncation=include_truncation
        )

    def get_source_repo_readme(self, repo_name, require_crawled=False, include_truncation=False):
        return self.get_source_repo_metadata(
            repo_name, 'readme', require_crawled=require_crawled, include_truncation=include_truncation
        )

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

        final_exception = None
        for mp in providers:
            try:
                repo_cache = call_source_provider(mp, repo)
            except Exception as e:
                # pass and try next manifest provider
                logger.debug('Skipped "%s()": %s' % (getattr(mp, '__name__', str(mp)), e))
                final_exception = e
                continue
            if repo_cache is not None:
                # Update map of package XMLs, and also list of known package names.
                with self._lock:
                    self._source_repo_resources[repo_name] = repo_cache
                    for pkg_name in repo_cache:
                        if pkg_name[0] != '_':
                            self._distribution_file.source_packages[pkg_name] = Package(pkg_name, repo_name)
                    return self._source_repo_resources[repo_name]
        if final_exception is not None:
            raise final_exception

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
