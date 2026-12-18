import os

import yaml

from rosdistro import get_cached_distribution, get_distribution_file, get_distribution_files, get_index
from rosdistro.dependency_walker import DependencyWalker, SourceDependencyWalker
from rosdistro.distribution import Distribution
from rosdistro.distribution_cache import DistributionCache
from rosdistro.distribution_file import DistributionFile
from rosdistro.loader import load_url
from rosdistro.package import Package

from . import path_to_url
from .helpers import make_source_repo_cache

FILES_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'files'))


def _load_foo_dist_file():
    url = path_to_url(os.path.join(FILES_DIR, 'foo', 'distribution.yaml'))
    data = yaml.safe_load(load_url(url))
    return DistributionFile('foo', data), data


def test_distribution_file():
    dist_file, _ = _load_foo_dist_file()
    _validate_dist_file(dist_file)


def test_get_distribution_file():
    i = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml')))
    _validate_dist_file(get_distribution_file(i, 'foo'))
    assert len(get_distribution_files(i, 'foo')) == 1


def _validate_dist_file(dist_file):
    assert 'bar_repo' in dist_file.repositories
    assert dist_file.repositories['bar_repo'].release_repository.package_names == ['bar_repo']
    assert 'bar_repo' in dist_file.release_packages
    assert 'baz-repo' in dist_file.repositories
    assert set(dist_file.repositories['baz-repo'].release_repository.package_names) == {'baz_pkg1', 'baz_pkg2'}
    assert 'baz_pkg1' in dist_file.release_packages and 'baz_pkg2' in dist_file.release_packages


def test_distribution_release_resources():
    dist_file, _ = _load_foo_dist_file()
    calls = []

    def provider_none(dist_name, _repo, pkg_name, filepath='package.xml'):
        calls.append(('none', dist_name, pkg_name, filepath))
        return None

    def provider_mock(dist_name, _repo, pkg_name, filepath='package.xml'):
        calls.append(('mock', dist_name, pkg_name, filepath))
        return {
            ('bar_repo', 'package.xml'): '<package><name>bar_repo</name></package>',
            ('bar_repo', 'README.md'): '# bar_repo README',
            ('bar_repo', 'CHANGELOG.rst'): '0.1.2 changelog',
        }.get((pkg_name, filepath))

    dist = Distribution(dist_file, manifest_providers=[provider_none, provider_mock])
    assert dist.name == 'foo' and 'bar_repo' in dist.repositories

    assert dist.get_release_package_xml('bar_repo') == '<package><name>bar_repo</name></package>'
    assert dist.get_release_resource('bar_repo', 'README.md') == '# bar_repo README'
    assert dist.get_release_resource('bar_repo', 'CHANGELOG.rst') == '0.1.2 changelog'
    assert dist.get_release_resource('bar_repo', 'package.xml') == '<package><name>bar_repo</name></package>'

    call_count = len(calls)
    assert dist.get_release_package_xml('bar_repo') == '<package><name>bar_repo</name></package>'
    assert dist.get_release_resource('bar_repo', 'README.md') == '# bar_repo README'
    assert dist.get_release_resource('bar_repo', 'CHANGELOG.rst') == '0.1.2 changelog'
    assert len(calls) == call_count

    assert dist.get_release_resource('baz_pkg1', 'README.md') is None
    call_count_after_miss = len(calls)
    assert dist.get_release_resource('baz_pkg1', 'README.md') is None
    assert len(calls) == call_count_after_miss

    assert dist.get_release_package_xml('nonexistent_pkg') is None
    dist_file.repositories['baz-repo'].release_repository.version = None
    assert dist.get_release_package_xml('baz_pkg2') is None
    dist_file.repositories['baz-repo'].release_repository = None
    assert dist.get_release_package_xml('baz_pkg2') is None
    assert Distribution(dist_file, manifest_providers=[]).get_release_package_xml('bar_repo') is None


def test_distribution_source_resources():
    dist_file, _ = _load_foo_dist_file()
    source_calls = []
    repo_cache = make_source_repo_cache(
        ref='deadbeef1234567890', stars=10, description='Bar repo description', tags=['ros', 'bar'],
    )
    bar_xml = '<package><name>bar_repo</name><version>0.1.2</version></package>'
    repo_cache.add('bar_repo', 'bar_repo', bar_xml, 'package.xml')
    repo_cache.add('bar_repo', 'bar_repo', '# Source README', 'README.md')
    repo_cache.add('bar_repo', 'bar_repo', '0.1.2 source changelog', 'CHANGELOG.rst')

    def source_provider_none(repo):
        source_calls.append(('none', repo.name))
        return None

    def source_provider_mock(repo):
        source_calls.append(('mock', repo.name))
        return repo_cache if repo.name == 'bar_repo' else None

    dist = Distribution(dist_file, source_manifest_providers=[source_provider_none, source_provider_mock])
    assert dist.get_source_package_xml('bar_repo') == bar_xml

    assert dist.get_source_repo_resources('bar_repo') is repo_cache
    assert 'bar_repo' in dist.source_packages and '_ref' not in dist.source_packages and '_stars' not in dist.source_packages

    call_count = len(source_calls)
    assert dist.get_source_repo_package_xmls('bar_repo') is repo_cache
    assert len(source_calls) == call_count

    assert dist.get_source_package_xml('bar_repo') == bar_xml
    assert dist.get_source_resource('bar_repo', 'README.md') == '# Source README'
    assert dist.get_source_resource('bar_repo', 'CHANGELOG.rst') == '0.1.2 source changelog'
    assert dist.get_source_resource('bar_repo', 'package.xml') == bar_xml
    assert dist.get_source_resource('bar_repo', 'NONEXISTENT.txt') is None

    dist.source_packages['missing_in_cache'] = Package('missing_in_cache', 'bar_repo')
    assert dist.get_source_package_xml('missing_in_cache') is None
    dist.source_packages['baz_pkg1'] = Package('baz_pkg1', 'baz-repo')
    assert dist.get_source_package_xml('baz_pkg1') is None
    assert dist.get_source_package_xml('unknown_pkg') is None
    assert dist.get_source_repo_resources('release_only_repo') is None
    assert dist.get_source_repo_resources('unknown_repo') is None


def test_get_cached_distribution_resources():
    index = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml')))
    _, dist_file_data = _load_foo_dist_file()
    valid_pkg_xml = (
        '<?xml version="1.0" ?><package format="2"><name>bar_repo</name><version>0.1.2</version>'
        '<description>bar_repo desc</description><maintainer email="test@example.com">Test</maintainer>'
        '<license>BSD</license><depend>baz_pkg1</depend></package>'
    )
    launch_summary = {'launch/bar.launch.py': {'format': 'python', 'description': None, 'args': [], 'nodes': [], 'includes': []}}
    cache_data = {
        'type': 'cache', 'version': 3, 'name': 'foo', 'generated_at': '2026-04-01T10:20:30Z',
        'config': {
            'release_package_resources': {'package.xml': True, 'README.md': True, 'CHANGELOG.rst': True},
            'source_package_resources': {
                k: True for k in (
                    'package.xml', 'README.md', 'CHANGELOG.rst', 'launch_files', 'msg_files', 'srv_files',
                    'action_files', 'msg_definitions', 'srv_definitions', 'action_definitions',
                    'plugin_definitions', 'launch_summaries',
                )
            },
            'source_repo_metadata': {'last_commit_time': True, 'contributing': True, 'readme': True},
        },
        'release_platforms': dist_file_data.get('release_platforms'),
        'repositories': {rname: {'distribution': rspec, 'packages': {}} for rname, rspec in dist_file_data['repositories'].items()},
    }
    cache_data['repositories']['bar_repo']['metadata'] = {
        'ref': 'abcdef1234567890', 'last_commit_time': '2026-04-01T10:20:30Z',
        'contributing': '# Contributing to bar_repo', 'readme': '# Top-level bar_repo README',
    }
    cache_data['repositories']['bar_repo']['packages']['bar_repo'] = {
        'release': {'package.xml': valid_pkg_xml, 'README.md': '# Cached Release README', 'CHANGELOG.rst': 'Cached Release Changelog'},
        'source': {
            'package_path': '', 'package.xml': valid_pkg_xml,
            'README.md': '# Cached Source README', 'CHANGELOG.rst': 'Cached Source Changelog',
            'launch_files': ['launch/bar.launch.py'], 'msg_files': ['msg/Bar.msg'],
            'srv_files': ['srv/GetBar.srv'], 'action_files': ['action/DoBar.action'],
            'msg_definitions': {'msg/Bar.msg': 'int32 bar'},
            'srv_definitions': {'srv/GetBar.srv': '---\nint32 bar'},
            'action_definitions': {'action/DoBar.action': '---\n---'},
            'plugin_definitions': {'plugins.xml': '<?xml version="1.0" ?><library path="bar"/>'},
            'launch_summaries': launch_summary,
        },
    }
    cache = DistributionCache('foo', data=cache_data)
    dist = get_cached_distribution(index, 'foo', cache=cache, allow_lazy_load=False)

    assert dist.get_release_package_xml('bar_repo') == valid_pkg_xml
    assert dist.get_release_resource('bar_repo', 'README.md') == '# Cached Release README'
    assert dist.get_release_resource('bar_repo', 'CHANGELOG.rst') == 'Cached Release Changelog'
    assert dist.get_source_package_xml('bar_repo') == valid_pkg_xml
    for key, expected in (
        ('README.md', '# Cached Source README'),
        ('CHANGELOG.rst', 'Cached Source Changelog'),
        ('launch_files', ['launch/bar.launch.py']),
        ('msg_files', ['msg/Bar.msg']),
        ('srv_files', ['srv/GetBar.srv']),
        ('action_files', ['action/DoBar.action']),
        ('msg_definitions', {'msg/Bar.msg': 'int32 bar'}),
        ('srv_definitions', {'srv/GetBar.srv': '---\nint32 bar'}),
        ('action_definitions', {'action/DoBar.action': '---\n---'}),
        ('plugin_definitions', {'plugins.xml': '<?xml version="1.0" ?><library path="bar"/>'}),
        ('launch_summaries', launch_summary),
    ):
        assert dist.get_source_resource('bar_repo', key, require_crawled=True) == expected
    assert dist.get_source_repo_metadata('bar_repo', 'last_commit_time', require_crawled=True) == '2026-04-01T10:20:30Z'
    assert dist.get_source_repo_metadata('bar_repo', 'contributing', require_crawled=True) == '# Contributing to bar_repo'
    assert dist.get_source_repo_metadata('bar_repo', 'readme', require_crawled=True) == '# Top-level bar_repo README'
    assert dist.get_source_repo_resources('bar_repo').ref() == 'abcdef1234567890'

    assert DependencyWalker(dist).get_depends('bar_repo', 'build') == {'baz_pkg1'}
    assert SourceDependencyWalker(dist).get_depends('bar_repo', 'build') == {'baz_pkg1'}

    baz_cache = make_source_repo_cache(ref='1234567890abcdef', stars=77)
    baz_cache.add('baz_pkg1', 'baz_pkg1', valid_pkg_xml, 'package.xml')
    cache.source_repo_resources['baz-repo'] = baz_cache
    cache.distribution_file.source_packages = cache.get_source_packages()
    cache.config['source_repo_metadata']['stars'] = {'enabled': True}

    assert dist.get_source_repo_metadata('baz-repo', 'stars', require_crawled=True) == 77
    assert dist.get_source_repo_metadata('baz_pkg1', 'stars', require_crawled=True) == 77
    assert dist.get_source_repo_metadata('release_only_repo', 'stars', require_crawled=True) is None
    assert dist.get_source_repo_metadata('unknown_repo', 'stars', require_crawled=True) is None
    assert dist.get_release_resource('unknown_pkg', 'README.md', require_crawled=True) is None


def test_distribution_doc_repository_fallback():
    index = get_index(path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml')))
    _, dist_file_data = _load_foo_dist_file()
    dist_file_data['repositories']['soar_ros'] = {
        'doc': {'type': 'git', 'url': 'https://github.com/example-test/soar_ros.git', 'version': 'main'},
    }
    dist_file = DistributionFile('foo', dist_file_data)
    soar_xml = (
        '<?xml version="1.0" ?><package format="2"><name>soar_ros</name><version>0.2.0</version>'
        '<description>soar_ros desc</description><maintainer email="test@example.com">Test</maintainer>'
        '<license>BSD</license><depend>bar_repo</depend></package>'
    )
    soar_cache = make_source_repo_cache(
        ref='feedface1234567890', stars=25, description='SOAR ROS integration', tags=['ros2', 'soar'],
    )
    soar_cache.add('soar_ros', '', soar_xml, 'package.xml')
    soar_cache.add('soar_ros', '', '# soar_ros README', 'README.md')
    soar_cache.add('soar_ros', '', '0.2.0 changelog', 'CHANGELOG.rst')

    provider_calls = []

    def doc_fallback_provider(repo):
        provider_calls.append((repo.name, repo.url, repo.version))
        return soar_cache if repo.name == 'soar_ros' else None

    dist = Distribution(dist_file, source_manifest_providers=[doc_fallback_provider])
    assert dist.get_source_package_xml('soar_ros') == soar_xml
    assert provider_calls == [('soar_ros', 'https://github.com/example-test/soar_ros.git', 'main')]
    assert 'soar_ros' in dist.source_packages
    assert dist.get_source_resource('soar_ros', 'README.md') == '# soar_ros README'
    assert dist.get_source_resource('soar_ros', 'CHANGELOG.rst') == '0.2.0 changelog'
    assert dist.get_source_repo_metadata('soar_ros', 'stars') == 25
    assert dist.get_source_repo_metadata('soar_ros', 'description') == 'SOAR ROS integration'
    assert dist.get_source_repo_metadata('soar_ros', 'tags') == ['ros2', 'soar']

    # Offline cached distribution also resolves doc-only repositories
    cache_data = {
        'type': 'cache', 'version': 3, 'name': 'foo', 'generated_at': '2026-04-01T10:20:30Z',
        'config': {
            'source_package_resources': {'package.xml': True, 'README.md': True, 'CHANGELOG.rst': True},
            'source_repo_metadata': {'stars': True, 'description': True, 'tags': True},
        },
        'repositories': {rname: {'distribution': rspec, 'packages': {}} for rname, rspec in dist_file_data['repositories'].items()},
    }
    cache_data['repositories']['soar_ros']['metadata'] = {
        'ref': soar_cache.ref(), 'stars': 25, 'description': 'SOAR ROS integration', 'tags': ['ros2', 'soar'],
    }
    cache_data['repositories']['soar_ros']['packages']['soar_ros'] = {'source': dict(soar_cache.get_package_resources('soar_ros'))}
    cache_data['repositories']['bar_repo']['metadata'] = {'ref': 'abcdef1234567890'}
    cache_data['repositories']['bar_repo']['packages']['bar_repo'] = {
        'source': {
            'package_path': '',
            'package.xml': soar_xml.replace('<name>soar_ros</name>', '<name>bar_repo</name>').replace('<depend>bar_repo</depend>', ''),
        },
    }
    cached_dist = get_cached_distribution(index, 'foo', cache=DistributionCache('foo', data=cache_data), allow_lazy_load=False)
    assert cached_dist.is_source_resource_crawled('package.xml', pkg_name='soar_ros') is True
    assert cached_dist.is_source_resource_crawled('README.md', pkg_name='soar_ros') is True
    assert cached_dist.is_source_metadata_crawled('stars', repo_name='soar_ros') is True
    assert cached_dist.get_source_package_xml('soar_ros', require_crawled=True) == soar_xml
    assert cached_dist.get_source_resource('soar_ros', 'README.md', require_crawled=True) == '# soar_ros README'
    assert cached_dist.get_source_resource('soar_ros', 'CHANGELOG.rst', require_crawled=True) == '0.2.0 changelog'
    assert cached_dist.get_source_repo_metadata('soar_ros', 'stars', require_crawled=True) == 25
    assert SourceDependencyWalker(cached_dist).get_depends('soar_ros', 'build') == {'bar_repo'}

    no_fallback_cache = DistributionCache(
        'foo', distribution_file_data=dist_file_data,
        config={'fallback_src_to_doc': False, 'source_package_resources': {'package.xml': True}},
    )
    assert get_cached_distribution(index, 'foo', cache=no_fallback_cache, allow_lazy_load=True).get_source_repo_resources('soar_ros') is None


def test_distribution_provider_chain_optional_permanent_and_cache_miss():
    import pytest
    from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
    from rosdistro.manifest_provider.cache import CachedManifestProvider
    from .helpers import MemoryProvider
    dist_file, dist_data = _load_foo_dist_file()
    u_ok, u_perm = MemoryProvider({'package.xml': '<p/>'}), MemoryProvider({})
    u_perm.accepts = lambda _r: (_ for _ in ()).throw(PermanentManifestError('no tag'))
    skip_mp = lambda *a: (_ for _ in ()).throw(SkipManifestProvider('not tar'))
    never_mp = lambda *a: (_ for _ in ()).throw(AssertionError('must not run'))
    d1 = Distribution(dist_file, manifest_providers=[u_ok, never_mp, skip_mp])
    assert d1.get_release_resource('bar_repo', 'README.md') is None
    assert d1.get_release_resources('bar_repo', ('package.xml', 'README.md')) == {'package.xml': '<p/>', 'README.md': None}
    with pytest.raises(PermanentManifestError, match='no tag'):
        Distribution(dist_file, manifest_providers=[u_perm, never_mp, skip_mp]).get_release_resources('bar_repo', ('package.xml', 'README.md'))
    cache = DistributionCache('foo', distribution_file_data=dist_data)
    cache.release_resources['bar_repo'] = {'package.xml': '<cached/>', 'CHANGELOG.rst': None}
    fb_calls = []
    fb = lambda _d, _r, _p, fp='package.xml': (fb_calls.append(fp), {'README.md': '# fb'}.get(fp))[1]
    assert Distribution(dist_file, manifest_providers=[CachedManifestProvider(cache, None), fb]).get_release_resources(
        'bar_repo', ('package.xml', 'README.md', 'CHANGELOG.rst')
    ) == {'package.xml': '<?xml version="1.0" ?><cached/>', 'README.md': '# fb', 'CHANGELOG.rst': None}
    assert fb_calls == ['README.md']
    assert Distribution(dist_file, manifest_providers=[
        lambda *a: (_ for _ in ()).throw(RuntimeError('transient')),
        lambda _d, _r, _p, fp='package.xml': '<ok/>' if fp == 'package.xml' else None,
    ]).get_release_resources('bar_repo', ('package.xml', 'README.md')) == {'package.xml': '<ok/>', 'README.md': None}
    with pytest.raises(PermanentManifestError, match='gone'):
        Distribution(dist_file, source_manifest_providers=[lambda _r: (_ for _ in ()).throw(PermanentManifestError('gone')), never_mp]).get_source_repo_resources('bar_repo')
    with pytest.raises(RuntimeError, match='boom'):
        Distribution(dist_file, source_manifest_providers=[lambda _r: (_ for _ in ()).throw(RuntimeError('boom')), skip_mp]).get_source_repo_resources('bar_repo')
