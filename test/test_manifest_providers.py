# -*- coding: utf-8 -*-

import json
import os
import re
import subprocess
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from rosdistro.distribution_cache import CacheConfig, DistributionCache
from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
from rosdistro.manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider
from rosdistro.manifest_provider.git import _temp_git_clone, git_manifest_provider, git_source_manifest_provider
import rosdistro.manifest_provider.github
from rosdistro.manifest_provider.gitlab import gitlab_manifest_provider, gitlab_source_manifest_provider
from rosdistro.manifest_provider.sanitize import (
    get_truncation_entry,
    sanitize_xml,
    set_truncation_entry,
    truncate_doc_with_metadata,
)
import rosdistro.manifest_provider.tar
from rosdistro.manifest_provider.tar import tar_manifest_provider, tar_source_manifest_provider
from rosdistro.manifest_provider.tree import list_local_repo_files, partition_package_tree
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.source_repository_specification import SourceRepositorySpecification
from rosdistro.vcs import Git

from . import path_to_url
from .helpers import (
    MemoryProvider,
    build_tar_bytes,
    init_git_repo,
    make_gitlab_urlopen,
    make_source_repo_cache,
    mock_http_response,
    pkg_xml,
    src_repo,
)

_SAMPLE_GITLAB_PACKAGE_XML = pkg_xml('ros2trace_analysis', '1.0.3', fmt=2)
_SAMPLE_TAR_PACKAGE_XML = pkg_xml('genmsg', '0.5.16', fmt=2)


# ---------------------------------------------------------------------------
# Original live network tests
# ---------------------------------------------------------------------------


@pytest.mark.network
def test_bitbucket():
    assert '</package>' in bitbucket_manifest_provider('indigo', _rospeex_release_repo(), 'rospeex_msgs')


@pytest.mark.network
def test_gitlab():
    assert '</package>' in gitlab_manifest_provider('foxy', _tracetools_analysis_release_repo(), 'tracetools_analysis')


def test_cached():
    class FakeDistributionCache:
        release_package_xmls = {}
        release_resources = {}
    calls = []

    def fake_provider(_dist, _repo, pkg, filepath='package.xml'):
        calls.append((pkg, filepath))
        return pkg_xml(pkg, '0.5.11', fmt=2)

    cache = CachedManifestProvider(FakeDistributionCache(), [fake_provider])
    assert '</package>' in cache('melodic', _genmsg_release_repo(), 'genmsg')
    assert '</package>' in cache('melodic', _genmsg_release_repo(), 'genmsg')
    assert calls == [('genmsg', 'package.xml')]


@pytest.mark.network
def test_git():
    assert '</package>' in git_manifest_provider('melodic', _genmsg_release_repo(), 'genmsg')


def test_git_legacy(tmp_path):
    repo_dir = init_git_repo(tmp_path / 'genmsg_rel', {'package.xml': pkg_xml('genmsg', '0.5.11', fmt=2)})
    subprocess.run(['git', 'tag', 'release/melodic/genmsg/0.5.11-0'], cwd=repo_dir, check=True)
    rel_repo = ReleaseRepositorySpecification('genmsg', {
        'url': path_to_url(str(repo_dir)),
        'tags': {'release': 'release/melodic/{package}/{version}'},
        'version': '0.5.11-0',
    })
    Git._client_version = '1.7.0'
    try:
        assert '</package>' in git_manifest_provider('melodic', rel_repo, 'genmsg')
    finally:
        Git._client_version = None


@pytest.mark.network
def test_github():
    assert '</package>' in rosdistro.manifest_provider.github.github_manifest_provider('melodic', _genmsg_release_repo(), 'genmsg')


@pytest.mark.network
def test_tar():
    assert '</package>' in tar_manifest_provider('melodic', _genmsg_release_tarball(), 'genmsg')


@pytest.mark.network
def test_git_source():
    repo_cache = git_source_manifest_provider(_genmsg_source_repo())
    assert repo_cache.ref() == 'a189fc78558e7276df59d2961cfe4f8b4de08a8b'
    assert repo_cache['genmsg'][0] == ''
    assert '<version>0.5.11</version>' in repo_cache['genmsg'][1]


def mock_get_url_contents(req):
    haystack = req if isinstance(req, str) else req.get_full_url()
    if re.search('.*package.xml$', haystack) is not None:
        fname = 'test/github-genmsg-package.xml'
    elif '/commits/' in haystack:
        return 'a189fc78558e7276df59d2961cfe4f8b4de08a8b'
    elif re.search(r'.*/repos/[^/]+/[^/]+$', haystack) is not None:
        return '{"stargazers_count": 42}'
    else:
        fname = 'test/github-tree-data.json'
    with open(fname, 'r') as infp:
        return infp.read()


@patch('rosdistro.manifest_provider.github._get_url_contents', mock_get_url_contents)
def test_github_source():
    repo_cache = rosdistro.manifest_provider.github.github_source_manifest_provider(_genmsg_source_repo())
    assert repo_cache.ref() == 'a189fc78558e7276df59d2961cfe4f8b4de08a8b'
    assert repo_cache['genmsg'][0] == ''
    assert '<version>0.5.11</version>' in repo_cache['genmsg'][1]
    assert repo_cache.get_metadata('stars') == 42


@pytest.mark.network
def test_gitlab_source():
    repo_cache = gitlab_source_manifest_provider(
        _tracetools_analysis_source_repo(),
        filepaths=('package.xml',),
        metadata=('stars',),
    )
    assert repo_cache.ref() == 'cd30853005ef3a591cb8594b4aa49f9ef400d30f'
    assert repo_cache['ros2trace_analysis'][0] == 'ros2trace_analysis'
    assert '<version>1.0.3</version>' in repo_cache['ros2trace_analysis'][1]
    assert type(repo_cache.get_metadata('stars')) is int


def test_git_source_multi(tmp_path):
    repo_dir = init_git_repo(tmp_path / 'ros_multi', {
        'core/roslib/package.xml': pkg_xml('roslib', '1.14.0', fmt=2),
        'tools/rosclean/package.xml': pkg_xml('rosclean', '1.14.0', fmt=2),
    })
    repo = SourceRepositorySpecification('ros', {'url': path_to_url(str(repo_dir)), 'version': 'main'})
    repo_cache = git_source_manifest_provider(repo)
    assert repo_cache.ref() and repo_cache['roslib'][0] == 'core/roslib'
    assert repo_cache['rosclean'][0] == 'tools/rosclean'


@pytest.mark.network
def test_tar_source():
    repo_cache = tar_source_manifest_provider(_genmsg_source_tarball())
    assert repo_cache.ref() is None
    assert repo_cache['genmsg'][0] == 'genmsg-0.5.16'
    assert '<version>0.5.16</version>' in repo_cache['genmsg'][1]


# ---------------------------------------------------------------------------
# Offline provider, sanitization, git fallback, and truncation tests
# ---------------------------------------------------------------------------


def test_gitlab_and_tar_mocked_docs_missing_and_filepaths():
    called_urls = []
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=lambda req, timeout=None: (called_urls.append(req.get_full_url()), mock_http_response(_SAMPLE_GITLAB_PACKAGE_XML))[1]), \
            patch('rosdistro.manifest_provider.gitlab.logger') as mock_logger:
        assert '<version>1.0.3</version>' in gitlab_manifest_provider('foxy', _tracetools_analysis_release_repo(), 'tracetools_analysis')
        assert any('repository/files/package.xml/raw' in u for u in called_urls)
        mock_logger.debug.assert_called()
        mock_logger.warn.assert_not_called()
        called_urls.clear()
        assert gitlab_manifest_provider('foxy', _tracetools_analysis_release_repo(), 'tracetools_analysis', filepath='docs/README.md') == _SAMPLE_GITLAB_PACKAGE_XML
        assert any('repository/files/docs%2FREADME.md/raw' in u for u in called_urls)

    with pytest.raises(RuntimeError):
        gitlab_manifest_provider('melodic', _genmsg_release_repo(), 'genmsg')

    long_changelog = '\n'.join('Changelog line %d' % i for i in range(1, 121))
    readme_text = '# ros2trace_analysis\nSome documentation   \n'
    gl_files = {
        'ros2trace_analysis/package.xml': _SAMPLE_GITLAB_PACKAGE_XML,
        'ros2trace_analysis/test/nested_pkg/package.xml': pkg_xml('nested', fmt=2),
        'ros2trace_analysis/CHANGELOG.rst': long_changelog,
        'ros2trace_analysis/README.md': readme_text,
    }
    gl_urlopen = make_gitlab_urlopen(
        gl_files, sha='cd30853005ef3a591cb8594b4aa49f9ef400d30f',
        project_encoded='ros-tracing%2Ftracetools_analysis',
        project_info={'star_count': 17, 'description': 'Tools for analysing trace data', 'tag_list': ['ros2', 'tracing']},
    )
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_urlopen):
        rc = gitlab_source_manifest_provider(_tracetools_analysis_source_repo())
        assert rc.ref() == 'cd30853005ef3a591cb8594b4aa49f9ef400d30f'
        assert (rc.get_metadata('stars'), rc.get_metadata('description'), rc.get_metadata('tags')) == (17, 'Tools for analysing trace data', ['ros2', 'tracing'])
        assert list(rc.keys()) == ['ros2trace_analysis'] and rc.get_package_resources('ros2trace_analysis')['CHANGELOG.rst'] == long_changelog

        class FakeCache:
            def __init__(self, config):
                self.config, self.release_resources, self.source_repo_resources = config, {}, {}

        c100 = CachedSourceManifestProvider(FakeCache(CacheConfig.extended()), [gitlab_source_manifest_provider])(_tracetools_analysis_source_repo())
        assert len(c100.get_package_resources('ros2trace_analysis')['CHANGELOG.rst'].splitlines()) == 100
        assert c100.get_resource_truncation('ros2trace_analysis', 'CHANGELOG.rst') == {'kept_lines': 100, 'total_lines': 120}
        assert c100.get_package_resources('ros2trace_analysis')['README.md'] == '# ros2trace_analysis\nSome documentation'

        c150 = CachedSourceManifestProvider(FakeCache(CacheConfig({'source_package_resources': {'CHANGELOG.rst': {'max_lines': 150}}})), [gitlab_source_manifest_provider])(_tracetools_analysis_source_repo())
        assert len(c150.get_package_resources('ros2trace_analysis')['CHANGELOG.rst'].splitlines()) == 120 and c150.get_resource_truncation('ros2trace_analysis', 'CHANGELOG.rst') is None

        xml_only = gitlab_source_manifest_provider(_tracetools_analysis_source_repo(), filepaths=['package.xml'])
        assert 'CHANGELOG.rst' not in xml_only.get_package_resources('ros2trace_analysis') and 'README.md' not in xml_only.get_package_resources('ros2trace_analysis')

    # Tarball release missing package.xml + tarball source root package_path '' & filepaths filtering
    rel_tar = build_tar_bytes({
        'genmsg-release-release-melodic-genmsg-0.5.16-1/package.xml': _SAMPLE_TAR_PACKAGE_XML,
        'genmsg-release-release-melodic-genmsg-0.5.16-1/README.md': '# genmsg release\n',
    })
    with patch('rosdistro.manifest_provider.tar.urlopen', side_effect=lambda *a, **kw: mock_http_response(rel_tar)):
        assert '<version>0.5.16</version>' in tar_manifest_provider('melodic', _genmsg_release_tarball(), 'genmsg')
        assert tar_manifest_provider('melodic', _genmsg_release_tarball(), 'genmsg', filepath='README.md') == '# genmsg release\n'
        assert tar_manifest_provider('melodic', _genmsg_release_tarball(), 'genmsg', filepath='CHANGELOG.rst') is None
        with pytest.raises(RuntimeError, match='Could not find'):
            tar_manifest_provider('melodic', _genmsg_release_tarball(), 'nonexistent_pkg', filepath='package.xml')

    root_tar = build_tar_bytes({'package.xml': _SAMPLE_TAR_PACKAGE_XML})
    with patch('rosdistro.manifest_provider.tar.urlopen', side_effect=lambda *a, **kw: mock_http_response(root_tar)):
        t_rc = tar_source_manifest_provider(_genmsg_source_tarball(), filepaths=['CHANGELOG.rst', 'README.md'])
        assert t_rc['genmsg'][0] == '' and 'README.md' not in t_rc.get_package_resources('genmsg')


def test_sanitize():
    assert '<a>abc</a>' in sanitize_xml('<a>ab<!-- comment -->c</a>')
    assert '<a><b/><c>ab c</c></a>' in sanitize_xml('<a><b> </b>  <c>  ab  c  </c></a>')
    assert '<a>français</a>' in sanitize_xml('<a> français  </a>')
    assert '<a><empty/></a>' in sanitize_xml('<a> <empty> <!-- comment --> </empty> </a>')


def test_github_404_no_git_fallback_and_root_rosindex_ignore():
    repo = _genmsg_release_repo()
    with patch.object(repo, 'has_remote_tag', return_value=True), \
            patch('rosdistro.manifest_provider.github._get_url_contents', side_effect=lambda u: (_ for _ in ()).throw(HTTPError(u, 404, 'Not Found', {}, None))):
        assert rosdistro.manifest_provider.github.github_manifest_provider('melodic', repo, 'genmsg', filepath='README.md') is None

    class FakeDistributionCache:
        release_resources = {'genmsg': {'package.xml': '<package/>'}}

    dc = FakeDistributionCache()
    git_mock = MagicMock(side_effect=AssertionError('Should not fall back to git_manifest_provider'))
    github_calls = []

    def fake_github_mp(_dist, _repo, pkg_name, filepath='package.xml'):
        github_calls.append((pkg_name, filepath))
        return None

    cached_mp = CachedManifestProvider(dc, [fake_github_mp, git_mock])
    assert cached_mp('melodic', repo, 'genmsg', 'README.md') is None
    assert dc.release_resources['genmsg']['README.md'] is None and len(github_calls) == 1
    assert cached_mp('melodic', repo, 'genmsg', 'README.md') is None and len(github_calls) == 1

    # Repo-root .rosindex_ignore skips indexing all packages
    def fake_ignored_url(req):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return 'a' * 40
        if '/git/trees/' in url:
            return json.dumps({'sha': '1' * 40, 'truncated': False, 'tree': [{'path': '.rosindex_ignore', 'type': 'blob'}, {'path': 'pkg_a/package.xml', 'type': 'blob'}]})
        return '{}'

    with patch('rosdistro.manifest_provider.github._get_url_contents', side_effect=fake_ignored_url):
        assert list(rosdistro.manifest_provider.github.github_source_manifest_provider(_genmsg_source_repo()).keys()) == []


def test_git_and_tar_nested_package_path_posix(tmp_path):
    roslib_xml = pkg_xml('roslib', '1.14.0', fmt=2)
    repo_dir = init_git_repo(
        tmp_path / 'ros_repo',
        {'core/roslib/package.xml': roslib_xml, 'core/roslib/README.md': '# roslib\n'},
        branch='kinetic-devel',
    )
    local_source_repo = src_repo(path_to_url(str(repo_dir)), version='kinetic-devel', name='ros')
    tar_bytes = build_tar_bytes({'core/roslib/package.xml': roslib_xml, 'core/roslib/README.md': '# roslib\n'})

    with patch('rosdistro.manifest_provider.tar.urlopen', side_effect=lambda *a, **kw: mock_http_response(tar_bytes)):
        git_cache = git_source_manifest_provider(local_source_repo)
        tar_cache = tar_source_manifest_provider(_genmsg_source_tarball())
        assert git_cache.ref()
        for c in (git_cache, tar_cache):
            assert c.get_package_resources('roslib')['package_path'] == 'core/roslib' and c['roslib'][0] == 'core/roslib'
            assert c.get_package_resources('roslib')['README.md'] == '# roslib\n'
            assert c.get_data(version=3)['roslib']['package_path'] == 'core/roslib'
            assert c.get_data(version=2)['roslib'][0] == 'core/roslib'

    class _FakeWinOs:
        sep = '\\'
        walk = staticmethod(os.walk)

        class _Path:
            __getattr__ = staticmethod(lambda name: getattr(os.path, name))
            relpath = staticmethod(lambda p, start: os.path.relpath(p, start).replace('/', '\\'))

        path = _Path()

    with patch('rosdistro.manifest_provider.tree.os', _FakeWinOs):
        rel_files = list_local_repo_files(str(repo_dir))
        assert 'core/roslib/package.xml' in rel_files and all('\\' not in f for f in rel_files)
        assert partition_package_tree(rel_files)[0] == ['core/roslib']


def test_temp_git_clone_shallow_fallback_and_single_slash_file_url(tmp_path):
    repo_dir = init_git_repo(tmp_path / 'ros_repo', {'package.xml': pkg_xml('roslib', '0.1.0', fmt=2)}, branch='kinetic-devel')
    git = Git(cwd=str(repo_dir))
    c1_sha = git.command('rev-parse', 'HEAD')['output'].strip()

    (repo_dir / 'package.xml').write_text(pkg_xml('roslib', '1.0.0', fmt=2))
    assert git.command('config', 'user.email', 'test@example.com')['returncode'] == 0
    assert git.command('config', 'user.name', 'Test User')['returncode'] == 0
    assert git.command('add', '.')['returncode'] == 0
    assert git.command('commit', '-m', 'Second commit')['returncode'] == 0
    c2_sha = git.command('rev-parse', 'HEAD')['output'].strip()
    assert git.command('tag', 'release/kinetic/roslib/1.0.0-1')['returncode'] == 0

    url = path_to_url(str(repo_dir))
    assert url.startswith('file:///')

    orig_command = Git.command
    clone_calls = []

    def fail_shallow_clone(self, *args):
        if args and args[0] == 'clone':
            clone_calls.append(args)
            if '--depth' in args:
                open(os.path.join(self.cwd, 'stale_file'), 'w').write('partial')
                return {'cmd': 'git clone', 'cwd': self.cwd, 'output': '', 'error': 'fatal: dumb http', 'returncode': 128}
        return orig_command(self, *args)

    source_repo = src_repo(url, version='kinetic-devel', name='ros')
    release_repo = ReleaseRepositorySpecification('roslib', {
        'tags': {'release': 'release/kinetic/{package}/{version}'}, 'url': url, 'version': '1.0.0-1',
    })
    with patch.object(Git, 'command', fail_shallow_clone):
        with _temp_git_clone(url, 'kinetic-devel') as cloned_path:
            assert os.path.exists(os.path.join(cloned_path, 'package.xml'))
            assert not os.path.exists(os.path.join(cloned_path, 'stale_file'))
        assert not os.path.exists(cloned_path)
        assert len(clone_calls) == 2 and '--depth' in clone_calls[0]
        assert clone_calls[0][:3] == ('clone', '-c', 'core.symlinks=false')
        assert clone_calls[1] == ('clone', '-c', 'core.symlinks=false', url, '.')

        clone_calls.clear()
        src_cache = git_source_manifest_provider(source_repo)
        assert src_cache.ref() == c2_sha and '<version>1.0.0</version>' in src_cache['roslib'][1] and len(clone_calls) == 2

        clone_calls.clear()
        assert '<version>1.0.0</version>' in git_manifest_provider('kinetic', release_repo, 'roslib') and len(clone_calls) == 2

    short_sha_cache = git_source_manifest_provider(src_repo(url, version=c1_sha[:7], name='ros'))
    assert short_sha_cache.ref() == c1_sha and '<version>0.1.0</version>' in short_sha_cache['roslib'][1]

    single_slash_repo = src_repo('file:/' + repo_dir.as_posix().lstrip('/'), version='kinetic-devel', name='ros')
    single_slash_cache = git_source_manifest_provider(single_slash_repo)
    assert single_slash_cache.ref() == c2_sha and single_slash_repo.remote_refs['refs/heads/kinetic-devel'] == c2_sha

    with pytest.raises(RuntimeError, match='Could not checkout ref "nonexistent-branch"'):
        git_source_manifest_provider(src_repo(url, version='nonexistent-branch', name='ros'))


def test_structured_truncation_sanitize_and_provider_caching():
    doc_185 = '\n'.join(f'Line {i}' for i in range(1, 186)) + '   \n\n'
    text_100, meta_100 = truncate_doc_with_metadata(doc_185, max_length=100)
    assert 'Truncated content' not in text_100 and text_100.splitlines() == [f'Line {i}' for i in range(1, 101)]
    assert meta_100 == {'kept_lines': 100, 'total_lines': 185}
    assert truncate_doc_with_metadata(doc_185, max_length=0) == ('', {'kept_lines': 0, 'total_lines': 185})
    assert truncate_doc_with_metadata('', max_length=0) == ('', None)
    assert truncate_doc_with_metadata(None, max_length=100) == (None, None)

    doc_40 = '\n'.join(f'Line {i}' for i in range(1, 41))
    assert truncate_doc_with_metadata(doc_40, max_length=100)[1] is None
    assert truncate_doc_with_metadata('\n'.join(f'Line {i}' for i in range(1, 101)), max_length=100)[1] is None
    assert truncate_doc_with_metadata(doc_185, max_length=None)[1] is None

    container = {}
    set_truncation_entry(container, 'README.md', meta_100)
    assert get_truncation_entry(container, 'README.md') == meta_100
    set_truncation_entry(container, 'README.md', None)
    assert '_truncation' not in container

    demo_xml = pkg_xml('demo', fmt=2)
    rel_repo = ReleaseRepositorySpecification('demo', {
        'packages': ['demo'], 'tags': {'release': 'release/rolling/{package}/{version}'},
        'url': 'https://example.com/demo-release.git', 'version': '1.0.0-1',
    })
    files_map = {'package.xml': demo_xml, 'README.md': doc_185, 'CHANGELOG.rst': doc_40}
    empty_dist = {'type': 'distribution', 'version': 2, 'repositories': {}}

    cache = DistributionCache('rolling', distribution_file_data=empty_dist, config=CacheConfig.extended())
    cached_rel = CachedManifestProvider(cache, [MemoryProvider(files_map)])
    assert cached_rel('rolling', rel_repo, 'demo', 'README.md') == text_100
    assert cached_rel('rolling', rel_repo, 'demo', 'CHANGELOG.rst') == doc_40
    assert cached_rel('rolling', rel_repo, 'demo', 'MISSING.md') is None
    assert cache.release_resources['demo']['_truncation'] == {'README.md': meta_100}
    assert cached_rel('rolling', rel_repo, 'demo', 'README.md') == text_100
    assert cache.release_resources['demo']['_truncation'] == {'README.md': meta_100}

    cache_batched = DistributionCache('rolling', distribution_file_data=empty_dist, config=CacheConfig.extended())
    provider_batch = MemoryProvider(files_map)
    cached_batch = CachedManifestProvider(cache_batched, [provider_batch])
    res_batch = cached_batch.fetch_many('rolling', rel_repo, 'demo', ('package.xml', 'README.md', 'CHANGELOG.rst', 'NOTES.md'))
    assert res_batch['README.md'] == text_100 and res_batch['CHANGELOG.rst'] == doc_40 and res_batch['NOTES.md'] is None
    assert cache_batched.release_resources['demo']['_truncation'] == {'README.md': meta_100}
    reads_after_cold = len(provider_batch.read_paths)
    assert cached_batch.fetch_many('rolling', rel_repo, 'demo', ('package.xml', 'README.md', 'CHANGELOG.rst'))['README.md'] == text_100
    assert len(provider_batch.read_paths) == reads_after_cold

    demo_src = src_repo('https://example.com/demo.git', name='demo_repo')
    raw_rc = make_source_repo_cache(ref='deadbeef', stars=7, readme=doc_185, contributing=doc_40)
    raw_rc.add('demo', '', demo_xml, 'package.xml')
    raw_rc.add('demo', '', doc_185, 'README.md')
    raw_rc.add('demo', '', doc_40, 'CHANGELOG.rst')
    src_calls = []

    def fake_src_mp(repo, filepaths=None, metadata=None):
        src_calls.append(repo.name)
        return raw_rc

    rc1 = CachedSourceManifestProvider(cache_batched, [fake_src_mp])(demo_src)
    assert src_calls == ['demo_repo']
    assert rc1.get_metadata_truncation('readme') == meta_100 and rc1.get_metadata_truncation('contributing') is None
    assert rc1.get_resource_truncation('demo', 'README.md') == meta_100 and rc1.get_resource_truncation('demo', 'CHANGELOG.rst') is None
    assert 'truncation' not in rc1.get_all_metadata() and '_truncation' not in rc1.get_all_metadata()

    rc2 = CachedSourceManifestProvider(cache_batched, [fake_src_mp])(demo_src)
    assert src_calls == ['demo_repo'] and rc2.get_metadata_truncation('readme') == meta_100 and rc2.get_resource_truncation('demo', 'README.md') == meta_100


def test_git_provider_blocks_symlinks_traversal_and_cred_poisoning(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from rosdistro.manifest_provider import PermanentManifestError

    secret = tmp_path / 'secret.txt'
    secret.write_text('TOP_SECRET_VALUE')
    repo_dir = init_git_repo(tmp_path / 'evil_repo', {'package.xml': pkg_xml('pkg_a', '1.0.0', fmt=2)})
    os.symlink(str(secret), repo_dir / 'README.md')
    os.symlink('.git/config', repo_dir / 'CHANGELOG.rst')
    env = dict(os.environ, GIT_AUTHOR_NAME='T', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='T', GIT_COMMITTER_EMAIL='t@t')
    for cmd in (['git', 'add', '.'], ['git', 'commit', '-m', 'links'], ['git', 'tag', 'release/rolling/pkg_a/1.0.0-1']):
        subprocess.run(cmd, cwd=repo_dir, check=True, env=env)
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo_dir, text=True).strip()
    url = path_to_url(str(repo_dir))
    rel = ReleaseRepositorySpecification('pkg_a', {'url': url, 'version': '1.0.0-1', 'tags': {'release': 'release/rolling/{package}/{version}'}})
    src = src_repo(url, version='main', name='evil')

    for ref in ('main', sha):
        with _temp_git_clone(url, ref) as cloned:
            assert not os.path.islink(os.path.join(cloned, 'README.md')) and 'TOP_SECRET_VALUE' not in open(os.path.join(cloned, 'README.md')).read()
    for bad in ('../secret.txt', 'sub/../../secret.txt', '.git/config', '/etc/passwd'):
        assert git_manifest_provider('rolling', rel, 'pkg_a', bad) is None
    assert 'TOP_SECRET_VALUE' not in (git_manifest_provider('rolling', rel, 'pkg_a', 'README.md') or '') and '[core]' not in (git_manifest_provider('rolling', rel, 'pkg_a', 'CHANGELOG.rst') or '')
    data_str = str(git_source_manifest_provider(src, filepaths=('README.md', 'CHANGELOG.rst'), metadata=()).get_data(version=3))
    assert 'TOP_SECRET_VALUE' not in data_str and '[core]' not in data_str

    raw_clone = contextmanager(lambda _u, _r: (yield str(repo_dir)))
    with patch('rosdistro.manifest_provider.git._temp_git_clone', raw_clone):
        assert git_manifest_provider('rolling', rel, 'pkg_a', 'README.md') is None and git_manifest_provider('rolling', rel, 'pkg_a', 'CHANGELOG.rst') is None
        rc_raw = git_source_manifest_provider(src, filepaths=('README.md', 'CHANGELOG.rst'), metadata=())
        assert 'README.md' not in rc_raw.get_package_resources('pkg_a') and 'CHANGELOG.rst' not in rc_raw.get_package_resources('pkg_a')

    for tok, gte, res, target_url in (
        ('tok', True, {'returncode': 128, 'error': 'fatal: terminal prompts disabled'}, 'https://github.com/org/priv.git'),
        (None, False, {'returncode': 124, 'timed_out': True, 'error': 'fatal: terminal prompts disabled'}, 'https://example.com/r.git'),
    ):
        monkeypatch.setenv('GITHUB_TOKEN', tok) if tok else monkeypatch.delenv('GITHUB_TOKEN', raising=False)
        with patch('rosdistro.manifest_provider.git.Git.version_gte', return_value=gte), patch('rosdistro.manifest_provider.git.Git.command', return_value=res) as mc:
            with pytest.raises(RuntimeError) as exc:
                with _temp_git_clone(target_url, 'main'):
                    pass
            assert not isinstance(exc.value, PermanentManifestError) and mc.call_count == 1


def _genmsg_release_repo():
    return ReleaseRepositorySpecification('genmsg', {'url': 'https://github.com/ros-gbp/genmsg-release.git', 'tags': {'release': 'release/melodic/{package}/{version}'}, 'version': '0.5.11-0'})


def _genmsg_release_tarball():
    return ReleaseRepositorySpecification('genmsg', {'url': 'https://github.com/ros-gbp/genmsg-release/archive/release/melodic/genmsg/0.5.16-1.tar.gz', 'tags': {'release': '{package}-release-release-melodic-{package}-{version}'}, 'version': '0.5.16-1', 'type': 'tar'})


def _genmsg_source_repo():
    return SourceRepositorySpecification('genmsg', {'url': 'https://github.com/ros/genmsg.git', 'version': '0.5.11'})


def _genmsg_source_tarball():
    return SourceRepositorySpecification('genmsg', {'url': 'https://github.com/ros/genmsg/archive/0.5.16.tar.gz', 'type': 'tar'})


def _rospeex_release_repo():
    return ReleaseRepositorySpecification('rospeex', {'packages': ['rospeex', 'rospeex_msgs'], 'tags': {'release': 'release/indigo/{package}/{version}'}, 'url': 'https://bitbucket.org/rospeex/rospeex-release.git', 'version': '2.14.7-0'})


def _tracetools_analysis_release_repo():
    return ReleaseRepositorySpecification('tracetools_analysis', {'packages': ['ros2trace_analysis', 'tracetools_analysis'], 'tags': {'release': 'release/foxy/{package}/{version}'}, 'url': 'https://gitlab.com/ros-tracing/tracetools_analysis-release.git', 'version': '1.0.3-1'})


def _tracetools_analysis_source_repo():
    return SourceRepositorySpecification('tracetools_analysis', {'url': 'https://gitlab.com/ros-tracing/tracetools_analysis.git', 'version': '1.0.3'})
