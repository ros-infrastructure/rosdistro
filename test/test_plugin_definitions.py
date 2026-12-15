from contextlib import contextmanager
import copy
import datetime
import gzip
import io
import json
import os
import pkgutil
import subprocess
import tarfile
from unittest.mock import patch
from urllib.error import HTTPError

from jsonschema import Draft202012Validator, ValidationError
import pytest
import yaml

from rosdistro import (
    CachedManifestProvider,
    CachedSourceManifestProvider,
    Distribution,
    DistributionCache,
    ResourceNotCrawledError,
    get_cached_distribution,
    get_index,
    load_cache_data,
    load_cache_yaml,
)
from rosdistro.distribution_cache import CacheConfig
from rosdistro.distribution_cache_generator import (
    generate_distribution_cache,
    generate_distribution_caches,
)
from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider.engine import (
    ManifestProvider,
    ManifestQuery,
    ManifestSession,
    fetch_source_cache,
)
from rosdistro.manifest_provider.git import git_source_manifest_provider
from rosdistro.manifest_provider.github import github_source_manifest_provider
from rosdistro.manifest_provider.gitlab import gitlab_source_manifest_provider
from rosdistro.manifest_provider.tar import tar_source_manifest_provider
from rosdistro.rate_limiter import HostRateLimitError
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.resource_scanners import (
    discover_plugin_xml_paths,
    find_package_cmake_plugin_candidates,
    get_resource_registry,
)
from rosdistro.resource_scanners.cmake_plugin_parser import (
    discover_cmake_plugin_xml_paths,
    extract_cmake_plugin_exports,
)
from rosdistro.source_repository_cache import SourceRepositoryCache
from rosdistro.source_repository_specification import SourceRepositorySpecification

from . import path_to_url


def _load_schema():
    return json.loads(
        pkgutil.get_data('rosdistro', 'rosdistro_cache_3.schema.json').decode('utf-8')
    )


def _assert_all_dict_keys_str(obj, path='$'):
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str), f'Non-str dict key {k!r} ({type(k).__name__}) at {path}'
            _assert_all_dict_keys_str(v, f'{path}.{k}')
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _assert_all_dict_keys_str(item, f'{path}[{i}]')


def _pkg_xml(name, version='1.0.0', exports=''):
    export_block = f'\n  <export>\n{exports}\n  </export>' if exports else ''
    return (
        '<?xml version="1.0"?>\n'
        '<package format="3">\n'
        f'  <name>{name}</name>\n'
        f'  <version>{version}</version>\n'
        '  <description>Test package</description>\n'
        '  <maintainer email="dev@example.com">Dev</maintainer>\n'
        f'  <license>BSD</license>{export_block}\n'
        '</package>\n'
    )


def _src_repo(url='https://example.com/my_repo.git', repo_type='git', version='main', name='my_repo'):
    data = {'type': repo_type, 'url': url}
    if version is not None:
        data['version'] = version
    return SourceRepositorySpecification(name, data)


def _mock_http_response(body):
    raw = body.encode('utf-8') if isinstance(body, str) else body

    class _Resp(io.BytesIO):
        def getheader(self, name, default=None):
            return default

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            self.close()
            return False

    return _Resp(raw)


def _build_tar_bytes(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for rel_path, content in sorted(files.items()):
            raw = content.encode('utf-8')
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class _MemorySession(ManifestSession):
    def __init__(self, provider):
        self._provider = provider
        self.ref = provider.resolved_ref

    def list_files(self):
        return list(self._provider.files.keys())

    def prefetch_files(self, paths):
        self._provider.prefetched.append(list(paths))

    def read_file(self, path):
        self._provider.read_paths.append(path)
        if path in self._provider.file_errors:
            raise self._provider.file_errors[path]
        return self._provider.files.get(path)


class _MemoryProvider(ManifestProvider):
    name = 'memory'

    def __init__(self, files, resolved_ref='a' * 40, file_errors=None):
        self.files = dict(files)
        self.resolved_ref = resolved_ref
        self.file_errors = dict(file_errors or {})
        self.read_paths = []
        self.prefetched = []

    def accepts(self, repo):
        return True

    def open(self, query):
        return _MemorySession(self)


def _sample_dist_file_data():
    return {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                'source': {
                    'type': 'git',
                    'url': 'https://github.com/org/my_repo.git',
                    'version': 'main',
                },
            },
        },
    }


def test_plugin_definitions_config_and_no_max_lines():
    registry = get_resource_registry()
    assert not registry.resource_supports_max_lines('plugin_definitions')
    assert 'plugin_definitions' in registry.default_source_package_resources()

    minimal = CacheConfig.minimal()
    extended = CacheConfig.extended()
    assert minimal.is_source_resource_enabled('plugin_definitions') is False
    assert minimal.to_dict()['source_package_resources']['plugin_definitions'] == {'enabled': False}
    assert extended.is_source_resource_enabled('plugin_definitions') is True
    assert extended.to_dict()['source_package_resources']['plugin_definitions'] == {'enabled': True}
    assert extended.get_source_resource_max_lines('plugin_definitions') is None

    cfg = CacheConfig({
        'source_package_resources': {
            'plugin_definitions': {'enabled': True, 'max_lines': 15},
        },
    })
    assert cfg.to_dict()['source_package_resources']['plugin_definitions'] == {'enabled': True}
    assert cfg.get_source_resource_max_lines('plugin_definitions') is None


def test_plugin_definitions_schema_validation_v2_isolation_and_json_roundtrip():
    schema = _load_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    cache = DistributionCache(
        'rolling',
        distribution_file_data=_sample_dist_file_data(),
        config=CacheConfig.extended(),
    )
    rc = SourceRepositoryCache.from_ref('deadbeef')
    rc.add('my_pkg', 'src/my_pkg', _pkg_xml('my_pkg'), 'package.xml')
    rc.add(
        'my_pkg',
        'src/my_pkg',
        {
            r'plugins\z.xml': '<?xml version="1.0" ?><library path="z"/>',
            'a.xml': None,
        },
        'plugin_definitions',
    )
    cache.source_repo_resources['my_repo'] = rc

    assert list(rc.plugin_definitions('my_pkg').keys()) == ['a.xml', 'plugins/z.xml']

    v3_data = cache.get_data(version=3)
    validator.validate(v3_data)
    dumped = json.dumps(v3_data, allow_nan=False)
    reloaded = json.loads(dumped)
    validator.validate(reloaded)
    _assert_all_dict_keys_str(reloaded)

    for empty_val in ({}, None):
        variant = copy.deepcopy(reloaded)
        variant['repositories']['my_repo']['packages']['my_pkg']['source']['plugin_definitions'] = empty_val
        validator.validate(variant)

    # V2 legacy cache MUST NOT emit plugin_definitions
    v2_data = cache.get_legacy_data(include_source=True)
    assert v2_data['source_repo_package_xmls']['my_repo'] == {
        '_ref': 'deadbeef',
        'my_pkg': ['src/my_pkg', _pkg_xml('my_pkg')],
    }
    assert cache.get_data(version=2, include_source=True) == v2_data

    for bad_plugin in ('str', ['a.xml'], 42, {'a.xml': 123}, {'a.xml': ['xml']}):
        broken = copy.deepcopy(reloaded)
        broken['repositories']['my_repo']['packages']['my_pkg']['source']['plugin_definitions'] = bad_plugin
        with pytest.raises(ValidationError):
            validator.validate(broken)


def test_plugin_xml_discovery_traversal_guard_and_sanitization():
    pkg_xml = _pkg_xml(
        'my_pkg',
        exports='\n'.join([
            '    <nav2_core plugin="${prefix}/global_planner_plugin.xml"/>',
            '    <nav2_core plugin="${prefix}/./global_planner_plugin.xml"/>',
            '    <controller_interface plugin="${prefix}/share/my_pkg/installed_plugin.xml"/>',
            '    <rviz_common plugin="plugins\\display_plugin.xml"/>',
            '    <direct_share plugin="${prefix}/share/my_pkg/in_share_tree.xml"/>',
            '    <missing_tag plugin="${prefix}/does_not_exist.xml"/>',
            '    <evil1 plugin="${prefix}/../../secret.xml"/>',
            '    <evil2 plugin="../other_pkg/secret.xml"/>',
            '    <evil3 plugin="sub/../../secret.xml"/>',
            '    <evil4 plugin="/etc/passwd"/>',
            '    <evil5 plugin="${prefix}//etc/passwd"/>',
            '    <evil6 plugin="C:/Windows/win.ini"/>',
            '    <empty_tag plugin="   "/>',
            '    <no_attr_tag>value</no_attr_tag>',
        ]),
    )
    long_plugin_xml = (
        '<?xml version="1.0"?>\n'
        '<!-- Top comment to strip -->\n'
        '<library path="my_planner">\n'
        + ''.join(
            f'  <!-- class comment {i} -->\n'
            f'  <class type="my_pkg::Planner{i}" base_class_type="nav2_core::GlobalPlanner">\n'
            f'    <description>   Planner   number   {i}   </description>\n'
            f'  </class>\n'
            for i in range(40)
        )
        + '</library>\n'
    )
    assert len(long_plugin_xml.splitlines()) > 120

    files = {
        'secret.xml': '<library path="secret"/>',
        'other_pkg/secret.xml': '<library path="other_secret"/>',
        'pkgs/my_pkg/package.xml': pkg_xml,
        'pkgs/my_pkg/global_planner_plugin.xml': long_plugin_xml,
        'pkgs/my_pkg/installed_plugin.xml': '<!-- comment --><library path="ctrl"><class type="A"/></library>',
        'pkgs/my_pkg/plugins/display_plugin.xml': '<library path="broken">',
        'pkgs/my_pkg/share/my_pkg/in_share_tree.xml': '<library path="share_direct"/>',
        'pkgs/no_plugins/package.xml': _pkg_xml('no_plugins'),
    }
    blob_set = set(files.keys())
    resolved = discover_plugin_xml_paths(pkg_xml, 'pkgs/my_pkg', 'my_pkg', blob_set)
    assert resolved == [
        'global_planner_plugin.xml',
        'installed_plugin.xml',
        'plugins/display_plugin.xml',
        'share/my_pkg/in_share_tree.xml',
    ]

    provider = _MemoryProvider(files)
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, _src_repo(), filepaths=('plugin_definitions',), metadata=())

    assert 'secret.xml' not in provider.read_paths
    assert 'other_pkg/secret.xml' not in provider.read_paths
    assert '/etc/passwd' not in provider.read_paths
    assert 'pkgs/my_pkg/does_not_exist.xml' not in provider.read_paths

    defs = cache.plugin_definitions('my_pkg')
    assert list(defs.keys()) == [
        'global_planner_plugin.xml',
        'installed_plugin.xml',
        'plugins/display_plugin.xml',
        'share/my_pkg/in_share_tree.xml',
    ]
    assert '<!--' not in defs['global_planner_plugin.xml']
    assert 'Planner number 39' in defs['global_planner_plugin.xml']
    assert 'Truncated content' not in defs['global_planner_plugin.xml']
    assert defs['installed_plugin.xml'] == '<?xml version="1.0" ?><library path="ctrl"><class type="A"/></library>'
    assert defs['plugins/display_plugin.xml'] is None
    assert defs['share/my_pkg/in_share_tree.xml'] == '<?xml version="1.0" ?><library path="share_direct"/>'
    assert cache.plugin_definitions('no_plugins') == {}
    assert 'source:plugin_definitions' in stream.getvalue()

    # Disabled makes zero extra read_file calls
    quiet_provider = _MemoryProvider({
        'pkg_a/package.xml': _pkg_xml('pkg_a', exports='<x plugin="${prefix}/plugins.xml"/>'),
        'pkg_a/plugins.xml': '<library path="x"/>',
    })
    fetch_source_cache(quiet_provider, _src_repo(), filepaths=(), metadata=())
    assert quiet_provider.read_paths == ['pkg_a/package.xml']

    # Non-UTF-8, transient error, and missing None return -> None; HostRateLimitError propagates
    err_provider = _MemoryProvider(
        files={
            'pkg/package.xml': _pkg_xml(
                'pkg',
                exports=(
                    '<a plugin="${prefix}/bad_utf8.xml"/>'
                    '<b plugin="${prefix}/flaky.xml"/>'
                    '<c plugin="${prefix}/gone.xml"/>'
                ),
            ),
            'pkg/bad_utf8.xml': 'x',
            'pkg/flaky.xml': 'x',
            'pkg/gone.xml': None,
        },
        file_errors={
            'pkg/bad_utf8.xml': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
            'pkg/flaky.xml': RuntimeError('network glitch'),
        },
    )
    err_cache = fetch_source_cache(err_provider, _src_repo(), filepaths=('plugin_definitions',), metadata=())
    assert err_cache.plugin_definitions('pkg') == {
        'bad_utf8.xml': None,
        'flaky.xml': None,
        'gone.xml': None,
    }

    rl_provider = _MemoryProvider(
        files={
            'pkg/package.xml': _pkg_xml('pkg', exports='<a plugin="${prefix}/p.xml"/>'),
            'pkg/p.xml': '<library path="p"/>',
        },
        file_errors={'pkg/p.xml': HostRateLimitError('example.com', 5.0, reason='429')},
    )
    with pytest.raises(HostRateLimitError):
        fetch_source_cache(rl_provider, _src_repo(), filepaths=('plugin_definitions',), metadata=())

    rel_repo = ReleaseRepositorySpecification('my_repo', {
        'url': 'https://example.com/my_repo-release.git',
        'version': '1.0.0-1',
        'tags': {'release': 'release/rolling/{package}/{version}'},
    })
    assert ManifestQuery.for_release(rel_repo, 'pkg', filepaths=('plugin_definitions',)).needs_tree is True


def test_all_four_providers_populate_plugin_definitions(tmp_path):
    commit_sha = '1' * 40
    files = {
        'pkg_a/package.xml': _pkg_xml(
            'pkg_a',
            exports='<nav2_core plugin="${prefix}/share/pkg_a/planner_plugins.xml"/>',
        ),
        'pkg_a/planner_plugins.xml': (
            '<!-- strip me -->\n'
            '<library path="planner">\n'
            '  <class type="pkg_a::Planner" base_class_type="nav2_core::GlobalPlanner"/>\n'
            '</library>\n'
        ),
    }

    def _assert_populated(raw_cache, stream_text):
        assert raw_cache.plugin_definitions('pkg_a') == {
            'planner_plugins.xml': (
                '<?xml version="1.0" ?>'
                '<library path="planner">'
                '<class type="pkg_a::Planner" base_class_type="nav2_core::GlobalPlanner"/>'
                '</library>'
            ),
        }
        assert 'source:plugin_definitions' in stream_text

    # 1. GitHub
    def gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return _mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return _mock_http_response(json.dumps({
                'sha': '2' * 40,
                'truncated': False,
                'tree': [{'path': p, 'type': 'blob'} for p in sorted(files)],
            }))
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            if rel in files:
                return _mock_http_response(files[rel])
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    gh_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=gh_stream)), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=gh_urlopen):
        gh_cache = github_source_manifest_provider(
            _src_repo('https://github.com/org/my_repo.git'),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    _assert_populated(gh_cache, gh_stream.getvalue())

    # 2. GitLab
    def gl_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/repository/commits?' in url:
            return _mock_http_response(json.dumps([{'id': commit_sha}]))
        if '/repository/tree?' in url:
            return _mock_http_response(json.dumps([{'path': p, 'type': 'blob'} for p in sorted(files)]))
        for path, content in files.items():
            encoded = path.replace('/', '%2F')
            if f'/repository/files/{encoded}/raw?' in url:
                return _mock_http_response(content)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    gl_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=gl_stream)), \
            patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_urlopen):
        gl_cache = gitlab_source_manifest_provider(
            _src_repo('https://gitlab.com/org/my_repo.git'),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    _assert_populated(gl_cache, gl_stream.getvalue())

    # 3. Git
    git_dir = tmp_path / 'git_repo'
    for rel_path, content in files.items():
        full = git_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content.encode('utf-8'))

    @contextmanager
    def fake_clone(_url, _ref):
        yield str(git_dir)

    class FakeGit:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def command(self, *args):
            if args == ('rev-parse', 'HEAD'):
                return {'returncode': 0, 'output': commit_sha}
            return {'returncode': 0, 'output': ''}

    git_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=git_stream)), \
            patch('rosdistro.manifest_provider.git._temp_git_clone', fake_clone), \
            patch('rosdistro.manifest_provider.git.Git', FakeGit):
        git_cache = git_source_manifest_provider(
            _src_repo('https://example.com/my_repo.git'),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    _assert_populated(git_cache, git_stream.getvalue())

    # 4. Tar
    tar_bytes = _build_tar_bytes(files)
    tar_stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=tar_stream)), \
            patch('rosdistro.manifest_provider.tar.urlopen', return_value=_mock_http_response(tar_bytes)):
        tar_cache = tar_source_manifest_provider(
            _src_repo('https://example.com/my_repo.tar.gz', repo_type='tar', version=None),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    _assert_populated(tar_cache, tar_stream.getvalue())


def test_github_and_gitlab_graphql_prefetch_batches_plugin_xmls(monkeypatch):
    commit_sha = 'b' * 40
    plugin_paths = [f'pkg_a/p{i:02d}.xml' for i in range(11)]
    tree_paths = ['pkg_a/package.xml'] + plugin_paths
    pkg_xml = _pkg_xml(
        'pkg_a',
        exports=''.join(f'<t{i} plugin="${{prefix}}/p{i:02d}.xml"/>' for i in range(11)),
    )

    # GitHub
    gh_gql_calls = []
    gh_raw_calls = []

    def gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return _mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return _mock_http_response(json.dumps({
                'sha': 'c' * 40,
                'truncated': False,
                'tree': [{'path': p, 'type': 'blob'} for p in tree_paths],
            }))
        if url == 'https://api.github.com/graphql':
            gh_gql_calls.append(json.loads(req.data.decode('utf-8'))['query'])
            repo_resp = {
                f'f{i}': {'text': f'<library path="p{i:02d}"/>', 'isBinary': False}
                for i in range(11)
            }
            return _mock_http_response(json.dumps({
                'data': {
                    'repository': repo_resp,
                    'rateLimit': {'remaining': 4900, 'resetAt': '2026-12-03T18:00:00Z', 'cost': 1},
                },
            }))
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            gh_raw_calls.append(rel)
            if rel == 'pkg_a/package.xml':
                return _mock_http_response(pkg_xml)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=gh_urlopen):
        gh_cache = github_source_manifest_provider(
            _src_repo('https://github.com/org/my_repo.git'),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    assert len(gh_gql_calls) == 1
    assert gh_raw_calls == ['pkg_a/package.xml']
    assert len(gh_cache.plugin_definitions('pkg_a')) == 11

    # GitLab
    gl_gql_calls = []
    gl_rest_calls = []

    def gl_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/repository/commits?' in url:
            return _mock_http_response(json.dumps([{'id': commit_sha}]))
        if '/repository/tree?' in url:
            return _mock_http_response(json.dumps([{'path': p, 'type': 'blob'} for p in tree_paths]))
        if url == 'https://gitlab.com/api/v4/graphql':
            payload = json.loads(req.data.decode('utf-8'))
            gl_gql_calls.append(payload)
            nodes = [
                {'path': p, 'rawTextBlob': '<library path="p"/>', 'binary': False}
                for p in payload['variables']['paths']
            ]
            return _mock_http_response(json.dumps({
                'data': {'project': {'repository': {'blobs': {'nodes': nodes}}}},
            }))
        gl_rest_calls.append(url)
        if 'pkg_a%2Fpackage.xml/raw?' in url:
            return _mock_http_response(pkg_xml)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.delenv('ROSDISTRO_GITLAB_GRAPHQL', raising=False)
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_urlopen):
        gl_cache = gitlab_source_manifest_provider(
            _src_repo('https://gitlab.com/org/my_repo.git'),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    assert len(gl_gql_calls) == 1
    assert len(gl_rest_calls) == 1
    assert len(gl_cache.plugin_definitions('pkg_a')) == 11


def test_plugin_definitions_warm_cache_upgrade_require_crawled_and_yaml_aliasing():
    dist_file_data = _sample_dist_file_data()
    old_data = {
        'type': 'cache',
        'version': 3,
        'name': 'rolling',
        'generated_at': '2026-12-01T00:00:00Z',
        'config': {
            'release_package_resources': {'package.xml': {'enabled': True}},
            'source_package_resources': {'package.xml': {'enabled': True}},
            'source_repo_metadata': {},
        },
        'repositories': {
            'my_repo': {
                'distribution': dist_file_data['repositories']['my_repo'],
                'metadata': {'ref': 'deadbeef'},
                'packages': {
                    'my_pkg': {
                        'release': {'version': '1.0.0-1', 'package.xml': _pkg_xml('my_pkg')},
                        'source': {
                            'package_path': 'src/my_pkg',
                            'package.xml': _pkg_xml('my_pkg'),
                        },
                    },
                },
            },
        },
    }
    cache = DistributionCache('rolling', data=old_data)
    dist = Distribution(
        cache.distribution_file,
        [CachedManifestProvider(cache, None)],
        [CachedSourceManifestProvider(cache, None)],
    )
    assert dist.get_source_plugin_definitions('my_pkg') is None
    with pytest.raises(ResourceNotCrawledError):
        dist.get_source_plugin_definitions('my_pkg', require_crawled=True)

    cache.apply_config(CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'plugin_definitions': True,
        },
    }))
    assert 'my_pkg' in cache.release_resources
    assert cache.source_repo_resources == {}

    shared_plugin_xml = (
        '<!-- repeated plugin comment -->'
        '<library path="shared_plugin">'
        '<class type="org::SharedPlugin" base_class_type="org::BasePlugin">'
        '<description>Shared plugin description exceeding alias threshold easily</description>'
        '</class>'
        '</library>'
    )

    def fake_src_provider(repo, filepaths=None, metadata=None):
        assert 'plugin_definitions' in filepaths
        rc = SourceRepositoryCache.from_ref('deadbeef')
        rc.add('pkg_one', 'pkg_one', _pkg_xml('pkg_one'), 'package.xml')
        rc.add('pkg_one', 'pkg_one', {'plugins.xml': str(shared_plugin_xml)}, 'plugin_definitions')
        rc.add('pkg_two', 'pkg_two', _pkg_xml('pkg_two'), 'package.xml')
        rc.add('pkg_two', 'pkg_two', {'copy.xml': '' + shared_plugin_xml}, 'plugin_definitions')
        return rc

    src_repo = cache.distribution_file.repositories['my_repo'].source_repository
    fetched = CachedSourceManifestProvider(cache, [fake_src_provider])(src_repo)
    p1 = fetched.plugin_definitions('pkg_one')['plugins.xml']
    p2 = fetched.plugin_definitions('pkg_two')['copy.xml']
    assert '<!--' not in p1
    assert p1 == p2

    dumped = json.dumps(cache.get_data(version=3), separators=(',', ':'), sort_keys=True, ensure_ascii=False, allow_nan=False)
    reloaded = json.loads(dumped)
    assert reloaded['repositories']['my_repo']['packages']['pkg_one']['source']['plugin_definitions']['plugins.xml'] == p1
    assert reloaded['repositories']['my_repo']['packages']['pkg_two']['source']['plugin_definitions']['copy.xml'] == p1

    cache.apply_config(CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'plugin_definitions': False,
        },
    }))
    assert 'my_repo' in cache.source_repo_resources
    assert 'plugin_definitions' not in cache.source_repo_resources['my_repo']['pkg_one']


def test_plugin_definitions_neighbor_cache_pool_and_local_git_e2e(tmp_path, monkeypatch):
    sha = 'd' * 40
    repos = {
        'shared_repo': {
            'source': {
                'type': 'git',
                'url': 'https://github.com/org/shared.git',
                'version': 'main',
            },
        },
    }
    for d in ('distro_a', 'distro_b'):
        (tmp_path / d).mkdir()
        (tmp_path / d / 'distribution.yaml').write_text(
            yaml.safe_dump({'type': 'distribution', 'version': 2, 'repositories': repos}),
            encoding='utf-8',
        )
    index_path = tmp_path / 'index.yaml'
    index_path.write_text(
        yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {
                'distro_a': {'distribution': ['distro_a/distribution.yaml']},
                'distro_b': {'distribution': ['distro_b/distribution.yaml']},
            },
        }),
        encoding='utf-8',
    )
    index = get_index(path_to_url(str(index_path)))

    cfg = CacheConfig({
        'source_package_resources': {
            'package.xml': True,
            'plugin_definitions': True,
        },
    })
    neighbor = DistributionCache(
        'distro_a',
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=cfg,
    )
    rc = SourceRepositoryCache.from_ref(sha)
    rc.add('shared_pkg', 'shared_pkg', _pkg_xml('shared_pkg'), 'package.xml')
    rc.add('shared_pkg', 'shared_pkg', {'p.xml': '<?xml version="1.0" ?><library path="p"/>'}, 'plugin_definitions')
    rc.set_last_update_time(datetime.datetime.now())
    neighbor.source_repo_resources['shared_repo'] = rc

    src_calls = []

    def fake_src(repo, filepaths=None, metadata=None):
        src_calls.append(repo.name)
        refetched = SourceRepositoryCache.from_ref(sha)
        refetched.add('shared_pkg', 'shared_pkg', _pkg_xml('shared_pkg'), 'package.xml')
        refetched.add('shared_pkg', 'shared_pkg', {'refetched.xml': '<library path="r"/>'}, 'plugin_definitions')
        return refetched

    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        cache_b = generate_distribution_cache(
            index, 'distro_b', preclean=False, ignore_local=True,
            config=cfg, neighbor_caches={'distro_a': neighbor},
        )
    assert src_calls == []
    assert cache_b.source_repo_resources['shared_repo'].plugin_definitions('shared_pkg') == {
        'p.xml': '<?xml version="1.0" ?><library path="p"/>',
    }
    cache_b.source_repo_resources['shared_repo'].plugin_definitions('shared_pkg')['mut.xml'] = '<library/>'
    assert 'mut.xml' not in neighbor.source_repo_resources['shared_repo'].plugin_definitions('shared_pkg')

    incomplete = copy.deepcopy(neighbor)
    del incomplete.source_repo_resources['shared_repo']['shared_pkg']['plugin_definitions']
    with patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        cache_b2 = generate_distribution_cache(
            index, 'distro_b', preclean=False, ignore_local=True,
            config=cfg, neighbor_caches={'distro_a': incomplete},
        )
    assert src_calls == ['shared_repo']
    assert 'refetched.xml' in cache_b2.source_repo_resources['shared_repo'].plugin_definitions('shared_pkg')

    # Local git E2E
    repo_dir = tmp_path / 'plugin_e2e_repo'
    pkg_dir = repo_dir / 'nav_demo'
    pkg_dir.mkdir(parents=True)
    (pkg_dir / 'package.xml').write_text(
        _pkg_xml('nav_demo', exports='<nav2_core plugin="${prefix}/planner_plugin.xml"/>'),
        encoding='utf-8',
    )
    (pkg_dir / 'planner_plugin.xml').write_text(
        '<!-- comment -->\n<library path="nav_demo_planner"><class type="nav_demo::Planner"/></library>\n',
        encoding='utf-8',
    )
    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    subprocess.run(['git', 'init', '-b', 'main'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)

    e2e_dir = tmp_path / 'e2e'
    (e2e_dir / 'rolling').mkdir(parents=True)
    (e2e_dir / 'rolling' / 'distribution.yaml').write_text(
        yaml.safe_dump({
            'type': 'distribution',
            'version': 2,
            'repositories': {
                'nav_demo_repo': {
                    'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'},
                },
            },
        }),
        encoding='utf-8',
    )
    e2e_index = e2e_dir / 'index.yaml'
    e2e_index.write_text(
        yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {'rolling': {'distribution': ['rolling/distribution.yaml']}},
        }),
        encoding='utf-8',
    )
    out_dir = tmp_path / 'e2e_out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    caches = generate_distribution_caches(
        str(e2e_index),
        dist_names=['rolling'],
        preclean=True,
        config='extended',
        output_dir=str(out_dir),
    )
    raw = load_cache_data(
        (out_dir / 'rolling-extended-cache.json.gz').read_bytes(),
        filename='rolling-extended-cache.json.gz',
    )
    Draft202012Validator(_load_schema()).validate(raw)
    _assert_all_dict_keys_str(raw)
    json.dumps(raw, allow_nan=False)

    with gzip.open(out_dir / 'rolling-cache.yaml.gz', 'rb') as f:
        legacy = load_cache_yaml(f.read().decode('utf-8'))
    assert legacy['version'] == 2
    assert 'source_repo_resources' not in legacy
    assert legacy['source_repo_package_xmls'] == {}
    legacy_with_src = caches['rolling'].get_legacy_data(include_source=True)
    assert set(legacy_with_src['source_repo_package_xmls']['nav_demo_repo'].keys()) == {'_ref', 'nav_demo'}
    assert isinstance(legacy_with_src['source_repo_package_xmls']['nav_demo_repo']['nav_demo'], list)

    dist_e2e = get_cached_distribution(
        get_index(path_to_url(str(e2e_index))),
        'rolling',
        cache=caches['rolling'],
        allow_lazy_load=False,
    )
    assert dist_e2e.get_source_plugin_definitions('nav_demo', require_crawled=True) == {
        'planner_plugin.xml': '<?xml version="1.0" ?><library path="nav_demo_planner"><class type="nav_demo::Planner"/></library>',
    }


def test_ament_cmake_plugin_parser_syntax_variables_and_traversal_guard():
    cmake_root = '''
# Commented out call MUST be ignored:
# pluginlib_export_plugin_description_file(rviz_common commented_out.xml)
#[[
  Bracket comment MUST also be ignored:
  pluginlib_export_plugin_description_file(rviz_common bracket_commented.xml)
]]

macro(pluginlib_export_plugin_description_file plugin_category relative_filename)
  # Definition itself must not be treated as a call
endmacro()

project(my_robot_plugins VERSION 1.2.3)

set(BASE_PLUGIN "plugins/quoted_plugin.xml")
set(CHAINED_PLUGIN "${BASE_PLUGIN}")
set(CACHED_PLUGIN "cached_plugin.xml" CACHE STRING "desc")
set(TEMP_VAR "removed.xml")
unset(TEMP_VAR)
set(MULTI_VAL a.xml b.xml)

pluginlib_export_plugin_description_file(
  rviz_common # inline comment between args
  plugins_description.xml
)
PLUGINLIB_EXPORT_PLUGIN_DESCRIPTION_FILE(nav2_core "${PROJECT_NAME}_nav.xml")
pluginlib_export_plugin_description_file(controller_interface ${CHAINED_PLUGIN})
pluginlib_export_plugin_description_file(hardware_interface "${CACHED_PLUGIN}")
pluginlib_export_plugin_description_file(cat "${CMAKE_CURRENT_SOURCE_DIR}/current_dir.xml")
pluginlib_export_plugin_description_file(cat "${PROJECT_SOURCE_DIR}/pkg_root.xml")
pluginlib_export_plugin_description_file(cat [[bracket_arg.xml]])
pluginlib_export_plugin_description_file(cat ${TEMP_VAR})
pluginlib_export_plugin_description_file(cat ${MULTI_VAL})
pluginlib_export_plugin_description_file(cat ${UNKNOWN_VAR}/x.xml)
pluginlib_export_plugin_description_file(cat $<TARGET_FILE_DIR:foo>/gen.xml)
pluginlib_export_plugin_description_file(cat ../escape.xml)
pluginlib_export_plugin_description_file(cat sub/../../escape.xml)
pluginlib_export_plugin_description_file(cat /etc/passwd)
pluginlib_export_plugin_description_file(cat "${CMAKE_CURRENT_SOURCE_DIR}/../escape.xml")
pluginlib_export_plugin_description_file(cat "C:/secret.xml")
pluginlib_export_plugin_description_file(cat missing_from_tree.xml)
'''
    raw_exports = extract_cmake_plugin_exports(cmake_root, default_project_name='fallback_pkg')
    assert 'commented_out.xml' not in raw_exports
    assert 'bracket_commented.xml' not in raw_exports
    assert 'plugins_description.xml' in raw_exports
    assert 'my_robot_plugins_nav.xml' in raw_exports
    assert 'plugins/quoted_plugin.xml' in raw_exports
    assert 'cached_plugin.xml' in raw_exports
    assert 'bracket_arg.xml' in raw_exports

    blob_set = {
        'escape.xml',
        'pkgs/my_pkg/package.xml',
        'pkgs/my_pkg/CMakeLists.txt',
        'pkgs/my_pkg/plugins_description.xml',
        'pkgs/my_pkg/my_robot_plugins_nav.xml',
        'pkgs/my_pkg/plugins/quoted_plugin.xml',
        'pkgs/my_pkg/cached_plugin.xml',
        'pkgs/my_pkg/current_dir.xml',
        'pkgs/my_pkg/pkg_root.xml',
        'pkgs/my_pkg/bracket_arg.xml',
        'pkgs/my_pkg/sub/CMakeLists.txt',
        'pkgs/my_pkg/sub/sub_plugin.xml',
    }
    resolved_root = discover_cmake_plugin_xml_paths(
        cmake_root, 'pkgs/my_pkg', 'CMakeLists.txt', 'my_pkg', blob_set
    )
    assert resolved_root == [
        'bracket_arg.xml',
        'cached_plugin.xml',
        'current_dir.xml',
        'my_robot_plugins_nav.xml',
        'pkg_root.xml',
        'plugins/quoted_plugin.xml',
        'plugins_description.xml',
    ]

    cmake_sub = '''
pluginlib_export_plugin_description_file(nav2_core sub_plugin.xml)
pluginlib_export_plugin_description_file(nav2_core "${CMAKE_CURRENT_LIST_DIR}/sub_plugin.xml")
pluginlib_export_plugin_description_file(nav2_core "${PROJECT_SOURCE_DIR}/pkg_root.xml")
pluginlib_export_plugin_description_file(nav2_core ../pkg_root.xml)
'''
    resolved_sub = discover_cmake_plugin_xml_paths(
        cmake_sub, 'pkgs/my_pkg', 'sub/CMakeLists.txt', 'my_pkg', blob_set
    )
    assert resolved_sub == ['pkg_root.xml', 'sub/sub_plugin.xml']


def test_find_package_cmake_plugin_candidates_filtering_and_boundaries():
    blob_paths = [
        # Candidate: has CMakeLists.txt + plugin XML + subdir CMakeLists.txt
        'pkg_plugin/package.xml',
        'pkg_plugin/CMakeLists.txt',
        'pkg_plugin/sub/CMakeLists.txt',
        'pkg_plugin/plugins_description.xml',
        # Nested package inside pkg_plugin must NOT leak its CMakeLists.txt into pkg_plugin
        'pkg_plugin/nested/package.xml',
        'pkg_plugin/nested/CMakeLists.txt',
        'pkg_plugin/nested/nested_plugin.xml',
        # Ignored dir inside pkg_plugin must NOT leak
        'pkg_plugin/ignored/AMENT_IGNORE',
        'pkg_plugin/ignored/CMakeLists.txt',
        'pkg_plugin/ignored/ignored_plugin.xml',
        # Non-candidate: CMakeLists.txt but NO non-package.xml XML files
        'pkg_no_xml/package.xml',
        'pkg_no_xml/CMakeLists.txt',
        'pkg_no_xml/src/main.cpp',
        # Non-candidate: CMakeLists.txt + only .launch.xml
        'pkg_only_launch_xml/package.xml',
        'pkg_only_launch_xml/CMakeLists.txt',
        'pkg_only_launch_xml/launch/demo.launch.xml',
        # Non-candidate: pure Python package with plugin XML but no CMakeLists.txt
        'pkg_py/package.xml',
        'pkg_py/plugin.xml',
    ]
    candidates = find_package_cmake_plugin_candidates(blob_paths)
    assert candidates == {
        'pkg_plugin': ['CMakeLists.txt', 'sub/CMakeLists.txt'],
    }


def test_engine_ament_cmake_plugins_merge_dedup_prefetch_errors_and_e2e(tmp_path, monkeypatch):
    # 1. Merge <export> + CMakeLists.txt (root + subdir), deduplicate overlap, ignore stale <export>,
    #    and skip CMakeLists.txt for packages with no candidate XMLs
    files = {
        'secret.xml': '<library path="secret"/>',
        'rviz_like/package.xml': _pkg_xml('rviz_like'),
        'rviz_like/CMakeLists.txt': (
            'project(rviz_like)\n'
            'pluginlib_export_plugin_description_file(rviz_common plugins_description.xml)\n'
            'pluginlib_export_plugin_description_file(rviz_common ../secret.xml)\n'
        ),
        'rviz_like/plugins_description.xml': (
            '<!-- rviz plugin comment -->\n'
            '<library path="rviz_like"><class type="rviz_like::Grid"/></library>\n'
        ),
        'both_pkg/package.xml': _pkg_xml(
            'both_pkg',
            exports=(
                '<nav2_core plugin="${prefix}/shared.xml"/>'
                '<nav2_core plugin="${prefix}/stale_missing.xml"/>'
            ),
        ),
        'both_pkg/CMakeLists.txt': (
            'pluginlib_export_plugin_description_file(nav2_core shared.xml)\n'
            'pluginlib_export_plugin_description_file(nav2_core cmake_only.xml)\n'
        ),
        'both_pkg/sub/CMakeLists.txt': (
            'pluginlib_export_plugin_description_file(nav2_core nested_plugin.xml)\n'
        ),
        'both_pkg/shared.xml': '<library path="shared"/>',
        'both_pkg/cmake_only.xml': '<library path="cmake_only"/>',
        'both_pkg/sub/nested_plugin.xml': '<library path="nested"/>',
        'no_xml_pkg/package.xml': _pkg_xml('no_xml_pkg'),
        'no_xml_pkg/CMakeLists.txt': 'project(no_xml_pkg)\n',
    }
    provider = _MemoryProvider(files)
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, _src_repo(), filepaths=('plugin_definitions',), metadata=())

    # no_xml_pkg/CMakeLists.txt and ../secret.xml are NEVER read
    assert 'no_xml_pkg/CMakeLists.txt' not in provider.read_paths
    assert 'secret.xml' not in provider.read_paths
    # shared.xml read only once (deduplicated across <export> and CMakeLists.txt)
    assert provider.read_paths.count('both_pkg/shared.xml') == 1
    assert 'source:plugin_cmake' in stream.getvalue()
    assert 'source:plugin_definitions' in stream.getvalue()

    assert cache.plugin_definitions('rviz_like') == {
        'plugins_description.xml': '<?xml version="1.0" ?><library path="rviz_like"><class type="rviz_like::Grid"/></library>',
    }
    assert cache.plugin_definitions('both_pkg') == {
        'cmake_only.xml': '<?xml version="1.0" ?><library path="cmake_only"/>',
        'shared.xml': '<?xml version="1.0" ?><library path="shared"/>',
        'sub/nested_plugin.xml': '<?xml version="1.0" ?><library path="nested"/>',
    }
    assert cache.plugin_definitions('no_xml_pkg') == {}

    # 2. Disabled plugin_definitions makes zero CMakeLists.txt read_file calls
    quiet_provider = _MemoryProvider(files)
    fetch_source_cache(quiet_provider, _src_repo(), filepaths=(), metadata=())
    assert not any(p.endswith('CMakeLists.txt') for p in quiet_provider.read_paths)

    # 3. Unreadable / non-UTF-8 CMakeLists.txt degrades gracefully; HostRateLimitError propagates
    bad_cmake_provider = _MemoryProvider(
        files={
            'pkg_a/package.xml': _pkg_xml('pkg_a', exports='<x plugin="${prefix}/from_export.xml"/>'),
            'pkg_a/CMakeLists.txt': 'x',
            'pkg_a/from_export.xml': '<library path="from_export"/>',
        },
        file_errors={'pkg_a/CMakeLists.txt': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad')},
    )
    bad_cache = fetch_source_cache(
        bad_cmake_provider, _src_repo(), filepaths=('plugin_definitions',), metadata=()
    )
    assert bad_cache.plugin_definitions('pkg_a') == {
        'from_export.xml': '<?xml version="1.0" ?><library path="from_export"/>',
    }

    rl_provider = _MemoryProvider(
        files={
            'pkg_a/package.xml': _pkg_xml('pkg_a'),
            'pkg_a/CMakeLists.txt': 'pluginlib_export_plugin_description_file(cat p.xml)\n',
            'pkg_a/p.xml': '<library path="p"/>',
        },
        file_errors={'pkg_a/CMakeLists.txt': HostRateLimitError('example.com', 5.0, reason='429')},
    )
    with pytest.raises(HostRateLimitError):
        fetch_source_cache(rl_provider, _src_repo(), filepaths=('plugin_definitions',), metadata=())

    # 4. GitHub GraphQL prefetch batches both CMakeLists.txt and newly discovered plugin XMLs
    commit_sha = 'f' * 40
    cmake_pkgs = [f'pkg_{i:02d}' for i in range(11)]
    tree_paths = []
    for p in cmake_pkgs:
        tree_paths.extend([f'{p}/package.xml', f'{p}/CMakeLists.txt', f'{p}/plugin.xml'])
    gql_calls = []
    raw_calls = []

    def gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return _mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return _mock_http_response(json.dumps({
                'sha': 'e' * 40,
                'truncated': False,
                'tree': [{'path': p, 'type': 'blob'} for p in tree_paths],
            }))
        if url == 'https://api.github.com/graphql':
            query_str = json.loads(req.data.decode('utf-8'))['query']
            gql_calls.append(query_str)
            repo_resp = {}
            for idx, p in enumerate(cmake_pkgs):
                if f'{p}/CMakeLists.txt' in query_str:
                    repo_resp[f'f{idx}'] = {
                        'text': 'pluginlib_export_plugin_description_file(rviz_common plugin.xml)\n',
                        'isBinary': False,
                    }
                else:
                    repo_resp[f'f{idx}'] = {
                        'text': f'<library path="{p}"/>',
                        'isBinary': False,
                    }
            return _mock_http_response(json.dumps({
                'data': {
                    'repository': repo_resp,
                    'rateLimit': {'remaining': 4900, 'resetAt': '2026-12-03T18:00:00Z', 'cost': 1},
                },
            }))
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            raw_calls.append(rel)
            if rel.endswith('/package.xml'):
                return _mock_http_response(_pkg_xml(rel.split('/')[0]))
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=gh_urlopen):
        gh_cache = github_source_manifest_provider(
            _src_repo('https://github.com/org/my_repo.git'),
            filepaths=('plugin_definitions',),
            metadata=(),
        )
    # 1 GraphQL batch for 11 CMakeLists.txt + 1 GraphQL batch for 11 discovered plugin.xml files
    assert len(gql_calls) == 2
    assert raw_calls == [f'{p}/package.xml' for p in cmake_pkgs]
    for p in cmake_pkgs:
        assert gh_cache.plugin_definitions(p) == {
            'plugin.xml': f'<?xml version="1.0" ?><library path="{p}"/>',
        }

    # 5. Local git E2E for ament_cmake-only plugin package
    repo_dir = tmp_path / 'ament_cmake_plugin_repo'
    pkg_dir = repo_dir / 'rviz_custom_plugins'
    pkg_dir.mkdir(parents=True)
    (pkg_dir / 'package.xml').write_text(_pkg_xml('rviz_custom_plugins'), encoding='utf-8')
    (pkg_dir / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.8)\n'
        'project(rviz_custom_plugins)\n'
        'pluginlib_export_plugin_description_file(rviz_common plugins_description.xml)\n',
        encoding='utf-8',
    )
    (pkg_dir / 'plugins_description.xml').write_text(
        '<!-- custom rviz plugin -->\n'
        '<library path="rviz_custom_plugins">\n'
        '  <class type="rviz_custom_plugins::Display" base_class_type="rviz_common::Display"/>\n'
        '</library>\n',
        encoding='utf-8',
    )
    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    subprocess.run(['git', 'init', '-b', 'main'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)

    e2e_dir = tmp_path / 'cmake_e2e'
    (e2e_dir / 'rolling').mkdir(parents=True)
    (e2e_dir / 'rolling' / 'distribution.yaml').write_text(
        yaml.safe_dump({
            'type': 'distribution',
            'version': 2,
            'repositories': {
                'rviz_custom_repo': {
                    'source': {'type': 'git', 'url': path_to_url(str(repo_dir)), 'version': 'main'},
                },
            },
        }),
        encoding='utf-8',
    )
    e2e_index = e2e_dir / 'index.yaml'
    e2e_index.write_text(
        yaml.safe_dump({
            'type': 'index',
            'version': 4,
            'distributions': {'rolling': {'distribution': ['rolling/distribution.yaml']}},
        }),
        encoding='utf-8',
    )
    out_dir = tmp_path / 'cmake_e2e_out'
    out_dir.mkdir()
    monkeypatch.chdir(out_dir)

    caches = generate_distribution_caches(
        str(e2e_index),
        dist_names=['rolling'],
        preclean=True,
        config='extended',
        output_dir=str(out_dir),
    )
    raw = load_cache_data(
        (out_dir / 'rolling-extended-cache.json.gz').read_bytes(),
        filename='rolling-extended-cache.json.gz',
    )
    Draft202012Validator(_load_schema()).validate(raw)
    _assert_all_dict_keys_str(raw)
    json.dumps(raw, allow_nan=False)

    dist_e2e = get_cached_distribution(
        get_index(path_to_url(str(e2e_index))),
        'rolling',
        cache=caches['rolling'],
        allow_lazy_load=False,
    )
    assert dist_e2e.get_source_plugin_definitions('rviz_custom_plugins', require_crawled=True) == {
        'plugins_description.xml': (
            '<?xml version="1.0" ?>'
            '<library path="rviz_custom_plugins">'
            '<class type="rviz_custom_plugins::Display" base_class_type="rviz_common::Display"/>'
            '</library>'
        ),
    }
