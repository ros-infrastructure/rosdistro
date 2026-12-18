import copy
import io
import json
import os
import pkgutil
import runpy
from unittest.mock import patch

from jsonschema import Draft202012Validator, ValidationError
import pytest
import yaml

from rosdistro import (
    CacheConfig,
    CachedManifestProvider,
    CachedSourceManifestProvider,
    Distribution,
    DistributionCache,
    PatternGroup,
    PatternPackageResourceScanner,
    RESOURCE_SCANNER_ENTRY_POINT_GROUP,
    ResourceNotCrawledError,
    ResourceRegistry,
    ResourceSpec,
    ScanPlan,
    SourceResourceScanner,
    get_index,
    get_resource_registry,
    reset_resource_registry,
    use_resource_registry,
)
from rosdistro.distribution_cache import _is_source_entry_complete
from rosdistro.distribution_cache_generator import generate_distribution_cache
from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider.engine import (
    ManifestProvider,
    ManifestQuery,
    ManifestSession,
    fetch_source_cache,
)
from rosdistro.manifest_provider.tree import partition_package_tree
from rosdistro.resource_scanners.registry import discover_resource_scanners
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url
from .helpers import (
    MemoryProvider,
    MemorySession,
    pkg_xml,
    sample_dist_file_data,
    src_repo,
    validate_cache_data,
    write_index_and_distros,
)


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


def test_pattern_scanner_isolates_transform_exceptions():
    def _flaky_transform(rel_path, content):
        if 'bad' in rel_path:
            raise ValueError('parser exploded')
        return content.strip()

    class _TransformScanner(PatternPackageResourceScanner):
        name = 'tx'
        resources = (
            ResourceSpec(name='tx_rec', scope='package', value_kind='path_map'),
            ResourceSpec(name='tx_omit', scope='package', value_kind='path_map'),
        )
        pattern_groups = (
            PatternGroup(
                matcher=lambda p: p.endswith('.dat'),
                content_resource='tx_rec',
                record_none_on_error=True,
                transform=_flaky_transform,
            ),
            PatternGroup(
                matcher=lambda p: p.endswith('.dat'),
                content_resource='tx_omit',
                record_none_on_error=False,
                transform=_flaky_transform,
                omit_none_transformed=True,
            ),
        )

    reg = ResourceRegistry(list(get_resource_registry().scanners) + [_TransformScanner()])
    provider = MemoryProvider({
        'pkg/package.xml': pkg_xml('pkg'),
        'pkg/good.dat': ' ok \n',
        'pkg/bad.dat': 'boom',
    })
    with use_resource_registry(reg):
        rc = fetch_source_cache(provider, src_repo(), filepaths=('tx_rec', 'tx_omit'), metadata=())
    assert rc.get_package_resources('pkg')['tx_rec'] == {'bad.dat': None, 'good.dat': 'ok'}
    assert rc.get_package_resources('pkg')['tx_omit'] == {'good.dat': 'ok'}


def test_custom_package_resource_scanner_end_to_end():
    base_scanners = list(get_resource_registry().scanners)
    custom_reg = ResourceRegistry(base_scanners + [_UrdfResourceScanner()])

    with use_resource_registry(custom_reg):
        # 1. CacheConfig minimal & extended respect in_extended=True default and in_extended=False opt-in
        minimal = CacheConfig.minimal()
        extended = CacheConfig.extended()
        assert minimal.to_dict()['source_package_resources']['urdf_files'] == {'enabled': False}
        assert minimal.to_dict()['source_package_resources']['urdf_definitions'] == {'enabled': False}
        assert minimal.to_dict()['source_package_resources']['urdf_optin'] == {'enabled': False}
        assert extended.to_dict()['source_package_resources']['urdf_files'] == {'enabled': True}
        assert extended.to_dict()['source_package_resources']['urdf_definitions'] == {'enabled': True}
        assert extended.to_dict()['source_package_resources']['urdf_optin'] == {'enabled': False}
        assert extended.get_source_resource_max_lines('urdf_files') is None
        assert extended.get_source_resource_max_lines('urdf_definitions') is None

        # 2. ManifestQuery.needs_tree recognizes custom tree-scanned resources
        q_custom = ManifestQuery(
            repo=src_repo(), ref='v1', ref_is_tag=True, package_name='bot',
            subpath='', filepaths=('urdf_files',), metadata=(), label='release',
        )
        assert q_custom.needs_tree is True

        # 3. Tree scan batches custom prefetch paths together with built-ins in Wave 1
        files = {
            'bot/package.xml': pkg_xml('bot'),
            'bot/msg/State.msg': 'float64 x\n',
            'bot/urdf/arm.urdf': '  <robot name="arm"/>  \n',
            'bot/urdf/base.xacro': '<robot name="base"/>\n',
            'bot/LICENSE': 'Line 1\nLine 2\nLine 3\n',
        }
        provider = MemoryProvider(files)
        stream = io.StringIO()
        with use_reporter(FetchReporter(debug=True, console_stream=stream)):
            raw_cache = fetch_source_cache(
                provider,
                src_repo(),
                filepaths=('msg_definitions', 'urdf_files', 'urdf_definitions', 'urdf_optin', 'LICENSE'),
                metadata=(),
            )

        assert len(provider.prefetched) == 1
        assert set(provider.prefetched[0]) == {
            'bot/msg/State.msg',
            'bot/urdf/arm.urdf',
            'bot/urdf/base.xacro',
        }
        raw_bot = raw_cache.get_package_resources('bot')
        assert raw_bot['urdf_files'] == ['urdf/arm.urdf', 'urdf/base.xacro']
        assert raw_bot['urdf_definitions'] == {
            'urdf/arm.urdf': '  <robot name="arm"/>  \n',
            'urdf/base.xacro': '<robot name="base"/>\n',
        }
        assert raw_bot['urdf_optin'] == {'count': 2}
        assert raw_bot['LICENSE'] == 'Line 1\nLine 2\nLine 3\n'
        assert 'source:urdf_files' in stream.getvalue()
        assert 'source:urdf_definitions' in stream.getvalue()

        # 4. Tree partitioning stays resource-agnostic and isolates owned package files
        pkg_paths, _, owned_files = partition_package_tree(list(files.keys()))
        assert pkg_paths == ['bot']
        assert 'urdf/arm.urdf' in owned_files['bot']
        assert 'msg/State.msg' in owned_files['bot']

        # 5. SourceRepositoryCache normalizes Windows paths on custom path_list & path_map
        norm_rc = SourceRepositoryCache.from_ref('deadbeef')
        norm_rc.add('bot', 'bot', pkg_xml('bot'), 'package.xml')
        norm_rc.add('bot', 'bot', [r'urdf\z.urdf', r'urdf\a.urdf'], 'urdf_files')
        norm_rc.add('bot', 'bot', {r'urdf\z.urdf': '<z/>', r'urdf\a.urdf': '<a/>'}, 'urdf_definitions')
        assert norm_rc.get_package_resources('bot')['urdf_files'] == ['urdf/z.urdf', 'urdf/a.urdf']
        assert list(norm_rc.get_package_resources('bot')['urdf_definitions'].keys()) == ['urdf/a.urdf', 'urdf/z.urdf']

        # 6. CachedSourceManifestProvider delegates sanitize() + truncation for unregistered LICENSE
        dist_data = sample_dist_file_data(url='https://example.com/my_repo.git')
        cfg = CacheConfig({
            'source_package_resources': {
                'package.xml': True,
                'urdf_files': True,
                'urdf_definitions': True,
                'LICENSE': {'enabled': True, 'max_lines': 2},
            },
        })
        dist_cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
        cached_src = CachedSourceManifestProvider(dist_cache, [MemoryProvider(files)])
        repo_spec = dist_cache.distribution_file.repositories['my_repo'].source_repository
        cached_rc = cached_src(repo_spec)
        assert cached_rc.get_package_resources('bot')['urdf_definitions']['urdf/arm.urdf'] == '<robot name="arm"/>'
        assert cached_rc.get_package_resources('bot')['LICENSE'] == 'Line 1\nLine 2'
        assert cached_rc.get_resource_truncation('bot', 'LICENSE') == {
            'kept_lines': 2, 'total_lines': 3,
        }

        # 7. Completeness checks validate custom always_present resources
        assert _is_source_entry_complete(cached_rc, cfg) is True
        incomplete_rc = copy.deepcopy(cached_rc)
        del incomplete_rc.get_package_resources('bot')['urdf_definitions']
        assert _is_source_entry_complete(incomplete_rc, cfg) is False

        # 8. Distribution API + require_crawled + Format 3 & composed schema validation + Format 2 isolation
        dist_cache.distribution_file.source_packages = dist_cache.get_source_packages()
        dist = Distribution(
            dist_cache.distribution_file,
            [CachedManifestProvider(dist_cache, None)],
            [CachedSourceManifestProvider(dist_cache, None)],
        )
        assert dist.get_source_resource('bot', 'urdf_files', require_crawled=True) == [
            'urdf/arm.urdf', 'urdf/base.xacro',
        ]
        assert dist.get_source_resource('bot', 'urdf_definitions', require_crawled=True) == {
            'urdf/arm.urdf': '<robot name="arm"/>',
            'urdf/base.xacro': '<robot name="base"/>',
        }
        with pytest.raises(ResourceNotCrawledError):
            dist.get_source_resource('bot', 'urdf_optin', require_crawled=True)

        v3_data = dist_cache.get_data(version=3)
        base_schema = json.loads(
            pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json').decode('utf-8')
        )
        Draft202012Validator(base_schema).validate(v3_data)
        composed_schema = custom_reg.build_json_schema(base_schema)
        Draft202012Validator.check_schema(composed_schema)
        Draft202012Validator(composed_schema).validate(v3_data)

        broken = copy.deepcopy(v3_data)
        broken['repositories']['my_repo']['packages']['bot']['source']['urdf_files'] = 'not-a-list'
        with pytest.raises(ValidationError):
            Draft202012Validator(composed_schema).validate(broken)

        v2_data = dist_cache.get_legacy_data(include_source=True)
        assert v2_data['source_repo_package_xmls']['my_repo'] == {
            '_ref': 'a' * 40,
            'bot': ['bot', cached_rc['bot'][1]],
        }

        # 9. apply_config strips disabled custom resources cleanly and invalidates on newly enabled
        dist_cache.apply_config(CacheConfig({
            'source_package_resources': {
                'package.xml': True,
                'urdf_files': True,
                'urdf_definitions': False,
            },
        }))
        assert 'my_repo' in dist_cache.source_repo_resources
        assert 'urdf_files' in dist_cache.source_repo_resources['my_repo'].get_package_resources('bot')
        assert 'urdf_definitions' not in dist_cache.source_repo_resources['my_repo'].get_package_resources('bot')

        dist_cache.apply_config(CacheConfig({
            'source_package_resources': {
                'package.xml': True,
                'urdf_files': True,
                'urdf_definitions': True,
            },
        }))
        assert dist_cache.source_repo_resources == {}


def test_custom_multi_wave_prepare_scanner():
    class _TwoStageIndexScanner(SourceResourceScanner):
        name = 'two_stage'
        resources = (
            ResourceSpec(name='indexed_blobs', scope='package', value_kind='path_map'),
        )

        def plan(self, ctx, requested_resources):
            if 'indexed_blobs' not in requested_resources:
                return ScanPlan()
            wave1 = []
            index_by_pkg = {}
            for pkg in ctx.packages:
                if 'assets.index' in pkg.owned_files:
                    index_by_pkg[pkg.package_path] = 'assets.index'
                    wave1.append(ctx.repo_rel_path(pkg.package_path, 'assets.index'))
            return ScanPlan(
                prefetch_paths=tuple(wave1),
                state={'index_by_pkg': index_by_pkg, 'targets': {}, 'done': False},
            )

        def prepare(self, ctx, requested_resources, state):
            if not state or state['done']:
                return ()
            state['done'] = True
            wave2 = []
            for pkg in ctx.packages:
                idx_rel = state['index_by_pkg'].get(pkg.package_path)
                if not idx_rel:
                    continue
                content = ctx.session.read_file(ctx.repo_rel_path(pkg.package_path, idx_rel)) or ''
                refs = [line.strip() for line in content.splitlines() if line.strip()]
                state['targets'][pkg.package_path] = refs
                for ref in refs:
                    wave2.append(ctx.repo_rel_path(pkg.package_path, ref))
            return tuple(wave2)

        def extract_package(self, ctx, pkg, requested_resources, state):
            if 'indexed_blobs' not in requested_resources:
                return {}
            out = {}
            for ref in state['targets'].get(pkg.package_path, ()):
                out[ref] = ctx.session.read_file(ctx.repo_rel_path(pkg.package_path, ref))
            return {'indexed_blobs': out}

    reg = ResourceRegistry(list(get_resource_registry().scanners) + [_TwoStageIndexScanner()])
    provider = MemoryProvider({
        'pkg_a/package.xml': pkg_xml('pkg_a'),
        'pkg_a/assets.index': 'data/a.txt\ndata/b.txt\n',
        'pkg_a/data/a.txt': 'alpha',
        'pkg_a/data/b.txt': 'beta',
    })
    with use_resource_registry(reg):
        rc = fetch_source_cache(provider, src_repo(), filepaths=('indexed_blobs',), metadata=())

    assert provider.prefetched == [
        ['pkg_a/assets.index'],
        ['pkg_a/data/a.txt', 'pkg_a/data/b.txt'],
    ]
    assert rc.get_package_resources('pkg_a')['indexed_blobs'] == {'data/a.txt': 'alpha', 'data/b.txt': 'beta'}


def test_custom_repository_metadata_scanner_truncation_and_companions():
    custom_reg = ResourceRegistry(list(get_resource_registry().scanners) + [_RepoLicenseScanner()])
    files = {
        'LICENSE.txt': 'BSD Line 1\nBSD Line 2\nBSD Line 3\nBSD Line 4\n',
        'pkg_a/package.xml': pkg_xml('pkg_a'),
    }
    dist_data = sample_dist_file_data(url='https://example.com/my_repo.git')

    with use_resource_registry(custom_reg):
        extended = CacheConfig.extended()
        assert extended.is_source_metadata_enabled('license') is True
        assert extended.is_source_metadata_enabled('license_filename') is True

        cfg = CacheConfig({
            'source_package_resources': {'package.xml': True},
            'source_repo_metadata': {
                'stars': True,
                'license': {'enabled': True, 'max_lines': 3},
            },
        })
        cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
        provider = MemoryProvider(files, metadata={'stars': 7})
        repo_spec = cache.distribution_file.repositories['my_repo'].source_repository
        rc = CachedSourceManifestProvider(cache, [provider])(repo_spec)

        # 'license' is scanned from the tree, NOT requested from provider fetch_metadata()
        assert provider.metadata_queries == [('stars',)]
        assert rc.get_metadata('stars') == 7
        assert rc.get_metadata('license') == 'BSD Line 1\nBSD Line 2\nBSD Line 3'
        assert rc.get_metadata('license_filename') == 'LICENSE.txt'
        assert rc.get_metadata_truncation('license') == {'kept_lines': 3, 'total_lines': 4}

        dist = Distribution(
            cache.distribution_file,
            [CachedManifestProvider(cache, None)],
            [CachedSourceManifestProvider(cache, None)],
        )
        val, trunc = dist.get_source_repo_metadata(
            'my_repo', 'license', require_crawled=True, include_truncation=True
        )
        assert val == 'BSD Line 1\nBSD Line 2\nBSD Line 3'
        assert trunc == {'kept_lines': 3, 'total_lines': 4}

        # Downsizing max_lines truncates in-place without invalidating cache
        cache.apply_config(CacheConfig({
            'source_package_resources': {'package.xml': True},
            'source_repo_metadata': {
                'stars': True,
                'license': {'enabled': True, 'max_lines': 2},
            },
        }))
        assert 'my_repo' in cache.source_repo_resources
        assert cache.source_repo_resources['my_repo'].get_metadata('license') == 'BSD Line 1\nBSD Line 2'
        assert cache.source_repo_resources['my_repo'].get_metadata_truncation('license') == {
            'kept_lines': 2, 'total_lines': 4,
        }

        # Disabling license strips BOTH _license and companion _license_filename
        cache.apply_config(CacheConfig({
            'source_package_resources': {'package.xml': True},
            'source_repo_metadata': {'stars': True, 'license': False},
        }))
        assert 'my_repo' in cache.source_repo_resources
        assert cache.source_repo_resources['my_repo'].get_metadata('license') is None
        assert cache.source_repo_resources['my_repo'].get_metadata('license_filename') is None

        # Increasing max_lines on a truncated entry invalidates for recrawl
        cache2 = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
        CachedSourceManifestProvider(cache2, [MemoryProvider(files, metadata={'stars': 7})])(repo_spec)
        cache2.apply_config(CacheConfig({
            'source_package_resources': {'package.xml': True},
            'source_repo_metadata': {
                'stars': True,
                'license': {'enabled': True, 'max_lines': 10},
            },
        }))
        assert cache2.source_repo_resources == {}


def test_custom_structured_package_resources_pass_format3_schema():
    class _MetricsScanner(SourceResourceScanner):
        name = 'metrics'
        resources = (
            ResourceSpec(name='package_metrics', scope='package', value_kind='mapping'),
            ResourceSpec(name='test_files', scope='package', value_kind='path_list'),
        )

        def extract_package(self, ctx, pkg, requested_resources, state):
            out = {}
            tests = sorted(p for p in pkg.owned_files if p.startswith('test/'))
            if 'package_metrics' in requested_resources:
                out['package_metrics'] = {
                    'file_count': len(pkg.owned_files),
                    'has_tests': bool(tests),
                }
            if 'test_files' in requested_resources:
                out['test_files'] = tests
            return out

    reg = ResourceRegistry(list(get_resource_registry().scanners) + [_MetricsScanner()])
    dist_data = sample_dist_file_data(url='https://example.com/my_repo.git')
    provider = MemoryProvider({
        'pkg_a/package.xml': pkg_xml('pkg_a'),
        'pkg_a/test/test_a.py': 'pass\n',
    })
    with use_resource_registry(reg):
        cfg = CacheConfig({
            'source_package_resources': {
                'package.xml': True,
                'package_metrics': True,
                'test_files': True,
            },
        })
        cache = DistributionCache('rolling', distribution_file_data=dist_data, config=cfg)
        repo_spec = cache.distribution_file.repositories['my_repo'].source_repository
        rc = CachedSourceManifestProvider(cache, [provider])(repo_spec)
        assert rc.get_package_resources('pkg_a')['package_metrics'] == {'file_count': 2, 'has_tests': True}
        assert rc.get_package_resources('pkg_a')['test_files'] == ['test/test_a.py']
        validate_cache_data(cache.get_data(version=3))


def test_parallel_workers_propagate_use_resource_registry(tmp_path):
    custom_reg = ResourceRegistry(list(get_resource_registry().scanners) + [_UrdfResourceScanner()])
    index_path = write_index_and_distros(tmp_path, {
        'rolling': {
            'repo_one': {'source': {'type': 'git', 'url': 'https://example.com/one.git', 'version': 'main'}},
            'repo_two': {'source': {'type': 'git', 'url': 'https://example.com/two.git', 'version': 'main'}},
        },
    })
    index = get_index(path_to_url(index_path))

    class _PerRepoProvider(ManifestProvider):
        name = 'per_repo'

        def accepts(self, repo):
            return True

        def open(self, query):
            pkg = 'pkg_one' if query.repo.name == 'repo_one' else 'pkg_two'
            p = MemoryProvider({
                f'{pkg}/package.xml': pkg_xml(pkg),
                f'{pkg}/urdf/{pkg}.urdf': f'<robot name="{pkg}"/>\n',
            })
            return MemorySession(p)

    with use_resource_registry(custom_reg):
        cfg = CacheConfig({
            'source_package_resources': {
                'package.xml': True,
                'urdf_files': True,
                'urdf_definitions': True,
            },
        })
        with patch('rosdistro.Distribution.default_source_manifest_providers', [_PerRepoProvider()]):
            cache = generate_distribution_cache(
                index, 'rolling', preclean=True, ignore_local=True,
                config=cfg, max_workers=2,
            )

    assert cache.source_repo_resources['repo_one'].get_package_resources('pkg_one')['urdf_files'] == ['urdf/pkg_one.urdf']
    assert cache.source_repo_resources['repo_two'].get_package_resources('pkg_two')['urdf_files'] == ['urdf/pkg_two.urdf']
    assert cache.source_repo_resources['repo_one'].get_package_resources('pkg_one')['urdf_definitions'] == {
        'urdf/pkg_one.urdf': '<robot name="pkg_one"/>',
    }
