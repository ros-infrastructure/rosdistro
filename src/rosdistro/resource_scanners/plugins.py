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

"""Built-in scanner for ROS 1 and ROS 2 pluginlib XML definitions."""

import posixpath
import xml.etree.ElementTree as ET

from rosdistro import logger
from rosdistro.cache_profiler import trace_operation
from rosdistro.fetch_reporter import report_instant_sub_fetch, report_sub_fetch
from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
from rosdistro.manifest_provider.sanitize import sanitize_xml
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.resource_scanners.base import (
    ResourceSpec,
    ScanPlan,
    SourceResourceScanner,
    normalize_posix_rel_path,
)
from rosdistro.resource_scanners.cmake_plugin_parser import discover_cmake_plugin_xml_paths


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


def _find_cmake_candidates_for_package(rel_paths):
    """Return sorted ``CMakeLists.txt`` relative paths if *rel_paths* contains a candidate XML."""
    cmake_files = []
    has_candidate_xml = False
    for rel_path in rel_paths:
        basename = rel_path.rsplit('/', 1)[-1]
        if basename == 'CMakeLists.txt':
            cmake_files.append(rel_path)
        elif (
            rel_path != 'package.xml'
            and basename.lower().endswith('.xml')
            and not basename.lower().endswith('.launch.xml')
        ):
            has_candidate_xml = True
    if has_candidate_xml and cmake_files:
        return sorted(set(cmake_files))
    return []


def find_package_cmake_plugin_candidates(blob_paths):
    """Return a dict mapping each top-level ``package_path`` to sorted package-relative
    ``CMakeLists.txt`` paths for packages that own at least one non-``package.xml``,
    non-``.launch.xml`` XML file (candidate ``ament_cmake`` pluginlib packages).
    """
    from rosdistro.manifest_provider.tree import partition_package_tree

    package_xml_paths, _, owned_files = partition_package_tree(blob_paths)
    candidates = {}
    for pkg_dir in package_xml_paths:
        cmake_files = _find_cmake_candidates_for_package(owned_files.get(pkg_dir, ()))
        if cmake_files:
            candidates[pkg_dir] = cmake_files
    return candidates


class PluginResourceScanner(SourceResourceScanner):
    """Scans packages for pluginlib XML definitions declared via ``package.xml`` or ``CMakeLists.txt``."""

    name = 'plugins'
    resources = (
        ResourceSpec(
            name='plugin_definitions',
            scope='package',
            value_kind='path_map',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            description=(
                'Mapping of relative pluginlib XML file paths referenced by package.xml '
                '<export>/*[@plugin] or ament_cmake pluginlib_export_plugin_description_file() '
                'to their full sanitized XML contents'
            ),
        ),
    )

    def plan(self, ctx, requested_resources):
        if 'plugin_definitions' not in requested_resources or not ctx.packages:
            return ScanPlan()

        package_plugin_paths = {}
        cmake_candidates_by_pkg = {}
        prefetch_paths = []
        seen_prefetch = set()

        def _add_prefetch(pkg_dir, rel_asset):
            repo_rel = ctx.repo_rel_path(pkg_dir, rel_asset)
            if repo_rel not in seen_prefetch:
                seen_prefetch.add(repo_rel)
                prefetch_paths.append(repo_rel)

        for pkg in ctx.packages:
            export_plugins = discover_plugin_xml_paths(
                pkg.package_xml, pkg.package_path, pkg.name, ctx.blob_path_set
            )
            package_plugin_paths[pkg.package_path] = export_plugins
            for rel_plugin in export_plugins:
                _add_prefetch(pkg.package_path, rel_plugin)

            cmake_rels = _find_cmake_candidates_for_package(pkg.owned_files)
            if cmake_rels:
                cmake_candidates_by_pkg[pkg.package_path] = cmake_rels
                for rel_cmake in cmake_rels:
                    _add_prefetch(pkg.package_path, rel_cmake)

        return ScanPlan(
            prefetch_paths=tuple(prefetch_paths),
            state={
                'plugin_paths': package_plugin_paths,
                'cmake_candidates': cmake_candidates_by_pkg,
                'cmake_prepared': False,
            },
        )

    def prepare(self, ctx, requested_resources, state):
        if (
            'plugin_definitions' not in requested_resources
            or not state
            or state.get('cmake_prepared')
        ):
            return ()

        state['cmake_prepared'] = True
        cmake_candidates_by_pkg = state.get('cmake_candidates')
        if not cmake_candidates_by_pkg or not ctx.packages:
            return ()

        package_plugin_paths = state['plugin_paths']
        newly_discovered_targets = []
        seen_new_targets = set()

        for pkg in ctx.packages:
            cmake_rels = cmake_candidates_by_pkg.get(pkg.package_path)
            if not cmake_rels:
                continue
            pkg_label = ctx.package_label(pkg)
            existing_set = set(package_plugin_paths.get(pkg.package_path, ()))
            cmake_discovered = set()
            failed_cmake = 0
            missing_cmake = 0
            with report_sub_fetch(
                '%s:plugin_cmake' % ctx.label, pkg_label, ctx.provider_name
            ) as sub_ctx:
                for rel_cmake in cmake_rels:
                    rel_target = ctx.repo_rel_path(pkg.package_path, rel_cmake)
                    try:
                        cmake_text = ctx.session.read_file(rel_target)
                    except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                        sub_ctx.status = 'failed'
                        raise
                    except UnicodeDecodeError as e:
                        logger.debug(
                            'Skipping non-UTF-8 CMake file "%s" in %s: %s'
                            % (rel_target, ctx.repo.url, e)
                        )
                        failed_cmake += 1
                        continue
                    except Exception as e:
                        logger.warning(
                            'Unable to fetch CMake file "%s" from %s: %s'
                            % (rel_target, ctx.repo.url, e)
                        )
                        failed_cmake += 1
                        continue
                    if cmake_text is None:
                        missing_cmake += 1
                        continue
                    for rel_plugin in discover_cmake_plugin_xml_paths(
                        cmake_text, pkg.package_path, rel_cmake, pkg.name, ctx.blob_path_set
                    ):
                        cmake_discovered.add(rel_plugin)
                detail_parts = [
                    'cmake=%d' % len(cmake_rels),
                    'plugins=%d' % len(cmake_discovered),
                ]
                if missing_cmake:
                    detail_parts.append('missing=%d' % missing_cmake)
                if failed_cmake:
                    detail_parts.append('failed=%d' % failed_cmake)
                sub_ctx.detail = ', '.join(detail_parts)
                if failed_cmake == len(cmake_rels):
                    sub_ctx.status = 'failed'
                elif missing_cmake == len(cmake_rels):
                    sub_ctx.status = 'not_found'

            if cmake_discovered:
                merged = sorted(existing_set | cmake_discovered)
                package_plugin_paths[pkg.package_path] = merged
                for rel_plugin in sorted(cmake_discovered - existing_set):
                    rel_target = ctx.repo_rel_path(pkg.package_path, rel_plugin)
                    if rel_target not in seen_new_targets:
                        seen_new_targets.add(rel_target)
                        newly_discovered_targets.append(rel_target)

        return tuple(newly_discovered_targets)

    def extract_package(self, ctx, pkg, requested_resources, state):
        if 'plugin_definitions' not in requested_resources:
            return {}
        pkg_label = ctx.package_label(pkg)
        plugin_paths = (state or {}).get('plugin_paths', {}).get(pkg.package_path, [])
        if not plugin_paths:
            report_instant_sub_fetch(
                '%s:plugin_definitions' % ctx.label,
                pkg_label,
                ctx.provider_name,
                status='ok',
                detail='count=0',
            )
            return {'plugin_definitions': {}}

        plugin_defs = {}
        failed_count = 0
        missing_count = 0
        with report_sub_fetch(
            '%s:plugin_definitions' % ctx.label, pkg_label, ctx.provider_name
        ) as sub_ctx:
            for rel_plugin in plugin_paths:
                rel_target = ctx.repo_rel_path(pkg.package_path, rel_plugin)
                try:
                    contents = ctx.session.read_file(rel_target)
                except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                    sub_ctx.status = 'failed'
                    raise
                except UnicodeDecodeError as e:
                    logger.debug(
                        'Skipping non-UTF-8 plugin XML "%s" in %s: %s'
                        % (rel_target, ctx.repo.url, e)
                    )
                    plugin_defs[rel_plugin] = None
                    failed_count += 1
                    continue
                except Exception as e:
                    logger.warning(
                        'Unable to fetch plugin XML "%s" from %s: %s'
                        % (rel_target, ctx.repo.url, e)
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
                        % (rel_target, ctx.repo.url, e)
                    )
                    plugin_defs[rel_plugin] = None
                    failed_count += 1
            detail_parts = ['count=%d' % len(plugin_paths)]
            if missing_count:
                detail_parts.append('missing=%d' % missing_count)
            if failed_count:
                detail_parts.append('failed=%d' % failed_count)
            sub_ctx.detail = ', '.join(detail_parts)
            if failed_count == len(plugin_paths):
                sub_ctx.status = 'failed'
            elif missing_count == len(plugin_paths):
                sub_ctx.status = 'not_found'
        return {'plugin_definitions': plugin_defs}

    def sanitize(self, resource_name, value, max_lines=None, existing_truncation=None):
        if value is None:
            return None, None
        if resource_name == 'plugin_definitions' and isinstance(value, dict):
            with trace_operation('sanitize:xml', target=resource_name):
                normalized_items = []
                for k, v in value.items():
                    norm_k = normalize_posix_rel_path(k if isinstance(k, str) else str(k))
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
        return super(PluginResourceScanner, self).sanitize(
            resource_name,
            value,
            max_lines=max_lines,
            existing_truncation=existing_truncation,
        )
