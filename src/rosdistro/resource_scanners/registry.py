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

"""Entry-point discovery and registry for pluggable source-tree resource scanners."""

from contextlib import contextmanager
import copy
import json
import pkgutil
import threading

from rosdistro import logger
from rosdistro.resource_scanners.base import (
    ExactPackageFileScanner,
    ResourceSpec,
    SourceResourceScanner,
)


RESOURCE_SCANNER_ENTRY_POINT_GROUP = 'rosdistro.resource_scanners'

# Provider/API-level repository metadata keys (fetched via session.fetch_metadata,
# not scanned from repository source trees).
PROVIDER_REPO_METADATA = (
    'stars',
    'description',
    'tags',
    'last_commit_time',
)

FALLBACK_PACKAGE_FILE_SCANNER = ExactPackageFileScanner()


def _iter_entry_points(group):
    """Return deduplicated entry points registered for *group* (Python 3.9+)."""
    from importlib import metadata as importlib_metadata

    eps = importlib_metadata.entry_points()
    selected = eps.select(group=group) if hasattr(eps, 'select') else eps.get(group, ())
    by_key = {}
    for ep in sorted(selected, key=lambda ep: (getattr(ep, 'name', ''), getattr(ep, 'value', ''))):
        by_key.setdefault((getattr(ep, 'name', ''), getattr(ep, 'value', '')), ep)
    return list(by_key.values())


def _builtin_scanner_specs():
    """Return canonical ``(entry_point_name, scanner_cls)`` pairs for built-in scanners."""
    from rosdistro.resource_scanners.interfaces import InterfaceResourceScanner
    from rosdistro.resource_scanners.launch import LaunchResourceScanner
    from rosdistro.resource_scanners.package_docs import PackageDocResourceScanner
    from rosdistro.resource_scanners.plugins import PluginResourceScanner
    from rosdistro.resource_scanners.repo_docs import RepoDocResourceScanner

    return (
        ('package_docs', PackageDocResourceScanner),
        ('launch', LaunchResourceScanner),
        ('interfaces', InterfaceResourceScanner),
        ('plugins', PluginResourceScanner),
        ('repo_docs', RepoDocResourceScanner),
    )


def _instantiate_entry_point_target(target, ep_name):
    """Instantiate an entry point target (subclass, instance, or zero-arg factory)."""
    if isinstance(target, SourceResourceScanner):
        instances = [target]
    elif isinstance(target, type) and issubclass(target, SourceResourceScanner):
        instances = [target()]
    elif callable(target):
        produced = target()
        if isinstance(produced, SourceResourceScanner):
            instances = [produced]
        elif isinstance(produced, (list, tuple)):
            instances = list(produced)
        else:
            raise TypeError(
                'Resource scanner entry point "%s" factory returned %r; expected '
                'SourceResourceScanner or sequence of SourceResourceScanner'
                % (ep_name, type(produced).__name__)
            )
    else:
        raise TypeError(
            'Resource scanner entry point "%s" resolved to %r; expected '
            'SourceResourceScanner subclass, instance, or factory'
            % (ep_name, type(target).__name__)
        )

    for inst in instances:
        if not isinstance(inst, SourceResourceScanner):
            raise TypeError(
                'Resource scanner entry point "%s" produced non-scanner object %r'
                % (ep_name, type(inst).__name__)
            )
    return instances


def discover_resource_scanners(
    group=RESOURCE_SCANNER_ENTRY_POINT_GROUP,
    include_builtins=True,
    strict=False,
):
    """Discover registered :class:`SourceResourceScanner` extensions from entry points.

    When running uninstalled (for example via ``PYTHONPATH=src`` without
    ``.dist-info``/``.egg-info`` metadata), built-in scanners not found in
    entry points are automatically included when *include_builtins* is True.

    Returns a list of ``(ep_name, is_builtin_fallback, scanner)`` tuples.
    """
    discovered = []
    seen_ep_keys = set()
    for ep in _iter_entry_points(group):
        ep_name = getattr(ep, 'name', str(ep))
        ep_val = getattr(ep, 'value', None)
        if ep_val is not None:
            ep_key = (ep_name, ep_val)
            if ep_key in seen_ep_keys:
                continue
            seen_ep_keys.add(ep_key)
        try:
            target = ep.load()
            instances = _instantiate_entry_point_target(target, ep_name)
        except Exception as e:
            if strict:
                raise
            logger.warning(
                'Failed to load resource scanner entry point "%s" from group "%s": %s'
                % (ep_name, group, e)
            )
            continue
        for inst in instances:
            discovered.append((ep_name, False, inst))

    if include_builtins:
        # Preserve canonical built-in ordering for fallback entries and place
        # built-ins before extra third-party entry points so default ordering
        # stays deterministic across installed and uninstalled environments.
        builtin_specs = _builtin_scanner_specs()
        builtin_by_cls = {bcls: bname for bname, bcls in builtin_specs}
        loaded_builtins = {}
        extra = []
        for item in discovered:
            inst_cls = type(item[2])
            if inst_cls in builtin_by_cls:
                loaded_builtins.setdefault(inst_cls, item)
            else:
                extra.append(item)
        ordered = [
            loaded_builtins.get(bcls, (bname, True, bcls()))
            for bname, bcls in builtin_specs
        ]
        ordered.extend(extra)
        return ordered

    return discovered


class ResourceRegistry(object):
    """Indexed collection of active :class:`SourceResourceScanner` instances."""

    def __init__(self, scanners=None):
        """Construct a registry from an iterable of scanners or discovery tuples.

        Each item in *scanners* may be either a :class:`SourceResourceScanner`
        instance or a ``(ep_name, is_builtin_fallback, scanner)`` tuple as
        returned by :func:`discover_resource_scanners`.
        """
        self._scanners = []
        self._package_handlers = {}      # name -> (scanner, spec, is_fallback)
        self._repository_handlers = {}   # name -> (scanner, spec, is_fallback)
        self._package_order = []
        self._repository_order = []

        for item in (scanners or ()):
            if isinstance(item, tuple) and len(item) == 3:
                ep_name, is_fallback, scanner = item
            else:
                ep_name = getattr(item, 'name', None) or type(item).__name__
                is_fallback = False
                scanner = item
            if not isinstance(scanner, SourceResourceScanner):
                raise TypeError(
                    'Expected SourceResourceScanner instance, got %r' % (type(scanner).__name__,)
                )
            self._register(ep_name, is_fallback, scanner)

        self._rebuild_caches()

    def _register(self, ep_name, is_fallback, scanner):
        specs = scanner.get_resources()
        sig = (type(scanner), tuple((s.scope, s.name) for s in specs if isinstance(s, ResourceSpec)))
        if len(sig[1]) == len(specs) and any(
            (type(e), tuple((s.scope, s.name) for s in e.get_resources())) == sig
            for e in self._scanners
        ):
            return
        self._scanners.append(scanner)
        for spec in specs:
            if not isinstance(spec, ResourceSpec):
                raise TypeError(
                    'Scanner "%s" returned non-ResourceSpec entry %r' % (ep_name, spec)
                )
            handlers = (
                self._package_handlers if spec.scope == 'package' else self._repository_handlers
            )
            order = self._package_order if spec.scope == 'package' else self._repository_order
            if spec.name not in handlers:
                handlers[spec.name] = (scanner, spec, is_fallback)
                order.append(spec.name)
                continue

            prev_scanner, _, prev_fallback = handlers[spec.name]
            new_prio = getattr(scanner, 'priority', 0)
            prev_prio = getattr(prev_scanner, 'priority', 0)
            if new_prio > prev_prio or (new_prio == prev_prio and prev_fallback and not is_fallback):
                handlers[spec.name] = (scanner, spec, is_fallback)
            elif new_prio == prev_prio:
                logger.warning(
                    'Duplicate %s resource "%s" declared by scanner "%s"; keeping existing handler "%s"'
                    % (
                        spec.scope,
                        spec.name,
                        ep_name,
                        getattr(prev_scanner, 'name', None) or type(prev_scanner).__name__,
                    )
                )

    def _rebuild_caches(self):
        self._package_specs = tuple(
            self._package_handlers[name][1] for name in self._package_order
        )
        self._repository_specs = tuple(
            self._repository_handlers[name][1] for name in self._repository_order
        )
        self._path_list_keys = frozenset(
            spec.name for spec in self._package_specs if spec.value_kind == 'path_list'
        )
        self._path_map_keys = frozenset(
            spec.name for spec in self._package_specs if spec.value_kind == 'path_map'
        )
        self._package_no_max_lines = frozenset(
            ('package.xml',) + tuple(
                spec.name for spec in self._package_specs if not spec.supports_max_lines
            )
        )
        self._default_source_filepaths = tuple(
            spec.name for spec in self._package_specs if spec.in_default_source
        )
        self._default_source_package_resources = ('package.xml',) + tuple(
            spec.name for spec in self._package_specs
        )
        self._extended_source_package_resources = ('package.xml',) + tuple(
            spec.name for spec in self._package_specs if spec.in_extended
        )
        self._default_repo_metadata = PROVIDER_REPO_METADATA + tuple(
            spec.name for spec in self._repository_specs
        )
        self._extended_repo_metadata = PROVIDER_REPO_METADATA + tuple(
            spec.name for spec in self._repository_specs if spec.in_extended
        )
        self._doc_metadata_keys = tuple(
            spec.name for spec in self._repository_specs if spec.supports_max_lines
        )
        self._doc_metadata_key_set = frozenset(self._doc_metadata_keys)
        self._companion_to_primary = {}
        self._primary_to_companions = {}
        for spec in self._repository_specs:
            if spec.companion_keys:
                self._primary_to_companions[spec.name] = spec.companion_keys
                for comp_key in spec.companion_keys:
                    self._companion_to_primary[comp_key] = spec.name
        self._companion_metadata_keys = tuple(self._companion_to_primary.keys())
        self._companion_metadata_key_set = frozenset(self._companion_metadata_keys)

    @classmethod
    def from_entry_points(
        cls,
        group=RESOURCE_SCANNER_ENTRY_POINT_GROUP,
        include_builtins=True,
        strict=False,
    ):
        return cls(
            discover_resource_scanners(
                group=group,
                include_builtins=include_builtins,
                strict=strict,
            )
        )

    @property
    def scanners(self):
        return tuple(self._scanners)

    def package_specs(self):
        return self._package_specs

    def repository_specs(self):
        return self._repository_specs

    def get_package_resource(self, name):
        """Return ``(scanner, spec)`` for package resource *name*, or ``None``."""
        entry = self._package_handlers.get(name)
        return (entry[0], entry[1]) if entry is not None else None

    def get_repository_resource(self, name):
        """Return ``(scanner, spec)`` for repository metadata resource *name*, or ``None``."""
        entry = self._repository_handlers.get(name)
        return (entry[0], entry[1]) if entry is not None else None

    def default_source_filepaths(self):
        return self._default_source_filepaths

    def default_source_package_resources(self):
        return self._default_source_package_resources

    def extended_source_package_resources(self):
        return self._extended_source_package_resources

    def default_repo_metadata(self):
        return self._default_repo_metadata

    def extended_repo_metadata(self):
        return self._extended_repo_metadata

    def path_list_resources(self):
        return self._path_list_keys

    def path_map_resources(self):
        return self._path_map_keys

    def no_max_lines_resources(self):
        return self._package_no_max_lines

    def is_package_resource_registered(self, name):
        """Return True if *name* is ``package.xml`` or owned by a registered package scanner."""
        return name == 'package.xml' or name in self._package_handlers

    def resource_supports_max_lines(self, name, default_for_unregistered=True):
        """Return whether package resource *name* supports ``max_lines`` truncation.

        Unregistered names (such as custom exact filepaths or third-party scanner
        resources when their plugin is not installed) return *default_for_unregistered*.
        """
        if name == 'package.xml':
            return False
        entry = self._package_handlers.get(name)
        if entry is not None:
            return entry[1].supports_max_lines
        return default_for_unregistered

    def metadata_supports_max_lines(self, key):
        """Return True if repository metadata *key* supports ``max_lines`` truncation."""
        clean_key = key[1:] if key.startswith('_') else key
        return clean_key in self._doc_metadata_key_set

    def doc_metadata_keys(self):
        return self._doc_metadata_keys

    def companion_to_primary_metadata_key(self, key):
        """Map a companion metadata key (e.g. ``readme_filename``) to its primary key (``readme``)."""
        return self._companion_to_primary.get(key, key)

    def companion_metadata_keys(self):
        return self._companion_metadata_keys

    def is_companion_metadata_key(self, key):
        return key in self._companion_metadata_key_set

    def primary_to_companion_metadata_keys(self, key):
        return self._primary_to_companions.get(key, ())

    def needs_tree(self, filepaths, metadata):
        """Return True if fetching *filepaths* or *metadata* requires a repository tree listing."""
        for fp in (filepaths or ()):
            entry = self._package_handlers.get(fp)
            if entry is not None and entry[1].needs_tree:
                return True
        if metadata is None:
            return any(spec.needs_tree for spec in self._repository_specs)
        for meta_key in metadata:
            entry = self._repository_handlers.get(meta_key)
            if entry is not None and entry[1].needs_tree:
                return True
        return False

    def is_source_entry_complete(self, repo_cache, target_config):
        """Return True if every package in *repo_cache* satisfies enabled resource completeness."""
        enabled_resources = target_config.enabled_source_resources()
        required_specs = []
        for res_name in enabled_resources:
            entry = self._package_handlers.get(res_name)
            if entry is not None and entry[1].always_present:
                required_specs.append(entry[1])
        require_pkg_xml = target_config.is_source_resource_enabled('package.xml')
        for pkg_name in repo_cache:
            pkg_data = repo_cache.get_package_resources(pkg_name)
            if not isinstance(pkg_data, dict):
                return False
            if require_pkg_xml and not (
                isinstance(pkg_data.get('package.xml'), str) and pkg_data['package.xml']
            ):
                return False
            for spec in required_specs:
                if not spec.is_entry_complete(pkg_data):
                    return False
        return True

    @staticmethod
    def _spec_json_schema(spec):
        if spec.json_schema is not None:
            return copy.deepcopy(spec.json_schema)
        ref_by_kind = {
            'path_list': '#/$defs/nullable_string_list',
            'path_map': '#/$defs/file_content_map',
            'text': '#/$defs/nullable_string',
        }
        ref = ref_by_kind.get(spec.value_kind)
        return {'$ref': ref} if ref is not None else None

    def build_json_schema(self, base_schema=None):
        """Return a Format 3 JSON Schema augmented with active scanner resource schemas."""
        if base_schema is None:
            raw = pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json')
            schema = json.loads(raw.decode('utf-8'))
        else:
            schema = copy.deepcopy(base_schema)

        defs = schema.setdefault('$defs', {})
        src_pkg_props = defs.setdefault('source_package_resources', {}).setdefault('properties', {})
        repo_meta_props = defs.setdefault('repository_metadata', {}).setdefault('properties', {})

        for spec in self._package_specs:
            prop_schema = self._spec_json_schema(spec)
            if prop_schema is not None:
                src_pkg_props[spec.name] = prop_schema
        for spec in self._repository_specs:
            prop_schema = self._spec_json_schema(spec)
            if prop_schema is not None:
                repo_meta_props[spec.name] = prop_schema
            for comp_key in spec.companion_keys:
                repo_meta_props.setdefault(comp_key, {'$ref': '#/$defs/nullable_string'})

        return schema


_registry_lock = threading.RLock()
_default_registry = None
_thread_local = threading.local()


def get_active_resource_registry_override():
    """Return the thread-local :class:`ResourceRegistry` override, or ``None`` if unset."""
    return getattr(_thread_local, 'registry', None)


def get_resource_registry():
    """Return the active :class:`ResourceRegistry` (thread-local override or cached global)."""
    override = getattr(_thread_local, 'registry', None)
    if override is not None:
        return override
    global _default_registry
    if _default_registry is not None:
        return _default_registry
    with _registry_lock:
        if _default_registry is None:
            _default_registry = ResourceRegistry.from_entry_points()
        return _default_registry


def reset_resource_registry():
    """Clear the cached global :class:`ResourceRegistry` so the next lookup re-discovers entry points."""
    global _default_registry
    with _registry_lock:
        _default_registry = None


@contextmanager
def use_resource_registry(registry):
    """Temporarily activate *registry* on the current thread (useful for tests or custom scans)."""
    prev = getattr(_thread_local, 'registry', None)
    _thread_local.registry = registry
    try:
        yield registry
    finally:
        _thread_local.registry = prev
