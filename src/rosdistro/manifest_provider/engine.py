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
from typing import Any, Dict, FrozenSet, NamedTuple, Optional, Tuple
from xml.parsers import expat

from catkin_pkg.package import InvalidPackage, parse_package_string

from rosdistro.fetch_reporter import report_sub_fetch
from rosdistro.manifest_provider import (
    PermanentManifestError,
    SkipManifestProvider,
    is_permanent_network_error,
)
from rosdistro.manifest_provider.sanitize import parse_xml_safe
from rosdistro.manifest_provider.tree import partition_package_tree
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.resource_scanners import (
    FALLBACK_PACKAGE_FILE_SCANNER,
    ScannedPackage,
    TreeScanContext,
    get_resource_registry,
)
from rosdistro.source_repository_cache import SourceRepositoryCache


_MAX_PREPARE_ROUNDS = 4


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
    def for_source(cls, repo, filepaths=None, metadata=None, registry=None):
        """Build a tree-strategy query profile for a source or doc repository."""
        if filepaths is None:
            reg = registry if registry is not None else get_resource_registry()
            resolved_filepaths = tuple(reg.default_source_filepaths())
        else:
            resolved_filepaths = tuple(filepaths)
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
        return get_resource_registry().needs_tree(self.filepaths, self.metadata)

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
                raise KeyError(
                    'Package name required when result contains %d packages' % len(self.packages)
                )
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


def _group_scanners(resource_names, lookup_fn, fallback_scanner=None):
    """Group *resource_names* by their owning scanner while preserving request order."""
    groups = []
    idx_by_scanner_id = {}
    for res_name in resource_names:
        handler = lookup_fn(res_name)
        if handler is not None:
            scanner = handler[0]
        elif fallback_scanner is not None:
            scanner = fallback_scanner
        else:
            continue
        sid = id(scanner)
        if sid not in idx_by_scanner_id:
            idx_by_scanner_id[sid] = len(groups)
            groups.append((scanner, []))
        keys = groups[idx_by_scanner_id[sid]][1]
        if res_name not in keys:
            keys.append(res_name)
    return [(scanner, tuple(keys)) for scanner, keys in groups]


def _run_plan_and_prepare(session, ctx, scanner_groups):
    """Run ``plan()`` + Wave-1 prefetch and multi-round ``prepare()`` + prefetch across scanners."""
    plans = []
    all_prefetched = set()
    wave1_targets = []
    for scanner, req_keys in scanner_groups:
        plan = scanner.plan(ctx, req_keys)
        plans.append((scanner, req_keys, plan))
        for p in plan.prefetch_paths:
            norm = p.replace('\\', '/').strip('/')
            if norm and norm not in all_prefetched:
                all_prefetched.add(norm)
                wave1_targets.append(norm)
    if wave1_targets:
        session.prefetch_files(wave1_targets)

    for _ in range(_MAX_PREPARE_ROUNDS):
        next_targets = []
        for scanner, req_keys, plan in plans:
            extra_paths = scanner.prepare(ctx, req_keys, plan.state) or ()
            for p in extra_paths:
                norm = p.replace('\\', '/').strip('/')
                if norm and norm not in all_prefetched:
                    all_prefetched.add(norm)
                    next_targets.append(norm)
        if not next_targets:
            break
        session.prefetch_files(next_targets)

    return plans


def _execute_tree_query(provider, session, query, registry=None):
    repo = query.repo
    label = query.label
    reg = registry if registry is not None else get_resource_registry()

    with report_sub_fetch('%s:repo_tree' % label, repo.name, provider.name) as sub_ctx:
        try:
            blob_paths = session.list_files()
        except SkipManifestProvider:
            sub_ctx.status = 'skip'
            raise
        except PermanentManifestError:
            sub_ctx.status = 'failed'
            raise
        except Exception as e:
            sub_ctx.status = 'failed'
            if provider.is_permanent_error(e, repo):
                raise PermanentManifestError(
                    str(e), repo_level=is_permanent_network_error(e)
                ) from e
            raise

    blob_path_set = {p.replace('\\', '/').strip('/') for p in blob_paths if p and p.strip('/')}
    with report_sub_fetch('%s:partition_tree' % label, repo.name, provider.name):
        package_xml_paths, root_files, owned_files = partition_package_tree(blob_paths)

    ctx = TreeScanContext(
        repo=repo,
        label=label,
        provider_name=provider.name,
        session=session,
        blob_paths=blob_paths,
        blob_path_set=blob_path_set,
        root_files=root_files,
        package_xml_paths=package_xml_paths,
        owned_files=owned_files,
    )

    metadata = {}
    if query.has_metadata_request:
        repo_specs = reg.repository_specs()
        repo_scanner_keys = {spec.name for spec in repo_specs}
        non_scanner_keys = (
            None
            if query.metadata is None
            else tuple(k for k in query.metadata if k not in repo_scanner_keys)
        )
        if non_scanner_keys is None or len(non_scanner_keys) > 0:
            fetched_meta = session.fetch_metadata(non_scanner_keys) or {}
            for meta_key, meta_val in fetched_meta.items():
                if query.wants_metadata(meta_key):
                    metadata[meta_key] = meta_val

        requested_repo_keys = [
            spec.name for spec in repo_specs
            if query.wants_metadata(spec.name)
        ] if query.metadata is None else [
            k for k in query.metadata if k in repo_scanner_keys and query.wants_metadata(k)
        ]
        repo_groups = _group_scanners(requested_repo_keys, reg.get_repository_resource)
        if repo_groups:
            repo_plans = _run_plan_and_prepare(session, ctx, repo_groups)
            for scanner, req_keys, plan in repo_plans:
                extracted_meta = scanner.extract_repository(ctx, req_keys, plan.state) or {}
                metadata.update(extracted_meta)

    scanned_packages = []
    for package_path in package_xml_paths:
        xml_rel = posixpath.join(package_path, 'package.xml') if package_path else 'package.xml'
        pkg_target = '%s/%s' % (repo.name, package_path) if package_path else repo.name
        with report_sub_fetch('%s:package.xml' % label, pkg_target, provider.name) as sub_ctx:
            try:
                package_xml = session.read_file(xml_rel)
            except HostRateLimitError:
                sub_ctx.status = 'failed'
                raise
            except Exception as e:
                sub_ctx.status = 'failed'
                raise RuntimeError('Unable to fetch package.xml from %s: %s' % (repo.url, e)) from e
            if package_xml is None:
                sub_ctx.status = 'failed'
                raise RuntimeError('Unable to find package.xml at "%s" in %s' % (xml_rel, repo.url))
            try:
                parse_xml_safe(package_xml)
                name = parse_package_string(package_xml).name
            except (InvalidPackage, expat.ExpatError, ValueError) as e:
                sub_ctx.status = 'failed'
                raise PermanentManifestError(
                    'Unable to parse package.xml file found in %s' % repo.url
                ) from e
            sub_ctx.target = '%s/%s' % (repo.name, name)
        scanned_packages.append(
            ScannedPackage(
                name=name,
                package_path=package_path,
                package_xml=package_xml,
                owned_files=tuple(owned_files.get(package_path, ())),
            )
        )

    ctx = ctx.with_packages(scanned_packages)
    requested_pkg_resources = [fp for fp in query.filepaths if fp != 'package.xml']
    pkg_groups = _group_scanners(
        requested_pkg_resources,
        reg.get_package_resource,
        fallback_scanner=FALLBACK_PACKAGE_FILE_SCANNER,
    )
    pkg_plans = _run_plan_and_prepare(session, ctx, pkg_groups) if (scanned_packages and pkg_groups) else []

    packages = {}
    for pkg in scanned_packages:
        pkg_files = {'package.xml': pkg.package_xml}
        for scanner, req_keys, plan in pkg_plans:
            extracted = scanner.extract_package(ctx, pkg, req_keys, plan.state) or {}
            pkg_files.update(extracted)
        packages[pkg.name] = PackageManifest(
            name=pkg.name, package_path=pkg.package_path, files=pkg_files
        )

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
    for idx, filepath in enumerate(ordered_filepaths):
        rel_path = posixpath.join(query.subpath, filepath) if query.subpath else filepath
        is_required = filepath in required
        try:
            contents = session.read_file(rel_path)
        except PermanentManifestError as e:
            if is_required:
                raise
            if getattr(e, 'repo_level', False):
                if not pkg_files:
                    raise
                for rem_fp in ordered_filepaths[idx:]:
                    errors[rem_fp] = e
                break
            errors[filepath] = e
            continue
        except Exception as e:
            is_perm = provider.is_permanent_error(e, repo)
            repo_level = is_perm and is_permanent_network_error(e)
            classified = (
                PermanentManifestError(
                    'Failed to fetch "%s" from "%s": %s' % (rel_path, repo.url, e),
                    repo_level=repo_level,
                )
                if is_perm
                else e
            )
            if is_required:
                if classified is not e:
                    raise classified from e
                raise
            if repo_level:
                if not pkg_files:
                    raise classified from e
                for rem_fp in ordered_filepaths[idx:]:
                    errors[rem_fp] = classified
                break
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


def execute_query(provider, query, registry=None):
    """Execute *query* against *provider* and return a ``ManifestResult``."""
    provider.accepts(query.repo)
    with provider.open(query) as session:
        if query.discover:
            return _execute_tree_query(provider, session, query, registry=registry)
        return _execute_direct_query(provider, session, query)


def fetch_release_file(provider, repo, pkg_name, filepath='package.xml'):
    """Legacy-compatible helper fetching one release file through *provider*."""
    provider.accepts(repo)
    query = ManifestQuery.for_release(repo, pkg_name, filepaths=(filepath,))
    result = execute_query(provider, query)
    return result.file(filepath, pkg_name=pkg_name)


def fetch_source_cache(provider, repo, filepaths=None, metadata=None, registry=None):
    """Legacy-compatible helper fetching a ``SourceRepositoryCache`` through *provider*."""
    provider.accepts(repo)
    query = ManifestQuery.for_source(repo, filepaths=filepaths, metadata=metadata, registry=registry)
    result = execute_query(provider, query, registry=registry)
    return result.to_source_repository_cache()
