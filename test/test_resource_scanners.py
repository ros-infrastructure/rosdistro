import os
import runpy
from unittest.mock import patch

import pytest

from rosdistro import (
    PatternGroup,
    PatternPackageResourceScanner,
    RESOURCE_SCANNER_ENTRY_POINT_GROUP,
    ResourceRegistry,
    ResourceSpec,
    SourceResourceScanner,
    get_resource_registry,
    reset_resource_registry,
)
from rosdistro.resource_scanners.registry import discover_resource_scanners


class _FakeEntryPoint(object):
    def __init__(self, name, value, loader):
        self.name = name
        self.value = value
        self._loader = loader

    def load(self):
        return self._loader()


class _UrdfResourceScanner(PatternPackageResourceScanner):
    name = 'urdf'
    resources = (
        ResourceSpec(
            name='urdf_files',
            scope='package',
            value_kind='path_list',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            json_schema={
                'type': ['array', 'null'],
                'items': {'type': 'string'},
            },
        ),
        ResourceSpec(
            name='urdf_definitions',
            scope='package',
            value_kind='path_map',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            json_schema={
                'type': ['object', 'null'],
                'additionalProperties': {'type': ['string', 'null']},
            },
        ),
        ResourceSpec(
            name='urdf_optin',
            scope='package',
            value_kind='any',
            supports_max_lines=False,
            needs_tree=True,
            in_default_source=False,
            in_extended=False,
        ),
    )
    pattern_groups = (
        PatternGroup(
            matcher=lambda p: p.endswith(('.urdf', '.xacro')),
            list_resource='urdf_files',
            content_resource='urdf_definitions',
            file_label='URDF file',
            record_none_on_error=True,
        ),
    )

    def extract_package(self, ctx, pkg, requested_resources, state):
        out = super(_UrdfResourceScanner, self).extract_package(
            ctx, pkg, requested_resources, state
        )
        if 'urdf_optin' in requested_resources:
            out['urdf_optin'] = {'count': len(state['matches'].get(pkg.package_path, {}).get(0, ()))}
        return out

    def sanitize(self, resource_name, value, max_lines=None, existing_truncation=None):
        if resource_name == 'urdf_definitions' and isinstance(value, dict):
            items = [
                (k.replace('\\', '/'), v.strip() if isinstance(v, str) else v)
                for k, v in value.items()
            ]
            items.sort(key=lambda kv: kv[0])
            return dict(items), None
        return super(_UrdfResourceScanner, self).sanitize(
            resource_name, value, max_lines=max_lines, existing_truncation=existing_truncation
        )


class _RepoLicenseScanner(SourceResourceScanner):
    name = 'repo_license'
    resources = (
        ResourceSpec(
            name='license',
            scope='repository',
            value_kind='text',
            supports_max_lines=True,
            needs_tree=True,
            in_default_source=False,
            in_extended=True,
            companion_keys=('license_filename',),
            json_schema={'type': ['string', 'null']},
        ),
    )

    def extract_repository(self, ctx, requested_resources, state):
        if 'license' not in requested_resources:
            return {}
        for candidate in ('LICENSE', 'LICENSE.txt'):
            if candidate in ctx.root_files:
                text = ctx.session.read_file(candidate)
                if text is not None:
                    return {'license': text, 'license_filename': candidate}
        return {}


def test_builtin_registry_structure_and_setup_py_entry_points():
    reg = get_resource_registry()
    assert [s.name for s in reg.scanners] == [
        'package_docs', 'launch', 'interfaces', 'plugins', 'repo_docs',
    ]
    assert [s.name for s in reg.package_specs()] == [
        'CHANGELOG.rst',
        'README.md',
        'launch_files',
        'launch_summaries',
        'msg_files',
        'srv_files',
        'action_files',
        'msg_definitions',
        'srv_definitions',
        'action_definitions',
        'plugin_definitions',
    ]
    assert [s.name for s in reg.repository_specs()] == ['contributing', 'readme']
    assert reg.default_source_filepaths() == (
        'CHANGELOG.rst', 'README.md', 'launch_files', 'msg_files', 'srv_files', 'action_files',
    )
    assert reg.path_list_resources() == frozenset(
        ('launch_files', 'msg_files', 'srv_files', 'action_files')
    )
    assert reg.path_map_resources() == frozenset((
        'launch_summaries', 'msg_definitions', 'srv_definitions',
        'action_definitions', 'plugin_definitions',
    ))
    assert reg.doc_metadata_keys() == ('contributing', 'readme')
    assert reg.companion_to_primary_metadata_key('readme_filename') == 'readme'
    assert reg.companion_to_primary_metadata_key('contributing_filename') == 'contributing'
    assert reg.resource_supports_max_lines('README.md') is True
    assert reg.resource_supports_max_lines('LICENSE') is True
    assert reg.resource_supports_max_lines('LICENSE', default_for_unregistered=None) is None
    assert reg.resource_supports_max_lines('urdf_files', default_for_unregistered=False) is False
    assert reg.resource_supports_max_lines('README.md', default_for_unregistered=False) is True
    assert reg.resource_supports_max_lines('package.xml') is False
    assert reg.resource_supports_max_lines('msg_definitions') is False
    assert reg.is_package_resource_registered('package.xml') is True
    assert reg.is_package_resource_registered('README.md') is True
    assert reg.is_package_resource_registered('urdf_files') is False
    assert 'plugin_definitions' in reg.no_max_lines_resources()
    assert 'launch_summaries' in reg.no_max_lines_resources()
    assert reg.needs_tree(('package.xml', 'README.md'), ()) is False
    assert reg.needs_tree(('msg_files',), ()) is True
    assert reg.needs_tree(('package.xml',), ('readme',)) is True
    assert reg.needs_tree(('package.xml',), ('stars',)) is False

    # Verify setup.py registers all 5 built-in scanners and handles Debian split env vars
    setup_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'setup.py'
    )

    def _capture_setup(env_overrides):
        captured = {}

        def _fake_setup(**kwargs):
            captured.update(kwargs)

        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ('SKIP_PYTHON_MODULES', 'SKIP_PYTHON_SCRIPTS')
        }
        clean_env.update(env_overrides)
        with patch.dict(os.environ, clean_env, clear=True), \
                patch('setuptools.setup', side_effect=_fake_setup):
            runpy.run_path(setup_path, run_name='__main__')
        return captured

    full_kw = _capture_setup({})
    assert RESOURCE_SCANNER_ENTRY_POINT_GROUP in full_kw['entry_points']
    ep_names = [
        item.split('=', 1)[0].strip()
        for item in full_kw['entry_points'][RESOURCE_SCANNER_ENTRY_POINT_GROUP]
    ]
    assert ep_names == ['package_docs', 'launch', 'interfaces', 'plugins', 'repo_docs']
    assert 'console_scripts' in full_kw['entry_points']
    assert full_kw['python_requires'] == '>=3.9'
    assert all(not r.startswith('jsonschema') for r in full_kw['install_requires'])
    assert 'jsonschema>=4.0.0' in full_kw['extras_require']['test']

    modules_kw = _capture_setup({'SKIP_PYTHON_SCRIPTS': '1'})
    assert modules_kw['name'] == 'rosdistro_modules'
    assert 'console_scripts' not in modules_kw['entry_points']
    assert RESOURCE_SCANNER_ENTRY_POINT_GROUP in modules_kw['entry_points']
    assert all(not r.startswith('jsonschema') for r in modules_kw['install_requires'])

    scripts_kw = _capture_setup({'SKIP_PYTHON_MODULES': '1'})
    assert scripts_kw['name'] == 'rosdistro'
    assert 'console_scripts' in scripts_kw['entry_points']
    assert RESOURCE_SCANNER_ENTRY_POINT_GROUP not in scripts_kw['entry_points']
    assert scripts_kw['package_data'] == {}

    stdeb_path = os.path.join(os.path.dirname(setup_path), 'stdeb.cfg')
    stdeb_text = open(stdeb_path, 'r', encoding='utf-8').read()
    assert 'python3-jsonschema' not in stdeb_text
    assert 'focal' not in stdeb_text
    assert stdeb_text.count('X-Python3-Version: >= 3.9') == 2


def test_entry_point_discovery_targets_priority_and_fault_isolation():
    class _OverridePluginScanner(SourceResourceScanner):
        name = 'custom_plugins'
        priority = 10
        resources = (
            ResourceSpec(
                name='plugin_definitions',
                scope='package',
                value_kind='path_map',
                description='Custom override',
            ),
        )

    urdf_instance = _UrdfResourceScanner()

    def _factory():
        return [_RepoLicenseScanner()]

    def _broken():
        raise ImportError('missing optional dependency')

    fake_eps = [
        _FakeEntryPoint('broken_ext', 'broken:Scanner', _broken),
        _FakeEntryPoint('custom_plugins', 'custom:Override', lambda: _OverridePluginScanner),
        _FakeEntryPoint('urdf_inst', 'custom:urdf', lambda: urdf_instance),
        _FakeEntryPoint('license_factory', 'custom:factory', lambda: _factory),
    ]

    with patch('rosdistro.resource_scanners.registry._iter_entry_points', return_value=fake_eps):
        # Fault isolation skips broken entry point by default and includes uninstalled built-ins
        reg = ResourceRegistry.from_entry_points()
        assert reg.get_package_resource('urdf_files')[0] is urdf_instance
        assert reg.get_repository_resource('license') is not None
        # Higher priority scanner overrides built-in plugin_definitions
        override_scanner, override_spec = reg.get_package_resource('plugin_definitions')
        assert isinstance(override_scanner, _OverridePluginScanner)
        assert override_spec.description == 'Custom override'
        # Built-ins not overridden remain present via fallback
        assert reg.get_package_resource('msg_files') is not None
        assert reg.get_repository_resource('readme') is not None

        # strict=True propagates entry-point load failure
        with pytest.raises(ImportError, match='missing optional dependency'):
            discover_resource_scanners(strict=True)

        # include_builtins=False excludes built-in fallback scanners
        no_builtins = ResourceRegistry.from_entry_points(include_builtins=False)
        assert no_builtins.get_package_resource('msg_files') is None
        assert no_builtins.get_package_resource('urdf_files') is not None

    # reset_resource_registry() cleanly forces re-discovery
    reset_resource_registry()
    assert get_resource_registry().get_package_resource('msg_files') is not None


def test_entry_point_dedup_across_distributions_and_builtin_name_collision():
    import logging
    from rosdistro.resource_scanners import (
        InterfaceResourceScanner,
        LaunchResourceScanner,
        PackageDocResourceScanner,
        PluginResourceScanner,
        RepoDocResourceScanner,
    )
    from .helpers import capture_logs

    # 1. Duplicate (ep.name, ep.value) from rosdistro + rosdistro_modules -> 5 scanners, 0 warnings
    builtins = [
        ('package_docs', 'rosdistro.resource_scanners.package_docs:PackageDocResourceScanner', PackageDocResourceScanner),
        ('launch', 'rosdistro.resource_scanners.launch:LaunchResourceScanner', LaunchResourceScanner),
        ('interfaces', 'rosdistro.resource_scanners.interfaces:InterfaceResourceScanner', InterfaceResourceScanner),
        ('plugins', 'rosdistro.resource_scanners.plugins:PluginResourceScanner', PluginResourceScanner),
        ('repo_docs', 'rosdistro.resource_scanners.repo_docs:RepoDocResourceScanner', RepoDocResourceScanner),
    ]
    dup_eps = [
        _FakeEntryPoint(n, v, lambda c=c: c) for _ in range(2) for n, v, c in builtins
    ]
    from rosdistro.resource_scanners.registry import _iter_entry_points
    with patch('importlib.metadata.entry_points', return_value={RESOURCE_SCANNER_ENTRY_POINT_GROUP: dup_eps}):
        assert len(_iter_entry_points(RESOURCE_SCANNER_ENTRY_POINT_GROUP)) == 5
    with capture_logs(logging.WARNING) as records, \
            patch('rosdistro.resource_scanners.registry._iter_entry_points', return_value=dup_eps):
        reg = ResourceRegistry.from_entry_points()
    assert len(reg.scanners) == 5
    assert records == []

    # Direct duplicate scanner registration also deduplicates without warning
    with capture_logs(logging.WARNING) as direct_records:
        direct_reg = ResourceRegistry([PluginResourceScanner(), PluginResourceScanner()])
    assert len(direct_reg.scanners) == 1
    assert direct_records == []

    # 2. Generic ep.name='plugins' from an unrelated third-party scanner must NOT suppress built-in PluginResourceScanner
    class _UnrelatedScanner(SourceResourceScanner):
        name = 'unrelated'
        resources = (ResourceSpec(name='custom_meta', scope='package', value_kind='text'),)

    collision_eps = [_FakeEntryPoint('plugins', 'third_party:Unrelated', lambda: _UnrelatedScanner)]
    with patch('rosdistro.resource_scanners.registry._iter_entry_points', return_value=collision_eps):
        reg_col = ResourceRegistry.from_entry_points()
    assert reg_col.get_package_resource('plugin_definitions') is not None
    assert isinstance(reg_col.get_package_resource('plugin_definitions')[0], PluginResourceScanner)
    assert reg_col.get_package_resource('custom_meta') is not None

