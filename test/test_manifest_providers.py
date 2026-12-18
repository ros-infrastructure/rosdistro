# -*- coding: utf-8 -*-

import os
import subprocess
from unittest.mock import patch

import pytest

from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
from rosdistro.manifest_provider.cache import CachedManifestProvider
from rosdistro.manifest_provider.git import _temp_git_clone, git_manifest_provider, git_source_manifest_provider
import rosdistro.manifest_provider.github
from rosdistro.manifest_provider.gitlab import gitlab_manifest_provider, gitlab_source_manifest_provider
from rosdistro.manifest_provider.sanitize import sanitize_xml
import rosdistro.manifest_provider.tar
from rosdistro.manifest_provider.tar import tar_manifest_provider, tar_source_manifest_provider
from rosdistro.manifest_provider.tree import list_local_repo_files, partition_package_tree
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.source_repository_specification import SourceRepositorySpecification
from rosdistro.vcs import Git

from . import path_to_url
from .helpers import build_tar_bytes, init_git_repo, mock_http_response, pkg_xml, src_repo


@pytest.mark.network
def test_bitbucket():
    assert '</package>' in bitbucket_manifest_provider('indigo', _rospeex_release_repo(), 'rospeex_msgs')


@pytest.mark.network
def test_gitlab():
    assert '</package>' in gitlab_manifest_provider('foxy', _tracetools_analysis_release_repo(), 'tracetools_analysis')


def test_cached():
    class FakeDistributionCache(object):
        def __init__(self):
            self.release_package_xmls = {}
    calls = []

    def fake_provider(_dist, _repo, pkg):
        calls.append(pkg)
        return pkg_xml(pkg, '0.5.11', fmt=2)

    dc = FakeDistributionCache()
    cache = CachedManifestProvider(dc, [fake_provider])
    assert '</package>' in cache('melodic', _genmsg_release_repo(), 'genmsg')
    assert '</package>' in cache('melodic', _genmsg_release_repo(), 'genmsg')
    assert calls == ['genmsg']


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


# mock_get_url_contents is used to mock out the '_get_url_contents' method in
# the rosdistro.manifest_provider.github module.  Instead of going out to github
# to get data (which can get rate-limited in Travis), it instead pulls a canned
# example from some local files.
def mock_get_url_contents(req):
    import re

    # The urlopen() function from urllib takes either a string or a
    # urllib.request.Request object in; determine the URL in either case.
    if isinstance(req, str):
        haystack = req
    else:
        haystack = req.get_full_url()

    # Now see if the URL ends with 'package.xml'.  If it does, open up the file
    # that has the canned package.xml data we have for genmsg.  Otherwise,
    # return the canned JSON tree data that github would have returned.
    # In both cases, store the file-like object as a module property so that we
    # can properly close it during 'unmock_urlopen'.
    if re.search('.*package.xml$', haystack) is not None:
        fname = 'test/github-genmsg-package.xml'
    else:
        fname = 'test/github-tree-data.json'

    with open(fname, 'r') as infp:
        data = infp.read()

    return data


@patch('rosdistro.manifest_provider.github._get_url_contents', mock_get_url_contents)
def test_github_source():
    repo_cache = rosdistro.manifest_provider.github.github_source_manifest_provider(_genmsg_source_repo())
    # This hash corresponds to the 0.5.7 tag.
    assert repo_cache.ref() == '81b66fe5eb00043c43894ddeee07e738d9b9712f'

    assert repo_cache['genmsg'][0] == ''
    assert '<version>0.5.11</version>' in repo_cache['genmsg'][1]


@pytest.mark.network
def test_gitlab_source():
    repo_cache = gitlab_source_manifest_provider(_tracetools_analysis_source_repo())

    # This hash corresponds to the 1.0.3 tag.
    assert repo_cache.ref() == 'cd30853005ef3a591cb8594b4aa49f9ef400d30f'

    package_path, package_xml = repo_cache['ros2trace_analysis']
    assert 'ros2trace_analysis' == package_path
    assert '<version>1.0.3</version>' in package_xml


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


def test_sanitize():
    assert '<a>abc</a>' in sanitize_xml('<a>ab<!-- comment -->c</a>')
    assert '<a><b/><c>ab c</c></a>' in sanitize_xml('<a><b> </b>  <c>  ab  c  </c></a>')

    # This unicode check should be valid.
    assert '<a>français</a>' in sanitize_xml('<a> français  </a>')

    # subsequent parse calls will collapse empty tags, therefore sanitize should do the same
    assert '<a><empty/></a>' in sanitize_xml('<a> <empty> <!-- comment --> </empty> </a>')


def _genmsg_release_repo():
    return ReleaseRepositorySpecification('genmsg', {
        'url': 'https://github.com/ros-gbp/genmsg-release.git',
        'tags': {'release': 'release/melodic/{package}/{version}'},
        'version': '0.5.11-0'
    })


def _genmsg_release_tarball():
    return ReleaseRepositorySpecification('genmsg', {
        'url': 'https://github.com/ros-gbp/genmsg-release/archive/release/melodic/genmsg/0.5.16-1.tar.gz',
        'tags': {'release': '{package}-release-release-melodic-{package}-{version}'},
        'version': '0.5.16-1',
        'type': 'tar'
    })


def _genmsg_source_repo():
    return SourceRepositorySpecification('genmsg', {
        'url': 'https://github.com/ros/genmsg.git',
        'version': '0.5.11'
    })


def _genmsg_source_tarball():
    return SourceRepositorySpecification('genmsg', {
        'url': 'https://github.com/ros/genmsg/archive/0.5.16.tar.gz',
        'type': 'tar'
    })


def _ros_source_repo():
    return SourceRepositorySpecification('ros', {
        'url': 'https://github.com/ros/ros.git',
        'version': 'kinetic-devel'
    })


def _rospeex_release_repo():
    return ReleaseRepositorySpecification('rospeex', {
        'packages': ['rospeex', 'rospeex_msgs'],
        'tags': {'release': 'release/indigo/{package}/{version}'},
        'url': 'https://bitbucket.org/rospeex/rospeex-release.git',
        'version': '2.14.7-0'
    })


def _tracetools_analysis_release_repo():
    return ReleaseRepositorySpecification('tracetools_analysis', {
        'packages': ['ros2trace_analysis', 'tracetools_analysis'],
        'tags': {'release': 'release/foxy/{package}/{version}'},
        'url': 'https://gitlab.com/ros-tracing/tracetools_analysis-release.git',
        'version': '1.0.3-1'
    })


def _tracetools_analysis_source_repo():
    return SourceRepositorySpecification('tracetools_analysis', {
        'url': 'https://gitlab.com/ros-tracing/tracetools_analysis.git',
        'version': '1.0.3'
    })
