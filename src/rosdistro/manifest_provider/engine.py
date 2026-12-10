# Software License Agreement (BSD License)
#
# Copyright (c) 2026, Open Source Robotics Foundation, Inc.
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

import posixpath
import socket
from typing import Any, Dict, FrozenSet, NamedTuple, Optional, Tuple
from urllib.error import URLError
import xml.etree.ElementTree as ET

from catkin_pkg.package import InvalidPackage, parse_package_string

from rosdistro import logger
from rosdistro.fetch_reporter import report_instant_sub_fetch, report_sub_fetch
from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
from rosdistro.manifest_provider.cmake_plugin_parser import discover_cmake_plugin_xml_paths
from rosdistro.manifest_provider.launch_parser import parse_launch_file
from rosdistro.manifest_provider.sanitize import (
    DOC_METADATA_FILENAME_MAP,
    sanitize_xml,
)
from rosdistro.manifest_provider.tree import (
    DEFAULT_SOURCE_FILEPATHS,
    PACKAGE_ASSET_LIST_RESOURCES,
    PACKAGE_DICT_RESOURCES,
    PACKAGE_INTERFACE_DEFINITION_RESOURCES,
    PACKAGE_LAUNCH_SUMMARIES_RESOURCE,
    PACKAGE_PLUGIN_DEFINITIONS_RESOURCE,
    ROOT_DOC_CANDIDATES,
    find_package_cmake_plugin_candidates,
    partition_repo_tree,
)
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.source_repository_cache import SourceRepositoryCache


class ManifestQuery(NamedTuple):
    """Immutable query profile describing what a manifest provider should fetch."""

    repo: Any
    ref: Optional[str]
    ref_is_tag: bool
    package_name: Optional[str]
    subpath: str
    filepaths: Tuple[str, ...]
    metadata: Optional[Tuple[str, ...]]
    label: str

    @classmethod
    def for_release(cls, repo, pkg_name, filepaths=('package.xml',)):
        """Build a direct-strategy query profile for a single released package."""
        release_tag = repo.get_release_tag(pkg_name)
        if getattr(repo, 'type', 'git') == 'tar':
            ref = None
            ref_is_tag = False
            subpath = release_tag
        else:
            ref = release_tag
            ref_is_tag = True
            subpath = ''
        return cls(
            repo=repo,
            ref=ref,
            ref_is_tag=ref_is_tag,
            package_name=pkg_name,
            subpath=subpath,
            filepaths=tuple(filepaths),
            metadata=(),
            label='release',
        )

    @classmethod
    def for_source(cls, repo, filepaths=DEFAULT_SOURCE_FILEPATHS, metadata=None):
        """Build a tree-strategy query profile for a source or doc repository."""
        resolved_filepaths = (
            tuple(DEFAULT_SOURCE_FILEPATHS) if filepaths is None else tuple(filepaths)
        )
        resolved_metadata = None if metadata is None else tuple(metadata)
        return cls(
            repo=repo,
            ref=getattr(repo, 'version', None),
            ref_is_tag=False,
            package_name=None,
            subpath='',
            filepaths=resolved_filepaths,
            metadata=resolved_metadata,
            label='source',
        )

    @property
    def discover(self):
        return self.package_name is None

    @property
    def needs_tree(self):
        if self.discover:
            return True
        if any(
            fp in PACKAGE_ASSET_LIST_RESOURCES or fp in PACKAGE_DICT_RESOURCES
            for fp in self.filepaths
        ):
            return True
        if self.metadata is None or any(m in ROOT_DOC_CANDIDATES for m in self.metadata):
            return True
        return False

    @property
    def required(self) -> FrozenSet[str]:
        if self.discover:
            return frozenset(('package.xml',))
        return frozenset(fp for fp in self.filepaths if fp == 'package.xml')

    @property
    def has_metadata_request(self):
        return self.metadata is None or len(self.metadata) > 0

    def wants_metadata(self, key):
        return self.metadata is None or key in self.metadata


class PackageManifest(NamedTuple):
    name: str
    package_path: str
    files: Dict[str, Any]


class ManifestResult(object):
    """Structured result returned by ``execute_query()``."""

    def __init__(self, packages, ref=None, metadata=None, errors=None):
        self.packages = packages
        self.ref = ref
        self.metadata = dict(metadata) if metadata else {}
        self.errors = dict(errors) if errors else {}

    def file(self, filepath, pkg_name=None):
        """Return fetched contents for *filepath*, re-raising any recorded error for it."""
        if filepath in self.errors:
            raise self.errors[filepath]
        if pkg_name is None:
            if len(self.packages) != 1:
                raise KeyError('Package name required when result contains %d packages' % len(self.packages))
            pkg_manifest = next(iter(self.packages.values()))
        else:
            pkg_manifest = self.packages[pkg_name]
        return pkg_manifest.files.get(filepath)

    def to_source_repository_cache(self):
        cache = SourceRepositoryCache.from_ref(self.ref)
        for meta_key, meta_val in self.metadata.items():
            cache.set_metadata(meta_key, meta_val)
        for pkg_name, pkg_manifest in self.packages.items():
            pkg_path = pkg_manifest.package_path
            if 'package.xml' in pkg_manifest.files:
                cache.add(pkg_name, pkg_path, pkg_manifest.files['package.xml'], 'package.xml')
            for filepath, content in pkg_manifest.files.items():
                if filepath == 'package.xml':
                    continue
                cache.add(pkg_name, pkg_path, content, filepath)
        return cache


class ManifestSession(object):
    """Per-query transport session opened by a ``ManifestProvider``."""

    ref = None

    def list_files(self):
        raise SkipManifestProvider('tree listing not supported')

    def read_file(self, path):
        raise NotImplementedError()

    def prefetch_files(self, paths):
        """Optionally prefetch *paths* into a session-local cache before ``read_file()`` calls."""
        pass

    def fetch_metadata(self, keys):
        return {}

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


class ManifestProvider(object):
    """Stateless transport provider capable of executing ``ManifestQuery`` profiles."""

    _is_rosdistro_manifest_provider = True
    name = None

    def accepts(self, repo):
        raise NotImplementedError()

    def open(self, query):
        raise NotImplementedError()

    def is_permanent_error(self, err, repo):
        return False

    def missing_is_permanent(self, repo):
        return False


def provider_for(obj):
    """Return the underlying ``ManifestProvider`` for *obj*, or ``None`` for legacy callables."""
    if isinstance(obj, ManifestProvider):
        return obj
    # Inspect __dict__ directly so unittest.mock.MagicMock never fools detection.
    obj_dict = getattr(obj, '__dict__', None)
    if isinstance(obj_dict, dict):
        candidate = obj_dict.get('_unified_provider')
        if isinstance(candidate, ManifestProvider):
            return candidate
    return None


def _extract_export_plugin_attrs(package_xml):
    """Return raw ``plugin`` attribute values from direct ``<export>`` children of *package_xml*."""
    try:
        root = ET.fromstring(package_xml)
    except (ET.ParseError, ValueError):
        return []
    raw_paths = []
    for child in root:
        tag = child.tag.rsplit('}', 1)[-1] if '}' in child.tag else child.tag
        if tag != 'export':
            continue
        for export_elem in child:
            plugin_attr = export_elem.attrib.get('plugin')
            if plugin_attr is not None:
                stripped = plugin_attr.strip()
                if stripped:
                    raw_paths.append(stripped)
    return raw_paths


def _resolve_plugin_xml_path(raw_plugin_attr, package_path, pkg_name, blob_path_set):
    """Resolve a ``package.xml`` ``plugin`` attribute to a safe package-relative POSIX path
    inside *blob_path_set*, or return ``None`` if invalid/unsafe/missing.
    """
    norm = raw_plugin_attr.replace('\\', '/').strip()
    if norm == '${prefix}':
        return None
    rel = norm[len('${prefix}/'):] if norm.startswith('${prefix}/') else norm
    if not rel or rel.startswith('/'):
        logger.debug(
            'Ignoring absolute plugin path "%s" in package "%s"' % (raw_plugin_attr, pkg_name)
        )
        return None
    raw_segments = rel.split('/')
    if any(seg == '..' for seg in raw_segments):
        logger.debug(
            'Rejecting plugin path with parent traversal "%s" in package "%s"'
            % (raw_plugin_attr, pkg_name)
        )
        return None
    if len(raw_segments[0]) >= 2 and raw_segments[0][1] == ':':
        logger.debug(
            'Rejecting drive-qualified plugin path "%s" in package "%s"'
            % (raw_plugin_attr, pkg_name)
        )
        return None
    clean_segments = [seg for seg in raw_segments if seg not in ('', '.')]
    if not clean_segments:
        return None
    candidate_rel = '/'.join(clean_segments)

    pkg_prefix = package_path.replace('\\', '/').strip('/')
    repo_rel = posixpath.join(pkg_prefix, candidate_rel) if pkg_prefix else candidate_rel
    if repo_rel in blob_path_set:
        return candidate_rel

    if pkg_name:
        share_prefix = 'share/%s/' % pkg_name
        if candidate_rel.startswith(share_prefix):
            remainder = candidate_rel[len(share_prefix):]
            if remainder:
                fallback_repo_rel = (
                    posixpath.join(pkg_prefix, remainder) if pkg_prefix else remainder
                )
                if fallback_repo_rel in blob_path_set:
                    return remainder

    logger.debug(
        'Referenced plugin XML "%s" for package "%s" was not found in repository tree'
        % (raw_plugin_attr, pkg_name)
    )
    return None


def discover_plugin_xml_paths(package_xml, package_path, pkg_name, blob_path_set):
    """Discover, validate, deduplicate, and sort package-relative pluginlib XML paths."""
    resolved = set()
    for raw_attr in _extract_export_plugin_attrs(package_xml):
        rel_path = _resolve_plugin_xml_path(raw_attr, package_path, pkg_name, blob_path_set)
        if rel_path is not None:
            resolved.add(rel_path)
    return sorted(resolved)


def _execute_tree_query(provider, session, query):
    repo = query.repo
    label = query.label

    with report_sub_fetch('%s:repo_tree' % label, repo.name, provider.name) as ctx:
        try:
            blob_paths = session.list_files()
        except SkipManifestProvider:
            ctx.status = 'skip'
            raise
        except PermanentManifestError:
            ctx.status = 'failed'
            raise
        except Exception as e:
            ctx.status = 'failed'
            if provider.is_permanent_error(e, repo):
                raise PermanentManifestError(str(e)) from e
            raise

    blob_path_set = {p.replace('\\', '/').strip('/') for p in blob_paths if p and p.strip('/')}
    with report_sub_fetch('%s:partition_tree' % label, repo.name, provider.name):
        package_xml_paths, package_assets, root_files = partition_repo_tree(blob_paths)

    metadata = {}
    if query.has_metadata_request:
        non_doc_keys = (
            None
            if query.metadata is None
            else tuple(k for k in query.metadata if k not in ROOT_DOC_CANDIDATES)
        )
        if non_doc_keys is None or len(non_doc_keys) > 0:
            fetched_meta = session.fetch_metadata(non_doc_keys) or {}
            for meta_key, meta_val in fetched_meta.items():
                if query.wants_metadata(meta_key):
                    metadata[meta_key] = meta_val

        for meta_key, candidates in ROOT_DOC_CANDIDATES.items():
            if not query.wants_metadata(meta_key):
                continue
            matching_candidates = [c for c in candidates if c in root_files]
            if not matching_candidates:
                report_instant_sub_fetch(
                    '%s:metadata:%s' % (label, meta_key),
                    repo.name,
                    provider.name,
                    status='not_found',
                    detail='not_in_tree',
                )
                continue
            with report_sub_fetch('%s:metadata:%s' % (label, meta_key), repo.name, provider.name) as ctx:
                found_doc = False
                had_error = False
                for candidate in matching_candidates:
                    try:
                        doc_contents = session.read_file(candidate)
                    except (URLError, TimeoutError, socket.timeout, OSError, RuntimeError):
                        had_error = True
                        continue
                    if doc_contents is None:
                        continue
                    metadata[meta_key] = doc_contents
                    filename_key = DOC_METADATA_FILENAME_MAP.get(meta_key)
                    if filename_key:
                        metadata[filename_key] = candidate
                    found_doc = True
                    break
                if not found_doc:
                    ctx.status = 'failed' if had_error else 'not_found'

    wants_plugin_defs = PACKAGE_PLUGIN_DEFINITIONS_RESOURCE in query.filepaths
    wants_launch_summaries = PACKAGE_LAUNCH_SUMMARIES_RESOURCE in query.filepaths
    cmake_candidates_by_pkg = (
        find_package_cmake_plugin_candidates(blob_paths)
        if wants_plugin_defs and package_xml_paths
        else {}
    )

    parsed_packages = []
    package_plugin_paths = {}
    for package_path in package_xml_paths:
        xml_rel = posixpath.join(package_path, 'package.xml') if package_path else 'package.xml'
        pkg_target = '%s/%s' % (repo.name, package_path) if package_path else repo.name
        with report_sub_fetch('%s:package.xml' % label, pkg_target, provider.name) as ctx:
            try:
                package_xml = session.read_file(xml_rel)
            except HostRateLimitError:
                ctx.status = 'failed'
                raise
            except Exception as e:
                ctx.status = 'failed'
                raise RuntimeError('Unable to fetch package.xml from %s: %s' % (repo.url, e)) from e
            if package_xml is None:
                ctx.status = 'failed'
                raise RuntimeError('Unable to find package.xml at "%s" in %s' % (xml_rel, repo.url))
            try:
                name = parse_package_string(package_xml).name
            except InvalidPackage as e:
                ctx.status = 'failed'
                raise RuntimeError('Unable to parse package.xml file found in %s' % repo.url) from e
            ctx.target = '%s/%s' % (repo.name, name)
        parsed_packages.append((package_path, name, package_xml))
        if wants_plugin_defs:
            package_plugin_paths[package_path] = discover_plugin_xml_paths(
                package_xml, package_path, name, blob_path_set
            )

    requested_def_assets = [
        PACKAGE_INTERFACE_DEFINITION_RESOURCES[fp]
        for fp in query.filepaths
        if fp in PACKAGE_INTERFACE_DEFINITION_RESOURCES
    ]
    if wants_launch_summaries:
        requested_def_assets.append('launch_files')
    if (requested_def_assets or wants_plugin_defs) and parsed_packages:
        prefetch_targets = []
        seen_targets = set()

        def _add_prefetch(pkg_dir, rel_asset):
            rel_target = (
                posixpath.join(pkg_dir, rel_asset) if pkg_dir else rel_asset
            ).replace('\\', '/').strip('/')
            if rel_target not in seen_targets:
                seen_targets.add(rel_target)
                prefetch_targets.append(rel_target)

        for package_path, _, _ in parsed_packages:
            pkg_asset_map = package_assets.get(package_path, {})
            for asset_key in requested_def_assets:
                for rel_asset in pkg_asset_map.get(asset_key, ()):
                    _add_prefetch(package_path, rel_asset)
            if wants_plugin_defs:
                for rel_plugin in package_plugin_paths.get(package_path, ()):
                    _add_prefetch(package_path, rel_plugin)
                for rel_cmake in cmake_candidates_by_pkg.get(package_path, ()):
                    _add_prefetch(package_path, rel_cmake)
        if prefetch_targets:
            session.prefetch_files(prefetch_targets)

    # Discover ROS 2 ament_cmake pluginlib_export_plugin_description_file() exports
    if wants_plugin_defs and cmake_candidates_by_pkg and parsed_packages:
        newly_discovered_targets = []
        seen_new_targets = set()
        for package_path, name, _ in parsed_packages:
            cmake_rels = cmake_candidates_by_pkg.get(package_path)
            if not cmake_rels:
                continue
            pkg_label = '%s/%s' % (repo.name, name)
            existing_set = set(package_plugin_paths.get(package_path, ()))
            cmake_discovered = set()
            failed_cmake = 0
            missing_cmake = 0
            with report_sub_fetch('%s:plugin_cmake' % label, pkg_label, provider.name) as ctx:
                for rel_cmake in cmake_rels:
                    rel_target = (
                        posixpath.join(package_path, rel_cmake) if package_path else rel_cmake
                    ).replace('\\', '/').strip('/')
                    try:
                        cmake_text = session.read_file(rel_target)
                    except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                        ctx.status = 'failed'
                        raise
                    except UnicodeDecodeError as e:
                        logger.debug(
                            'Skipping non-UTF-8 CMake file "%s" in %s: %s'
                            % (rel_target, repo.url, e)
                        )
                        failed_cmake += 1
                        continue
                    except Exception as e:
                        logger.warning(
                            'Unable to fetch CMake file "%s" from %s: %s'
                            % (rel_target, repo.url, e)
                        )
                        failed_cmake += 1
                        continue
                    if cmake_text is None:
                        missing_cmake += 1
                        continue
                    for rel_plugin in discover_cmake_plugin_xml_paths(
                        cmake_text, package_path, rel_cmake, name, blob_path_set
                    ):
                        cmake_discovered.add(rel_plugin)
                detail_parts = ['cmake=%d' % len(cmake_rels), 'plugins=%d' % len(cmake_discovered)]
                if missing_cmake:
                    detail_parts.append('missing=%d' % missing_cmake)
                if failed_cmake:
                    detail_parts.append('failed=%d' % failed_cmake)
                ctx.detail = ', '.join(detail_parts)
                if failed_cmake == len(cmake_rels):
                    ctx.status = 'failed'
                elif missing_cmake == len(cmake_rels):
                    ctx.status = 'not_found'
            if cmake_discovered:
                merged = sorted(existing_set | cmake_discovered)
                package_plugin_paths[package_path] = merged
                for rel_plugin in cmake_discovered - existing_set:
                    rel_target = (
                        posixpath.join(package_path, rel_plugin) if package_path else rel_plugin
                    ).replace('\\', '/').strip('/')
                    if rel_target not in seen_new_targets:
                        seen_new_targets.add(rel_target)
                        newly_discovered_targets.append(rel_target)
        if newly_discovered_targets:
            session.prefetch_files(newly_discovered_targets)

    packages = {}
    for package_path, name, package_xml in parsed_packages:
        pkg_files = {'package.xml': package_xml}
        pkg_label = '%s/%s' % (repo.name, name)
        for filepath in query.filepaths:
            if filepath == 'package.xml':
                continue
            if filepath in PACKAGE_ASSET_LIST_RESOURCES:
                assets = package_assets.get(package_path, {}).get(filepath, [])
                pkg_files[filepath] = assets
                report_instant_sub_fetch(
                    '%s:%s' % (label, filepath),
                    pkg_label,
                    provider.name,
                    status='ok',
                    detail='count=%d' % len(assets),
                )
                continue
            if filepath in PACKAGE_INTERFACE_DEFINITION_RESOURCES:
                asset_key = PACKAGE_INTERFACE_DEFINITION_RESOURCES[filepath]
                assets = package_assets.get(package_path, {}).get(asset_key, [])
                if not assets:
                    pkg_files[filepath] = {}
                    report_instant_sub_fetch(
                        '%s:%s' % (label, filepath),
                        pkg_label,
                        provider.name,
                        status='ok',
                        detail='count=0',
                    )
                    continue
                definitions = {}
                failed_count = 0
                missing_count = 0
                with report_sub_fetch('%s:%s' % (label, filepath), pkg_label, provider.name) as ctx:
                    for rel_asset in assets:
                        rel_target = (
                            posixpath.join(package_path, rel_asset) if package_path else rel_asset
                        ).replace('\\', '/').strip('/')
                        try:
                            contents = session.read_file(rel_target)
                        except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                            ctx.status = 'failed'
                            raise
                        except UnicodeDecodeError as e:
                            logger.debug(
                                'Skipping non-UTF-8 interface file "%s" in %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            definitions[rel_asset] = None
                            failed_count += 1
                            continue
                        except Exception as e:
                            logger.warning(
                                'Unable to fetch interface file "%s" from %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            definitions[rel_asset] = None
                            failed_count += 1
                            continue
                        if contents is None:
                            definitions[rel_asset] = None
                            missing_count += 1
                        else:
                            definitions[rel_asset] = contents
                    detail_parts = ['count=%d' % len(assets)]
                    if missing_count:
                        detail_parts.append('missing=%d' % missing_count)
                    if failed_count:
                        detail_parts.append('failed=%d' % failed_count)
                    ctx.detail = ', '.join(detail_parts)
                    if failed_count == len(assets):
                        ctx.status = 'failed'
                    elif missing_count == len(assets):
                        ctx.status = 'not_found'
                pkg_files[filepath] = definitions
                continue
            if filepath == PACKAGE_PLUGIN_DEFINITIONS_RESOURCE:
                plugin_paths = package_plugin_paths.get(package_path, [])
                if not plugin_paths:
                    pkg_files[filepath] = {}
                    report_instant_sub_fetch(
                        '%s:%s' % (label, filepath),
                        pkg_label,
                        provider.name,
                        status='ok',
                        detail='count=0',
                    )
                    continue
                plugin_defs = {}
                failed_count = 0
                missing_count = 0
                with report_sub_fetch('%s:%s' % (label, filepath), pkg_label, provider.name) as ctx:
                    for rel_plugin in plugin_paths:
                        rel_target = (
                            posixpath.join(package_path, rel_plugin) if package_path else rel_plugin
                        ).replace('\\', '/').strip('/')
                        try:
                            contents = session.read_file(rel_target)
                        except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                            ctx.status = 'failed'
                            raise
                        except UnicodeDecodeError as e:
                            logger.debug(
                                'Skipping non-UTF-8 plugin XML "%s" in %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            plugin_defs[rel_plugin] = None
                            failed_count += 1
                            continue
                        except Exception as e:
                            logger.warning(
                                'Unable to fetch plugin XML "%s" from %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            plugin_defs[rel_plugin] = None
                            failed_count += 1
                            continue
                        if contents is None:
                            plugin_defs[rel_plugin] = None
                            missing_count += 1
                            continue
                        try:
                            plugin_defs[rel_plugin] = sanitize_xml(contents)
                        except Exception as e:
                            logger.warning(
                                'Unable to sanitize malformed plugin XML "%s" in %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            plugin_defs[rel_plugin] = None
                            failed_count += 1
                    detail_parts = ['count=%d' % len(plugin_paths)]
                    if missing_count:
                        detail_parts.append('missing=%d' % missing_count)
                    if failed_count:
                        detail_parts.append('failed=%d' % failed_count)
                    ctx.detail = ', '.join(detail_parts)
                    if failed_count == len(plugin_paths):
                        ctx.status = 'failed'
                    elif missing_count == len(plugin_paths):
                        ctx.status = 'not_found'
                pkg_files[filepath] = plugin_defs
                continue
            if filepath == PACKAGE_LAUNCH_SUMMARIES_RESOURCE:
                launch_assets = package_assets.get(package_path, {}).get('launch_files', [])
                if not launch_assets:
                    pkg_files[filepath] = {}
                    report_instant_sub_fetch(
                        '%s:%s' % (label, filepath),
                        pkg_label,
                        provider.name,
                        status='ok',
                        detail='count=0',
                    )
                    continue
                summaries = {}
                failed_count = 0
                missing_count = 0
                with report_sub_fetch('%s:%s' % (label, filepath), pkg_label, provider.name) as ctx:
                    for rel_launch in launch_assets:
                        rel_target = (
                            posixpath.join(package_path, rel_launch) if package_path else rel_launch
                        ).replace('\\', '/').strip('/')
                        try:
                            contents = session.read_file(rel_target)
                        except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                            ctx.status = 'failed'
                            raise
                        except UnicodeDecodeError as e:
                            logger.debug(
                                'Skipping non-UTF-8 launch file "%s" in %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            failed_count += 1
                            continue
                        except Exception as e:
                            logger.warning(
                                'Unable to fetch launch file "%s" from %s: %s'
                                % (rel_target, repo.url, e)
                            )
                            failed_count += 1
                            continue
                        if contents is None:
                            missing_count += 1
                            continue
                        summary = parse_launch_file(rel_launch, contents)
                        if summary is None:
                            logger.debug(
                                'Omitting unparseable launch file "%s" in %s'
                                % (rel_target, repo.url)
                            )
                            failed_count += 1
                            continue
                        summaries[rel_launch] = summary
                    detail_parts = ['count=%d' % len(launch_assets)]
                    if len(summaries) != len(launch_assets):
                        detail_parts.append('parsed=%d' % len(summaries))
                    if missing_count:
                        detail_parts.append('missing=%d' % missing_count)
                    if failed_count:
                        detail_parts.append('failed=%d' % failed_count)
                    ctx.detail = ', '.join(detail_parts)
                    if failed_count == len(launch_assets):
                        ctx.status = 'failed'
                    elif missing_count == len(launch_assets):
                        ctx.status = 'not_found'
                pkg_files[filepath] = summaries
                continue
            rel_target = (
                posixpath.join(package_path, filepath) if package_path else filepath
            ).replace('\\', '/').strip('/')
            if rel_target not in blob_path_set:
                report_instant_sub_fetch(
                    '%s:%s' % (label, filepath),
                    pkg_label,
                    provider.name,
                    status='not_found',
                    detail='not_in_tree',
                )
                continue
            with report_sub_fetch('%s:%s' % (label, filepath), pkg_label, provider.name) as ctx:
                try:
                    contents = session.read_file(rel_target)
                except HostRateLimitError:
                    ctx.status = 'failed'
                    raise
                except Exception as e:
                    ctx.status = 'failed'
                    raise RuntimeError(
                        'Unable to fetch %s from %s: %s' % (filepath, repo.url, e)
                    ) from e
                if contents is None:
                    ctx.status = 'not_found'
                    continue
            pkg_files[filepath] = contents

        packages[name] = PackageManifest(name=name, package_path=package_path, files=pkg_files)

    return ManifestResult(packages=packages, ref=session.ref, metadata=metadata)


def _execute_direct_query(provider, session, query):
    repo = query.repo
    pkg_name = query.package_name
    required = query.required

    # Fetch required files first so missing/broken package.xml aborts before optional files.
    ordered_filepaths = [fp for fp in query.filepaths if fp in required] + [
        fp for fp in query.filepaths if fp not in required
    ]

    pkg_files = {}
    errors = {}
    for filepath in ordered_filepaths:
        rel_path = posixpath.join(query.subpath, filepath) if query.subpath else filepath
        is_required = filepath in required
        try:
            contents = session.read_file(rel_path)
        except PermanentManifestError as e:
            if is_required:
                raise
            errors[filepath] = e
            continue
        except Exception as e:
            classified = (
                PermanentManifestError('Failed to fetch "%s" from "%s": %s' % (rel_path, repo.url, e))
                if provider.is_permanent_error(e, repo)
                else e
            )
            if is_required:
                if classified is not e:
                    raise classified from e
                raise
            errors[filepath] = classified
            continue

        if contents is None:
            if is_required:
                if provider.missing_is_permanent(repo):
                    raise PermanentManifestError(
                        'Failed to fetch "%s" from "%s"' % (rel_path, repo.url)
                    )
                raise RuntimeError('Could not find %s in "%s"' % (rel_path, repo.url))
            pkg_files[filepath] = None
        else:
            pkg_files[filepath] = contents

    packages = {pkg_name: PackageManifest(name=pkg_name, package_path=query.subpath, files=pkg_files)}
    return ManifestResult(packages=packages, ref=session.ref, metadata={}, errors=errors)


def execute_query(provider, query):
    """Execute *query* against *provider* and return a ``ManifestResult``."""
    provider.accepts(query.repo)
    with provider.open(query) as session:
        if query.discover:
            return _execute_tree_query(provider, session, query)
        return _execute_direct_query(provider, session, query)


def fetch_release_file(provider, repo, pkg_name, filepath='package.xml'):
    """Legacy-compatible helper fetching one release file through *provider*."""
    provider.accepts(repo)
    query = ManifestQuery.for_release(repo, pkg_name, filepaths=(filepath,))
    result = execute_query(provider, query)
    return result.file(filepath, pkg_name=pkg_name)


def fetch_source_cache(provider, repo, filepaths=DEFAULT_SOURCE_FILEPATHS, metadata=None):
    """Legacy-compatible helper fetching a ``SourceRepositoryCache`` through *provider*."""
    provider.accepts(repo)
    query = ManifestQuery.for_source(repo, filepaths=filepaths, metadata=metadata)
    result = execute_query(provider, query)
    return result.to_source_repository_cache()
