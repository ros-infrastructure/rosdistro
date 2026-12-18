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

"""Core extension-point abstractions for pluggable source-tree resource scanners."""

import posixpath
from typing import Any, Callable, NamedTuple, Optional, Tuple

from rosdistro import logger
from rosdistro.cache_profiler import sanitize_url_for_trace, trace_operation
from rosdistro.fetch_reporter import report_instant_sub_fetch, report_sub_fetch
from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
from rosdistro.manifest_provider.sanitize import truncate_doc_with_metadata
from rosdistro.rate_limiter import HostRateLimitError


VALID_RESOURCE_SCOPES = frozenset(('package', 'repository'))
VALID_VALUE_KINDS = frozenset(('text', 'path_list', 'path_map', 'list', 'mapping', 'any'))


def normalize_posix_rel_path(path):
    """Normalize a relative path to POSIX forward slashes."""
    if isinstance(path, str):
        return path.replace('\\', '/')
    return path


class ResourceSpec(object):
    """Declarative specification for one cacheable source-tree resource.

    Each :class:`SourceResourceScanner` declares one or more ``ResourceSpec``
    objects describing the cache keys it owns, how ``CacheConfig`` configures
    them, how ``SourceRepositoryCache`` normalizes them, and how warm/neighbor
    cache completeness checks validate them.
    """

    __slots__ = (
        'name',
        'scope',
        'value_kind',
        'supports_max_lines',
        'needs_tree',
        'in_default_source',
        'in_extended',
        'always_present',
        'companion_keys',
        'description',
        'json_schema',
    )

    def __init__(
        self,
        name,
        scope='package',
        value_kind='any',
        supports_max_lines=False,
        needs_tree=True,
        in_default_source=False,
        in_extended=True,
        always_present=None,
        companion_keys=(),
        description='',
        json_schema=None,
    ):
        if not isinstance(name, str) or not name:
            raise ValueError('ResourceSpec name must be a non-empty str, got %r' % (name,))
        if scope not in VALID_RESOURCE_SCOPES:
            raise ValueError(
                'ResourceSpec scope must be one of %s, got %r'
                % (sorted(VALID_RESOURCE_SCOPES), scope)
            )
        if value_kind not in VALID_VALUE_KINDS:
            raise ValueError(
                'ResourceSpec value_kind must be one of %s, got %r'
                % (sorted(VALID_VALUE_KINDS), value_kind)
            )
        self.name = name
        self.scope = scope
        self.value_kind = value_kind
        self.supports_max_lines = bool(supports_max_lines)
        self.needs_tree = bool(needs_tree)
        self.in_default_source = bool(in_default_source)
        self.in_extended = bool(in_extended)
        if always_present is None:
            self.always_present = value_kind in ('path_list', 'path_map', 'list', 'mapping')
        else:
            self.always_present = bool(always_present)
        self.companion_keys = tuple(companion_keys)
        self.description = str(description or '')
        self.json_schema = json_schema

    @property
    def is_path_list(self):
        return self.value_kind == 'path_list'

    @property
    def is_path_map(self):
        return self.value_kind == 'path_map'

    def expected_python_type(self):
        """Return the expected container type for completeness validation, or ``None``."""
        if self.value_kind in ('path_list', 'list'):
            return list
        if self.value_kind in ('path_map', 'mapping'):
            return dict
        return None

    def is_entry_complete(self, container):
        """Return True if *container* satisfies cache completeness requirements for this resource."""
        if not self.always_present:
            return True
        if self.name not in container:
            return False
        expected = self.expected_python_type()
        if expected is not None and not isinstance(container[self.name], expected):
            return False
        return True

    def __repr__(self):
        return (
            'ResourceSpec(name=%r, scope=%r, value_kind=%r, supports_max_lines=%r, '
            'needs_tree=%r, in_default_source=%r, in_extended=%r)'
            % (
                self.name,
                self.scope,
                self.value_kind,
                self.supports_max_lines,
                self.needs_tree,
                self.in_default_source,
                self.in_extended,
            )
        )


class ScannedPackage(NamedTuple):
    """Discovered top-level ROS package inside a source repository tree."""

    name: str
    package_path: str
    package_xml: str
    owned_files: Tuple[str, ...]


class ScanPlan(NamedTuple):
    """Output of ``SourceResourceScanner.plan()`` for one repository tree scan."""

    prefetch_paths: Tuple[str, ...] = ()
    state: Any = None


class TreeScanContext(object):
    """Read-only context for a single source repository tree scan."""

    __slots__ = (
        'repo',
        'label',
        'provider_name',
        'session',
        'blob_paths',
        'blob_path_set',
        'root_files',
        'package_xml_paths',
        'owned_files',
        'packages',
    )

    def __init__(
        self,
        repo,
        label,
        provider_name,
        session,
        blob_paths,
        blob_path_set,
        root_files,
        package_xml_paths,
        owned_files,
        packages=(),
    ):
        self.repo = repo
        self.label = label
        self.provider_name = provider_name
        self.session = session
        self.blob_paths = tuple(blob_paths)
        self.blob_path_set = frozenset(blob_path_set)
        self.root_files = frozenset(root_files)
        self.package_xml_paths = tuple(package_xml_paths)
        self.owned_files = {
            pkg_dir: tuple(paths) for pkg_dir, paths in owned_files.items()
        }
        self.packages = tuple(packages)

    def with_packages(self, packages):
        """Return a shallow copy of this context with *packages* populated."""
        return TreeScanContext(
            repo=self.repo,
            label=self.label,
            provider_name=self.provider_name,
            session=self.session,
            blob_paths=self.blob_paths,
            blob_path_set=self.blob_path_set,
            root_files=self.root_files,
            package_xml_paths=self.package_xml_paths,
            owned_files=self.owned_files,
            packages=packages,
        )

    @staticmethod
    def repo_rel_path(package_path, rel_path):
        """Join *package_path* and *rel_path* into a normalized repository-relative POSIX path."""
        pkg_prefix = (package_path or '').replace('\\', '/').strip('/')
        norm_rel = (rel_path or '').replace('\\', '/').strip('/')
        if pkg_prefix and norm_rel:
            return posixpath.join(pkg_prefix, norm_rel)
        return norm_rel or pkg_prefix

    def package_label(self, pkg):
        """Return the standardized fetch-reporter target label ``<repo>/<pkg>``."""
        return '%s/%s' % (self.repo.name, pkg.name)


class SourceResourceScanner(object):
    """Extension-point base class defining how to search a source tree and record cache values.

    A single scanner class may own one or more cohesive resources declared via
    :attr:`resources`. Scanner instances are shared across concurrent worker
    threads and MUST NOT store per-repository mutable state on ``self``; pass
    per-scan state via :class:`ScanPlan` from :meth:`plan` into :meth:`prepare`
    and :meth:`extract_package` / :meth:`extract_repository`.
    """

    name = None
    priority = 0
    resources = ()

    def get_resources(self):
        """Return the tuple of :class:`ResourceSpec` objects owned by this scanner."""
        return tuple(self.resources)

    def get_resource_spec(self, resource_name):
        """Return the :class:`ResourceSpec` matching *resource_name*, or ``None``."""
        for spec in self.get_resources():
            if spec.name == resource_name:
                return spec
        return None

    def plan(self, ctx, requested_resources):
        """Pure in-memory inspection of *ctx* before network file reads.

        Returns a :class:`ScanPlan` with any repository-relative paths to batch
        prefetch in Wave 1 and opaque per-scan ``state``.
        """
        return ScanPlan()

    def prepare(self, ctx, requested_resources, state):
        """Optional multi-stage discovery hook executed after Wave-1 prefetch.

        Scanners that discover additional files only after reading Wave-1 files
        override this method, mutate *state* in place as needed, and return any
        newly discovered repository-relative paths to prefetch in the next wave.
        """
        return ()

    def extract_package(self, ctx, pkg, requested_resources, state):
        """Extract requested package-scope resources for *pkg*.

        Returns a dict mapping resource names to extracted values. Omit keys for
        optional resources that are not present in the package.
        """
        return {}

    def extract_repository(self, ctx, requested_resources, state):
        """Extract requested repository-scope metadata resources for the repository.

        Returns a dict mapping metadata keys (including any declared companion
        keys) to extracted values.
        """
        return {}

    def sanitize(self, resource_name, value, max_lines=None, existing_truncation=None):
        """Sanitize and normalize a raw value before storing it in the cache.

        Returns ``(sanitized_value, truncation_entry)`` where ``truncation_entry``
        is ``{'kept_lines': int, 'total_lines': int}`` or ``None``.
        """
        if value is None:
            return None, None
        spec = self.get_resource_spec(resource_name)
        if spec is not None:
            if spec.value_kind == 'path_list' and isinstance(value, (list, tuple)):
                return [normalize_posix_rel_path(p) for p in value], None
            if spec.value_kind == 'path_map' and isinstance(value, dict):
                normalized_items = [
                    (normalize_posix_rel_path(k if isinstance(k, str) else str(k)), v)
                    for k, v in value.items()
                ]
                normalized_items.sort(key=lambda kv: kv[0])
                return dict(normalized_items), None
            if spec.supports_max_lines and isinstance(value, str):
                trace_target = (
                    'metadata:%s' % resource_name
                    if spec.scope == 'repository'
                    else resource_name
                )
                with trace_operation('sanitize:docs', target=trace_target):
                    return truncate_doc_with_metadata(
                        value,
                        max_length=max_lines,
                        existing_truncation=existing_truncation,
                    )
        if isinstance(value, list):
            return list(value), None
        if isinstance(value, dict):
            return dict(value), None
        return value, None


class ExactPackageFileScanner(SourceResourceScanner):
    """Scanner for direct package-relative files (e.g. ``README.md``, ``CHANGELOG.rst``, ``LICENSE``).

    Also serves as the default engine/cache fallback for arbitrary unregistered
    package filepaths configured in ``source_package_resources``.
    """

    name = 'exact_package_file'

    def extract_package(self, ctx, pkg, requested_resources, state):
        extracted = {}
        pkg_label = ctx.package_label(pkg)
        for filepath in requested_resources:
            rel_target = ctx.repo_rel_path(pkg.package_path, filepath)
            if rel_target not in ctx.blob_path_set:
                report_instant_sub_fetch(
                    '%s:%s' % (ctx.label, filepath),
                    pkg_label,
                    ctx.provider_name,
                    status='not_found',
                    detail='not_in_tree',
                )
                continue
            with report_sub_fetch('%s:%s' % (ctx.label, filepath), pkg_label, ctx.provider_name) as sub_ctx:
                try:
                    contents = ctx.session.read_file(rel_target)
                except (HostRateLimitError, PermanentManifestError, SkipManifestProvider):
                    sub_ctx.status = 'failed'
                    raise
                except UnicodeDecodeError as e:
                    logger.debug(
                        'Skipping non-UTF-8 %s "%s" in %s: %s'
                        % (filepath, rel_target, sanitize_url_for_trace(ctx.repo.url), e)
                    )
                    sub_ctx.status = 'failed'
                    continue
                except Exception as e:
                    sub_ctx.status = 'failed'
                    raise RuntimeError(
                        'Unable to fetch %s from %s: %s'
                        % (filepath, sanitize_url_for_trace(ctx.repo.url), e)
                    ) from e
                if contents is None:
                    sub_ctx.status = 'not_found'
                    continue
            extracted[filepath] = contents
        return extracted

    def sanitize(self, resource_name, value, max_lines=None, existing_truncation=None):
        if value is None:
            return None, None
        if isinstance(value, str):
            with trace_operation('sanitize:docs', target=resource_name):
                return truncate_doc_with_metadata(
                    value,
                    max_length=max_lines,
                    existing_truncation=existing_truncation,
                )
        if isinstance(value, list):
            return list(value), None
        if isinstance(value, dict):
            return dict(value), None
        return value, None


class PatternGroup(NamedTuple):
    """Declarative file-matching group for :class:`PatternPackageResourceScanner`."""

    matcher: Callable[[str], bool]
    list_resource: Optional[str] = None
    content_resource: Optional[str] = None
    file_label: str = 'resource file'
    record_none_on_error: bool = True
    transform: Optional[Callable[[str, str], Any]] = None
    omit_none_transformed: bool = False
    report_parsed_count: bool = False


class PatternPackageResourceScanner(SourceResourceScanner):
    """Reusable scanner base class for pattern-matched package files.

    Subclasses define :attr:`resources` and :attr:`pattern_groups` (a tuple of
    :class:`PatternGroup` instances) to get:

    - Single-pass matching over each package's ``owned_files``
    - Automatic Wave-1 batch prefetching whenever any ``content_resource`` is requested
    - Standardized ``report_instant_sub_fetch`` / ``report_sub_fetch`` telemetry
    - Consistent propagation of ``HostRateLimitError``, ``PermanentManifestError``,
      and ``SkipManifestProvider``
    """

    pattern_groups = ()

    def _match_groups_for_package(self, owned_files, active_groups):
        per_group = {idx: [] for idx in range(len(active_groups))}
        for rel_path in owned_files:
            for idx, group in enumerate(active_groups):
                if group.matcher(rel_path):
                    per_group[idx].append(rel_path)
        return {idx: sorted(set(paths)) for idx, paths in per_group.items()}

    def plan(self, ctx, requested_resources):
        requested_set = set(requested_resources)
        active_groups = [
            group for group in self.pattern_groups
            if (group.list_resource and group.list_resource in requested_set)
            or (group.content_resource and group.content_resource in requested_set)
        ]
        if not active_groups:
            return ScanPlan(prefetch_paths=(), state={'matches': {}, 'active_groups': ()})

        matches_by_pkg = {}
        prefetch_paths = []
        seen_prefetch = set()
        for pkg in ctx.packages:
            pkg_matches = self._match_groups_for_package(pkg.owned_files, active_groups)
            matches_by_pkg[pkg.package_path] = pkg_matches
            for idx, group in enumerate(active_groups):
                if group.content_resource and group.content_resource in requested_set:
                    for rel_path in pkg_matches[idx]:
                        repo_rel = ctx.repo_rel_path(pkg.package_path, rel_path)
                        if repo_rel not in seen_prefetch:
                            seen_prefetch.add(repo_rel)
                            prefetch_paths.append(repo_rel)

        return ScanPlan(
            prefetch_paths=tuple(prefetch_paths),
            state={'matches': matches_by_pkg, 'active_groups': tuple(active_groups)},
        )

    def extract_package(self, ctx, pkg, requested_resources, state):
        extracted = {}
        if not state:
            return extracted
        active_groups = state.get('active_groups', ())
        pkg_matches = state.get('matches', {}).get(pkg.package_path, {})
        pkg_label = ctx.package_label(pkg)

        group_by_list = {
            group.list_resource: (idx, group)
            for idx, group in enumerate(active_groups)
            if group.list_resource
        }
        group_by_content = {
            group.content_resource: (idx, group)
            for idx, group in enumerate(active_groups)
            if group.content_resource
        }

        for resource_name in requested_resources:
            if resource_name in group_by_list:
                idx, _ = group_by_list[resource_name]
                assets = list(pkg_matches.get(idx, ()))
                extracted[resource_name] = assets
                report_instant_sub_fetch(
                    '%s:%s' % (ctx.label, resource_name),
                    pkg_label,
                    ctx.provider_name,
                    status='ok',
                    detail='count=%d' % len(assets),
                )
                continue

            if resource_name in group_by_content:
                idx, group = group_by_content[resource_name]
                assets = pkg_matches.get(idx, ())
                if not assets:
                    extracted[resource_name] = {}
                    report_instant_sub_fetch(
                        '%s:%s' % (ctx.label, resource_name),
                        pkg_label,
                        ctx.provider_name,
                        status='ok',
                        detail='count=0',
                    )
                    continue

                values = {}
                failed_count = 0
                missing_count = 0
                with report_sub_fetch(
                    '%s:%s' % (ctx.label, resource_name),
                    pkg_label,
                    ctx.provider_name,
                ) as sub_ctx:
                    for rel_asset in assets:
                        rel_target = ctx.repo_rel_path(pkg.package_path, rel_asset)
                        try:
                            contents = ctx.session.read_file(rel_target)
                        except UnicodeDecodeError as e:
                            logger.debug(
                                'Skipping non-UTF-8 %s "%s" in %s: %s'
                                % (group.file_label, rel_target, sanitize_url_for_trace(ctx.repo.url), e)
                            )
                            if group.record_none_on_error:
                                values[rel_asset] = None
                            failed_count += 1
                            continue
                        except Exception:
                            sub_ctx.status = 'failed'
                            raise

                        if contents is None:
                            if group.record_none_on_error:
                                values[rel_asset] = None
                            missing_count += 1
                            continue

                        if group.transform is not None:
                            try:
                                transformed = group.transform(rel_asset, contents)
                            except Exception as e:
                                logger.warning(
                                    'Unable to parse %s "%s" in %s: %s'
                                    % (group.file_label, rel_target, sanitize_url_for_trace(ctx.repo.url), e)
                                )
                                if group.record_none_on_error and not group.omit_none_transformed:
                                    values[rel_asset] = None
                                failed_count += 1
                                continue
                            if transformed is None and group.omit_none_transformed:
                                logger.debug(
                                    'Omitting unparseable %s "%s" in %s'
                                    % (group.file_label, rel_target, sanitize_url_for_trace(ctx.repo.url))
                                )
                                failed_count += 1
                                continue
                            values[rel_asset] = transformed
                        else:
                            values[rel_asset] = contents

                    detail_parts = ['count=%d' % len(assets)]
                    if group.report_parsed_count and len(values) != len(assets):
                        detail_parts.append('parsed=%d' % len(values))
                    if missing_count:
                        detail_parts.append('missing=%d' % missing_count)
                    if failed_count:
                        detail_parts.append('failed=%d' % failed_count)
                    sub_ctx.detail = ', '.join(detail_parts)
                    if failed_count == len(assets):
                        sub_ctx.status = 'failed'
                    elif missing_count == len(assets):
                        sub_ctx.status = 'not_found'
                extracted[resource_name] = values

        return extracted
