"""Offline contract tests pinning the observable behaviour of all manifest providers."""

from contextlib import contextmanager
import datetime
import io
import json
import socket
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from rosdistro import CacheConfig, DistributionCache
from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
from rosdistro.manifest_provider.bitbucket import bitbucket_manifest_provider
from rosdistro.manifest_provider.cache import CachedSourceManifestProvider
from rosdistro.manifest_provider.git import git_manifest_provider, git_source_manifest_provider
import rosdistro.manifest_provider.github as github_mp
from rosdistro.manifest_provider.github import github_manifest_provider, github_source_manifest_provider
import rosdistro.manifest_provider.gitlab as gitlab_mp
from rosdistro.manifest_provider.gitlab import gitlab_manifest_provider, gitlab_source_manifest_provider
from rosdistro.manifest_provider.sanitize import sanitize_interface_definition
from rosdistro.manifest_provider.tar import tar_manifest_provider, tar_source_manifest_provider
from rosdistro.release_repository_specification import ReleaseRepositorySpecification

from .helpers import (
    build_tar_bytes,
    make_github_urlopen,
    make_gitlab_urlopen,
    mock_http_response,
    pkg_xml,
    sample_dist_file_data,
    src_repo,
)


def _rel_repo(url, repo_type='git', tag_tmpl='release/rolling/{package}/{version}', version='1.0.0-1'):
    return ReleaseRepositorySpecification('my_repo', {
        'type': repo_type, 'url': url, 'version': version, 'tags': {'release': tag_tmpl},
    })


def _extract_sub_fetch_pairs(console_output):
    """Parse ``[resource_type] ... via=fetch_type`` pairs emitted by FetchReporter."""
    pairs = set()
    for line in console_output.splitlines():
        line = line.strip()
        if not line.startswith('['):
            continue
        close_idx = line.find(']')
        via_idx = line.find(' via=', close_idx) if close_idx != -1 else -1
        if via_idx != -1:
            pairs.add((line[1:close_idx], line[via_idx + 5:].split(' ', 1)[0]))
    return pairs


def _run_source_provider(provider_name, files, tmp_path, commit_sha='2' * 40, **kwargs):
    """Invoke one of the 4 source providers with mocked I/O and return (cache, stream_text, requested_urls)."""
    stream = io.StringIO()
    requested = []
    if provider_name == 'github':
        urlopen = make_github_urlopen(
            files, sha=commit_sha, tree_sha='1' * 40, requested_urls=requested, check_sha_accept=True,
            repo_info={'stargazers_count': 11, 'description': 'GH desc', 'topics': ['ros2'], 'pushed_at': '2026-03-01T00:00:00Z'},
        )
        with use_reporter(FetchReporter(debug=True, console_stream=stream)), \
                patch('rosdistro.manifest_provider.github.urlopen', side_effect=urlopen):
            rc = github_source_manifest_provider(src_repo('https://github.com/org/my_repo.git'), **kwargs)
    elif provider_name == 'gitlab':
        urlopen = make_gitlab_urlopen(
            files, sha=commit_sha, committed_date='2026-03-02T00:00:00Z', requested_urls=requested,
            project_info={'star_count': 7, 'description': 'GL desc', 'tag_list': ['ros2'], 'last_activity_at': '2026-03-03T00:00:00Z'},
        )
        with use_reporter(FetchReporter(debug=True, console_stream=stream)), \
                patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=urlopen):
            rc = gitlab_source_manifest_provider(src_repo('https://gitlab.com/org/my_repo.git'), **kwargs)
    elif provider_name == 'git':
        git_dir = tmp_path / ('git_src_%s' % len(files))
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
                if args == ('log', '-1', '--format=%cI', 'HEAD'):
                    return {'returncode': 0, 'output': '2026-03-04T00:00:00+00:00\n'}
                return {'returncode': 0, 'output': ''}

        with use_reporter(FetchReporter(debug=True, console_stream=stream)), \
                patch('rosdistro.manifest_provider.git._temp_git_clone', fake_clone), \
                patch('rosdistro.manifest_provider.git.Git', FakeGit):
            rc = git_source_manifest_provider(src_repo('https://example.com/my_repo.git'), **kwargs)
    elif provider_name == 'tar':
        tar_bytes = build_tar_bytes(files)
        with use_reporter(FetchReporter(debug=True, console_stream=stream)), \
                patch('rosdistro.manifest_provider.tar.urlopen', return_value=mock_http_response(tar_bytes)):
            rc = tar_source_manifest_provider(
                src_repo('https://example.com/my_repo.tar.gz', repo_type='tar', version=None), **kwargs
            )
    else:
        raise AssertionError(provider_name)
    return rc, stream.getvalue(), requested


# ---------------------------------------------------------------------------
# Release provider contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('provider,repo', [
    (github_manifest_provider, _rel_repo('https://gitlab.com/org/repo.git')),
    (github_manifest_provider, _rel_repo('https://github.com/org/repo.tar.gz', repo_type='tar')),
    (gitlab_manifest_provider, _rel_repo('https://github.com/org/repo.git')),
    (gitlab_manifest_provider, _rel_repo('https://gitlab.com/org/repo.tar.gz', repo_type='tar')),
    (bitbucket_manifest_provider, _rel_repo('https://github.com/org/repo.git')),
    (bitbucket_manifest_provider, _rel_repo('https://bitbucket.org/org/repo.tar.gz', repo_type='tar')),
    (git_manifest_provider, _rel_repo('https://example.com/repo.tar.gz', repo_type='tar')),
    (tar_manifest_provider, _rel_repo('https://github.com/org/repo.git', repo_type='git')),
])
def test_release_providers_skip_mismatched_host_or_type(provider, repo):
    with pytest.raises(SkipManifestProvider):
        provider('rolling', repo, 'pkg_a')


def test_release_provider_urls_quoting_and_optional_files(tmp_path):
    xml = pkg_xml('pkg_a', '1.0.0', fmt=2)
    readme = '# pkg_a README\n'

    gh_repo = _rel_repo('https://github.com/org/repo-release.git', tag_tmpl='release/rolling/{package}/v{version}+build#1')
    gh_urls = []

    def gh_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        gh_urls.append(url)
        if url.endswith('/package.xml'):
            return mock_http_response(xml)
        if url.endswith('/README.md'):
            return mock_http_response(readme)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    with patch.object(gh_repo, 'has_remote_tag', return_value=True), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=gh_urlopen):
        assert github_manifest_provider('rolling', gh_repo, 'pkg_a') == xml
        assert github_manifest_provider('rolling', gh_repo, 'pkg_a', 'README.md') == readme
        assert github_manifest_provider('rolling', gh_repo, 'pkg_a', 'CHANGELOG.rst') is None
    assert gh_urls[0] == 'https://raw.githubusercontent.com/org/repo-release/release/rolling/pkg_a/v1.0.0-1%2Bbuild%231/package.xml'

    gl_repo = _rel_repo('https://gitlab.com/org/sub/repo-release.git')
    gl_urls = []

    def gl_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        gl_urls.append(url)
        if 'package.xml/raw' in url:
            return mock_http_response(xml)
        if 'docs%2FREADME.md/raw' in url:
            return mock_http_response(readme)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_urlopen):
        assert gitlab_manifest_provider('rolling', gl_repo, 'pkg_a') == xml
        assert gitlab_manifest_provider('rolling', gl_repo, 'pkg_a', 'docs/README.md') == readme
        assert gitlab_manifest_provider('rolling', gl_repo, 'pkg_a', 'CHANGELOG.rst') is None
    assert 'projects/org%2Fsub%2Frepo-release/repository/files/package.xml/raw' in gl_urls[0]
    assert 'ref=release%2Frolling%2Fpkg_a%2F1.0.0-1' in gl_urls[0]

    bb_repo = _rel_repo('https://bitbucket.org/org/repo-release.git')
    bb_urls = []

    def bb_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        bb_urls.append(url)
        if url.endswith('/package.xml'):
            return mock_http_response(xml)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    with patch.object(bb_repo, 'has_remote_tag', return_value=True), \
            patch('rosdistro.manifest_provider.bitbucket.urlopen', side_effect=bb_urlopen):
        assert bitbucket_manifest_provider('rolling', bb_repo, 'pkg_a') == xml
        assert bitbucket_manifest_provider('rolling', bb_repo, 'pkg_a', 'README.md') is None
    assert bb_urls[0] == 'https://bitbucket.org/org/repo-release/raw/release/rolling/pkg_a/1.0.0-1/package.xml'

    clone_dir = tmp_path / 'git_rel'
    clone_dir.mkdir()
    (clone_dir / 'package.xml').write_text(xml)
    (clone_dir / 'README.md').write_text(readme)
    clone_calls = []

    @contextmanager
    def fake_clone(url, ref):
        clone_calls.append((url, ref))
        yield str(clone_dir)

    git_repo = _rel_repo('https://example.com/repo-release.git')
    with patch('rosdistro.manifest_provider.git._temp_git_clone', fake_clone):
        assert git_manifest_provider('rolling', git_repo, 'pkg_a') == xml
        assert git_manifest_provider('rolling', git_repo, 'pkg_a', 'README.md') == readme
        assert git_manifest_provider('rolling', git_repo, 'pkg_a', 'CHANGELOG.rst') is None
    assert len(clone_calls) == 3 and clone_calls[0] == ('https://example.com/repo-release.git', 'release/rolling/pkg_a/1.0.0-1')

    tar_bytes = build_tar_bytes({'rel-pkg_a-1.0.0-1/package.xml': xml, 'rel-pkg_a-1.0.0-1/README.md': readme})
    tar_downloads = []
    tar_repo = _rel_repo('https://example.com/repo.tar.gz', repo_type='tar', tag_tmpl='rel-{package}-{version}')
    with patch('rosdistro.manifest_provider.tar.urlopen', side_effect=lambda req, timeout=None: (tar_downloads.append(req.get_full_url()), mock_http_response(tar_bytes))[1]):
        assert tar_manifest_provider('rolling', tar_repo, 'pkg_a') == xml
        assert tar_manifest_provider('rolling', tar_repo, 'pkg_a', 'README.md') == readme
        assert tar_manifest_provider('rolling', tar_repo, 'pkg_a', 'CHANGELOG.rst') is None
    assert len(tar_downloads) == 3


@pytest.mark.parametrize('provider,patch_target,https_url,ssh_url,needs_tag', [
    (github_manifest_provider, 'rosdistro.manifest_provider.github.urlopen', 'https://github.com/org/repo-release.git', 'git@github.com:org/repo-release.git', True),
    (gitlab_manifest_provider, 'rosdistro.manifest_provider.gitlab.urlopen', 'https://gitlab.com/org/repo-release.git', 'git@gitlab.com:org/repo-release.git', False),
    (bitbucket_manifest_provider, 'rosdistro.manifest_provider.bitbucket.urlopen', 'https://bitbucket.org/org/repo-release.git', 'git@bitbucket.org:org/repo-release.git', True),
])
def test_release_http_error_classification(provider, patch_target, https_url, ssh_url, needs_tag):
    https_repo, ssh_repo = _rel_repo(https_url), _rel_repo(ssh_url)

    def _run(repo, err_factory):
        def fake_open(req, timeout=None):
            raise err_factory(req.get_full_url() if hasattr(req, 'get_full_url') else str(req))

        with patch(patch_target, side_effect=fake_open), \
                patch.object(github_mp, 'ROSDISTRO_RETRY_MAX', 0), \
                patch.object(gitlab_mp, 'ROSDISTRO_RETRY_MAX', 0):
            if needs_tag:
                with patch.object(repo, 'has_remote_tag', return_value=True):
                    return provider('rolling', repo, 'pkg_a')
            return provider('rolling', repo, 'pkg_a')

    for code in (404, 410, 451):
        with pytest.raises(PermanentManifestError):
            _run(https_repo, lambda u, c=code: HTTPError(u, c, 'Err', {}, io.BytesIO(b'')))

    for target_repo, err_factory in (
        (ssh_repo, lambda u: HTTPError(u, 404, 'Not Found', {}, io.BytesIO(b''))),
        (https_repo, lambda u: HTTPError(u, 429, 'Too Many Requests', {'Retry-After': '60'}, io.BytesIO(b''))),
        (https_repo, lambda u: HTTPError(u, 500, 'Server Error', {}, io.BytesIO(b''))),
        (https_repo, lambda u: socket.timeout('timed out')),
    ):
        with pytest.raises(Exception) as exc_info:
            _run(target_repo, err_factory)
        assert not isinstance(exc_info.value, PermanentManifestError)

    if needs_tag:
        with patch.object(https_repo, 'has_remote_tag', return_value=False):
            with pytest.raises(PermanentManifestError):
                provider('rolling', https_repo, 'pkg_a')


def _req_url(req):
    return req.get_full_url() if hasattr(req, 'get_full_url') else str(req)


def test_release_http_permanent_403_classification():
    gh_repo = _rel_repo('https://github.com/org/repo-release.git')
    with patch.object(gh_repo, 'has_remote_tag', return_value=True), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda req, timeout=None: (_ for _ in ()).throw(
                HTTPError(_req_url(req), 403, 'Forbidden', {'X-RateLimit-Remaining': '4999'}, io.BytesIO(b'{"message": "Repository access blocked"}'))
            )), patch.object(github_mp, 'ROSDISTRO_RETRY_MAX', 0):
        with pytest.raises(PermanentManifestError):
            github_manifest_provider('rolling', gh_repo, 'pkg_a')

    gl_repo = _rel_repo('https://gitlab.com/org/repo-release.git')
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=lambda req, timeout=None: (_ for _ in ()).throw(
        HTTPError(_req_url(req), 403, 'Forbidden', {'RateLimit-Remaining': '99'}, io.BytesIO(b'{"message": "403 Forbidden"}'))
    )):
        with pytest.raises(PermanentManifestError):
            gitlab_manifest_provider('rolling', gl_repo, 'pkg_a')


# ---------------------------------------------------------------------------
# Source provider contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('provider,repo', [
    (github_source_manifest_provider, src_repo('https://gitlab.com/org/repo.git')),
    (github_source_manifest_provider, src_repo('https://github.com/org/repo.tar.gz', repo_type='tar', version=None)),
    (gitlab_source_manifest_provider, src_repo('https://github.com/org/repo.git')),
    (gitlab_source_manifest_provider, src_repo('https://gitlab.com/org/repo.tar.gz', repo_type='tar', version=None)),
    (git_source_manifest_provider, src_repo('https://example.com/repo.tar.gz', repo_type='tar', version=None)),
    (tar_source_manifest_provider, src_repo('https://github.com/org/repo.git')),
])
def test_source_providers_skip_mismatched_host_or_type(provider, repo):
    with pytest.raises(SkipManifestProvider):
        provider(repo)


@pytest.mark.parametrize('provider_name', ['github', 'gitlab', 'git', 'tar'])
def test_source_provider_contracts_discovery_metadata_assets_and_labels(provider_name, tmp_path):
    long_doc = '\n'.join(f'Line {i}' for i in range(1, 121))
    files = {
        'README.md': long_doc,
        'CONTRIBUTING.rst': long_doc,
        'pkg_a/package.xml': pkg_xml('pkg_a', '1.2.3', fmt=2),
        'pkg_a/README.md': '# pkg_a README\n',
        'pkg_a/msg/Alpha.msg': 'int32 a\n',
        'pkg_a/srv/Query.srv': '---\nbool ok\n',
        'pkg_a/action/Go.action': '---\n---\n',
        'pkg_a/launch/run.launch.py': '# launch\n',
        'pkg_a/test/nested_pkg/package.xml': pkg_xml('nested_pkg', '0.0.1', fmt=2),
        'pkg_a/test/nested_pkg/msg/Nested.msg': 'int32 n\n',
        'ign_catkin/CATKIN_IGNORE': '', 'ign_catkin/package.xml': pkg_xml('ign_catkin', fmt=2),
        'ign_colcon/COLCON_IGNORE': '', 'ign_colcon/package.xml': pkg_xml('ign_colcon', fmt=2),
        'ign_ament/AMENT_IGNORE': '', 'ign_ament/package.xml': pkg_xml('ign_ament', fmt=2),
        'ign_rosindex/.rosindex_ignore': '', 'ign_rosindex/package.xml': pkg_xml('ign_rosindex', fmt=2),
    }
    commit_sha = '2' * 40
    rc, stream_text, requested = _run_source_provider(provider_name, files, tmp_path, commit_sha=commit_sha)

    assert rc.ref() == (None if provider_name == 'tar' else commit_sha)
    assert set(rc.keys()) == {'pkg_a'}
    pkg_a = rc.get_package_resources('pkg_a')
    assert pkg_a['package_path'] == 'pkg_a'
    assert pkg_a['msg_files'] == ['msg/Alpha.msg']
    assert pkg_a['srv_files'] == ['srv/Query.srv']
    assert pkg_a['action_files'] == ['action/Go.action']
    assert pkg_a['launch_files'] == ['launch/run.launch.py']
    assert pkg_a['README.md'] == '# pkg_a README\n'
    assert 'CHANGELOG.rst' not in pkg_a
    assert rc.get_metadata('readme') == files['README.md']
    assert rc.get_metadata('contributing') == files['CONTRIBUTING.rst']

    if provider_name == 'github':
        assert not any(u.endswith('/pkg_a/CHANGELOG.rst') for u in requested)
        assert (rc.get_metadata('stars'), rc.get_metadata('description'), rc.get_metadata('tags'), rc.get_metadata('last_commit_time')) == (11, 'GH desc', ['ros2'], '2026-03-01T00:00:00Z')
    elif provider_name == 'gitlab':
        assert not any('pkg_a%2FCHANGELOG.rst/raw' in u for u in requested)
        assert (rc.get_metadata('stars'), rc.get_metadata('description'), rc.get_metadata('tags'), rc.get_metadata('last_commit_time')) == (7, 'GL desc', ['ros2'], '2026-03-02T00:00:00Z')
    elif provider_name == 'git':
        assert rc.get_metadata('last_commit_time') == '2026-03-04T00:00:00+00:00'

    pairs = _extract_sub_fetch_pairs(stream_text)
    for expected in (
        'source:repo_tree', 'source:partition_tree', 'source:package.xml',
        'source:launch_files', 'source:msg_files', 'source:srv_files', 'source:action_files',
        'source:README.md', 'source:CHANGELOG.rst', 'source:metadata:readme', 'source:metadata:contributing',
    ):
        assert (expected, provider_name) in pairs
    if provider_name in ('github', 'gitlab'):
        assert ('source:metadata:repo_info', provider_name) in pairs
    elif provider_name == 'git':
        assert ('source:metadata:last_commit_time', 'git') in pairs


def test_source_http_error_classification_and_gitlab_optional_abort():
    gh_https, gh_ssh = src_repo('https://github.com/org/my_repo.git'), src_repo('git@github.com:org/my_repo.git')
    gl_https, gl_ssh = src_repo('https://gitlab.com/org/my_repo.git'), src_repo('git@gitlab.com:org/my_repo.git')

    def _raise_http(code):
        return lambda r, timeout=None: (_ for _ in ()).throw(HTTPError(r.get_full_url(), code, 'Err', {}, io.BytesIO(b'')))

    for code in (404, 410, 451):
        with patch('rosdistro.manifest_provider.github.urlopen', side_effect=_raise_http(code)):
            with pytest.raises(PermanentManifestError):
                github_source_manifest_provider(gh_https)
        with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=_raise_http(code)):
            with pytest.raises(PermanentManifestError):
                gitlab_source_manifest_provider(gl_https)

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=_raise_http(404)):
        with pytest.raises(RuntimeError) as exc_info:
            github_source_manifest_provider(gh_ssh)
        assert not isinstance(exc_info.value, PermanentManifestError)

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda req, timeout=None: mock_http_response('a' * 40 if '/commits/' in req.get_full_url() else {'sha': 'b' * 40, 'truncated': True, 'tree': []})):
        with pytest.raises(RuntimeError) as exc_info:
            github_source_manifest_provider(gh_https)
        assert not isinstance(exc_info.value, PermanentManifestError)

    with patch('rosdistro.manifest_provider.gitlab.urlopen', return_value=mock_http_response('[]')):
        with pytest.raises(PermanentManifestError):
            gitlab_source_manifest_provider(gl_https)
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=_raise_http(404)):
        with pytest.raises(HTTPError) as exc_info:
            gitlab_source_manifest_provider(gl_ssh)
        assert not isinstance(exc_info.value, PermanentManifestError)

    # Transient 500 on optional per-package file aborts GitLab attempt for fallback
    def gl_500_readme(req, timeout=None):
        url = req.get_full_url()
        if '/repository/commits?' in url:
            return mock_http_response([{'id': '3' * 40}])
        if '/repository/tree?' in url:
            return mock_http_response([{'path': 'pkg_a/package.xml', 'type': 'blob'}, {'path': 'pkg_a/README.md', 'type': 'blob'}])
        if 'pkg_a%2Fpackage.xml/raw' in url:
            return mock_http_response(pkg_xml('pkg_a', fmt=2))
        raise HTTPError(url, 500, 'Server Error', {}, io.BytesIO(b''))

    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=gl_500_readme):
        with pytest.raises(RuntimeError) as exc_info:
            gitlab_source_manifest_provider(gl_https, filepaths=('README.md',), metadata=())
        assert not isinstance(exc_info.value, PermanentManifestError)


def test_tar_source_dot_prefix_normalization_and_root_doc_truncation():
    # Leading `./` prefixes are stripped without mangling hidden `.rosindex_ignore`
    ignored_tar = build_tar_bytes({'./.rosindex_ignore': '', './pkg_a/package.xml': pkg_xml('pkg_a', fmt=2)})
    with patch('rosdistro.manifest_provider.tar.urlopen', return_value=mock_http_response(ignored_tar)):
        assert set(tar_source_manifest_provider(src_repo('https://example.com/my_repo.tar.gz', repo_type='tar', version=None), filepaths=(), metadata=()).keys()) == set()

    # Root doc max_lines truncation & apply_config invalidation
    long_doc = '\n'.join(f'Line {i}' for i in range(1, 121))
    tar_bytes = build_tar_bytes({'README.md': long_doc, 'CONTRIBUTING.md': long_doc, 'pkg_a/package.xml': pkg_xml('pkg_a', fmt=2)})
    dist_data = {'type': 'distribution', 'version': 2, 'repositories': {}}
    repo = src_repo('https://example.com/my_repo.tar.gz', repo_type='tar', version=None)

    with patch('rosdistro.manifest_provider.tar.urlopen', return_value=mock_http_response(tar_bytes)):
        c_default = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.extended())
        rc_default = CachedSourceManifestProvider(c_default, [tar_source_manifest_provider])(repo)
        assert len(rc_default.get_metadata('readme').splitlines()) == 100 and 'Truncated content' not in rc_default.get_metadata('readme')
        assert rc_default.get_metadata_truncation('readme') == {'kept_lines': 100, 'total_lines': 120}
        assert rc_default.get_metadata_truncation('contributing') == {'kept_lines': 100, 'total_lines': 120}

        for limit in (150, None):
            cfg = CacheConfig({
                'source_package_resources': {'package.xml': True},
                'source_repo_metadata': {'readme': {'max_lines': limit}, 'contributing': {'max_lines': limit}},
            })
            rc_full = CachedSourceManifestProvider(DistributionCache('rolling', distribution_file_data=dist_data, config=cfg), [tar_source_manifest_provider])(repo)
            assert len(rc_full.get_metadata('readme').splitlines()) == 120
            assert rc_full.get_metadata_truncation('readme') is None
            assert '_truncation' not in rc_full.get_data(version=3)

    assert 'my_repo' in c_default.source_repo_resources
    c_default.apply_config(CacheConfig({'source_package_resources': {'package.xml': True}, 'source_repo_metadata': {'readme': {'max_lines': 150}, 'contributing': {'max_lines': 150}}}))
    assert c_default.source_repo_resources == {}


def test_github_commit_sha_pinned_hash_422_and_post_ttl_validation():
    commit_sha, tree_sha = 'a' * 40, 'b' * 40
    seen_urls = []
    urlopen = make_github_urlopen({'package.xml': pkg_xml('pkg_a', '1.0.0', fmt=2)}, sha=commit_sha, tree_sha=tree_sha, requested_urls=seen_urls)

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=urlopen):
        pinned_cache = github_source_manifest_provider(src_repo('https://github.com/org/my_repo.git', version=commit_sha), filepaths=(), metadata=())
    assert pinned_cache.ref() == commit_sha
    assert not any('/commits/' in u for u in seen_urls)
    assert any(f'/git/trees/{commit_sha}?recursive=1' in u for u in seen_urls)

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=lambda req, timeout=None: (_ for _ in ()).throw(
        HTTPError(req.get_full_url(), 422, 'Unprocessable Entity', {}, io.BytesIO(b'{"message": "No commit found for SHA: nonexistent-branch"}'))
    )):
        with pytest.raises(PermanentManifestError):
            github_source_manifest_provider(src_repo('https://github.com/org/my_repo.git', version='nonexistent-branch'), filepaths=(), metadata=())

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=urlopen):
        crawled = github_source_manifest_provider(src_repo('https://github.com/org/my_repo.git', version='main'), filepaths=(), metadata=())
    assert crawled.ref() == commit_sha
    crawled.set_last_update_time(datetime.datetime.now() - datetime.timedelta(hours=10))

    dist_data = sample_dist_file_data()
    dist_cache = DistributionCache(
        'rolling', distribution_file_data=dist_data,
        config=CacheConfig({'source_package_resources': {'package.xml': True}, 'min_update_delta': 60}),
    )
    dist_cache.source_repo_resources['my_repo'] = crawled
    with patch('rosdistro.distribution_cache._resolve_git_remote_ref_details', return_value=(commit_sha, None, {'returncode': 0, 'output': commit_sha + '\trefs/heads/main\n'})):
        dist_cache.update_distribution([dist_data])
    assert dist_cache.source_repo_resources['my_repo'].ref() == commit_sha


def test_sanitize_interface_definition_fidelity_and_idempotence():
    assert sanitize_interface_definition(None) is None
    assert sanitize_interface_definition('') == ''
    assert sanitize_interface_definition('   \r\n\t\r\n') == ''
    raw = '# Units: meters, frame: base_link   \r\nuint8 MODE_AUTO=1\t\r\n  # Indented comment  \rfloat32 range_min 0.1  \r\n\r\n---  \r\nbool success true   \r\n---\r\nfloat32 progress\r\n\r\n'
    cleaned = sanitize_interface_definition(raw)
    assert cleaned == '# Units: meters, frame: base_link\nuint8 MODE_AUTO=1\n  # Indented comment\nfloat32 range_min 0.1\n\n---\nbool success true\n---\nfloat32 progress'
    assert sanitize_interface_definition(cleaned) == cleaned


@pytest.mark.parametrize('provider_name', ['github', 'gitlab', 'git', 'tar'])
def test_source_providers_fetch_untruncated_interface_definitions_and_ignore_markers(provider_name, tmp_path):
    files = {
        'pkg_a/package.xml': pkg_xml('pkg_a', '1.0.0', fmt=2),
        'pkg_a/msg/Long.msg': '# LaserScan-like message with >100 lines  \r\nuint8 STATUS_OK=0\t\r\n' + ''.join(f'float32 field_{i} {i}.0  \r\n' for i in range(115)) + '\r\n',
        'pkg_a/srv/Big.srv': '# Request section  \r\n' + ''.join(f'int32 req_{i}\r\n' for i in range(60)) + '---\r\n# Response section\r\n' + ''.join(f'bool resp_{i} false\r\n' for i in range(60)),
        'pkg_a/action/Nav.action': '# Goal  \r\nint32 target 42  \r\n---\r\n# Result  \r\nbool reached\r\n---\r\n# Feedback  \r\n' + ''.join(f'float32 fb_{i}\r\n' for i in range(105)),
        'pkg_a/sub_catkin/CATKIN_IGNORE': '', 'pkg_a/sub_catkin/msg/Skip1.msg': 'int32 s1\n',
        'pkg_a/sub_ament/AMENT_IGNORE': '', 'pkg_a/sub_ament/msg/Skip2.msg': 'int32 s2\n',
        'pkg_a/sub_colcon/COLCON_IGNORE': '', 'pkg_a/sub_colcon/srv/Skip3.srv': '---\n',
        'pkg_a/sub_rosindex/.rosindex_ignore': '', 'pkg_a/sub_rosindex/action/Skip4.action': '---\n---\n',
        'pkg_a/.hidden/msg/SkipHidden.msg': 'int32 h\n',
    }
    expected_filepaths = ('msg_files', 'srv_files', 'action_files', 'msg_definitions', 'srv_definitions', 'action_definitions')
    raw_cache, stream_text, _ = _run_source_provider(provider_name, files, tmp_path, commit_sha='1' * 40, filepaths=expected_filepaths, metadata=())

    class _FakeCache:
        config = CacheConfig.extended()
        release_resources = {}
        source_repo_resources = {'my_repo': raw_cache}

    sanitized = CachedSourceManifestProvider(_FakeCache(), None)(src_repo('https://example.com/my_repo.git'))
    s_pkg = sanitized.get_package_resources('pkg_a')
    assert s_pkg['msg_files'] == ['msg/Long.msg']
    assert s_pkg['srv_files'] == ['srv/Big.srv']
    assert s_pkg['action_files'] == ['action/Nav.action']
    msg_text = s_pkg['msg_definitions']['msg/Long.msg']
    srv_text = s_pkg['srv_definitions']['srv/Big.srv']
    act_text = s_pkg['action_definitions']['action/Nav.action']
    assert (len(msg_text.splitlines()), len(srv_text.splitlines()), len(act_text.splitlines())) == (117, 123, 112)
    assert 'uint8 STATUS_OK=0' in msg_text and 'bool resp_59 false' in srv_text and act_text.count('---') == 2 and 'float32 fb_104' in act_text
    for txt in (msg_text, srv_text, act_text):
        assert '\r' not in txt and 'Truncated content' not in txt
    pairs = _extract_sub_fetch_pairs(stream_text)
    for key in ('source:msg_definitions', 'source:srv_definitions', 'source:action_definitions'):
        assert (key, provider_name) in pairs


def test_github_graphql_blob_batching_and_fallback(monkeypatch):
    commit_sha = 'a' * 40
    tree_paths = ['pkg_a/package.xml'] + [f'pkg_a/msg/M{i:02d}.msg' for i in range(12)]
    graphql_calls, raw_calls = [], []

    def fake_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return mock_http_response({'sha': 'b' * 40, 'truncated': False, 'tree': [{'path': p, 'type': 'blob'} for p in tree_paths]})
        if url == 'https://api.github.com/graphql':
            graphql_calls.append(json.loads(req.data.decode('utf-8'))['query'])
            repo_resp = {}
            for i in range(12):
                if i == 2:
                    repo_resp[f'f{i}'] = {'text': None, 'isBinary': True}
                elif i == 3:
                    repo_resp[f'f{i}'] = None
                elif i == 4:
                    repo_resp[f'f{i}'] = {'text': None, 'isBinary': False}
                elif i == 5:
                    repo_resp[f'f{i}'] = {'text': 'ignored due to error', 'isBinary': False}
                else:
                    repo_resp[f'f{i}'] = {'text': f'int32 val_{i}\n', 'isBinary': False}
            return mock_http_response({
                'data': {'repository': repo_resp, 'rateLimit': {'remaining': 4900, 'resetAt': '2026-12-01T21:00:00Z', 'cost': 1}},
                'errors': [{'path': ['repository', 'f5'], 'message': 'field error'}],
            })
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            raw_calls.append(rel)
            if rel == 'pkg_a/package.xml':
                return mock_http_response(pkg_xml('pkg_a', '1.0.0', fmt=2))
            if rel in ('pkg_a/msg/M04.msg', 'pkg_a/msg/M05.msg'):
                return mock_http_response(f'# raw fallback for {rel}\nint32 ok\n')
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    monkeypatch.delenv('ROSDISTRO_GITHUB_GRAPHQL', raising=False)
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=fake_urlopen):
        cache = github_source_manifest_provider(src_repo('https://github.com/org/my_repo.git'), filepaths=('msg_definitions',), metadata=())

    assert len(graphql_calls) == 1
    assert raw_calls == ['pkg_a/package.xml', 'pkg_a/msg/M04.msg', 'pkg_a/msg/M05.msg']
    defs = cache.get_package_resources('pkg_a')['msg_definitions']
    assert len(defs) == 12 and defs['msg/M00.msg'] == 'int32 val_0\n'
    assert defs['msg/M02.msg'] is None and defs['msg/M03.msg'] is None
    assert defs['msg/M04.msg'] == '# raw fallback for pkg_a/msg/M04.msg\nint32 ok\n'
    assert defs['msg/M05.msg'] == '# raw fallback for pkg_a/msg/M05.msg\nint32 ok\n'
    assert ('source:interface_prefetch', 'github_graphql') in _extract_sub_fetch_pairs(stream.getvalue())

    # Low GraphQL rateLimit stops remaining batches and falls back to raw
    monkeypatch.setenv('ROSDISTRO_GITHUB_BLOB_BATCH_SIZE', '5')
    low_gql, low_raw = [], []

    def low_rl_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/commits/' in url:
            return mock_http_response(commit_sha)
        if '/git/trees/' in url:
            return mock_http_response({'sha': 'b' * 40, 'truncated': False, 'tree': [{'path': p, 'type': 'blob'} for p in tree_paths]})
        if url == 'https://api.github.com/graphql':
            low_gql.append(url)
            return mock_http_response({
                'data': {
                    'repository': {f'f{i}': {'text': f'int32 g_{i}\n', 'isBinary': False} for i in range(5)},
                    'rateLimit': {'remaining': 10, 'resetAt': '2026-12-01T21:00:00Z', 'cost': 1},
                },
            })
        raw_prefix = f'https://raw.githubusercontent.com/org/my_repo/{commit_sha}/'
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            low_raw.append(rel)
            return mock_http_response(pkg_xml('pkg_a', '1.0.0', fmt=2) if rel == 'pkg_a/package.xml' else f'int32 raw_{rel}\n')
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=low_rl_urlopen):
        cache_low = github_source_manifest_provider(src_repo('https://github.com/org/my_repo.git'), filepaths=('msg_definitions',), metadata=())
    assert len(low_gql) == 1 and len(low_raw) == 8
    assert cache_low.get_package_resources('pkg_a')['msg_definitions']['msg/M00.msg'] == 'int32 g_0\n'
    assert cache_low.get_package_resources('pkg_a')['msg_definitions']['msg/M11.msg'] == 'int32 raw_pkg_a/msg/M11.msg\n'


def test_gitlab_graphql_blob_batching_and_fallback(monkeypatch):
    commit_sha = 'c' * 40
    tree_paths = ['pkg_a/package.xml'] + [f'pkg_a/msg/M{i:02d}.msg' for i in range(11)]
    gql_calls, rest_calls = [], []

    def fake_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if '/repository/commits?' in url:
            return mock_http_response([{'id': commit_sha}])
        if '/repository/tree?' in url:
            return mock_http_response([{'path': p, 'type': 'blob'} for p in tree_paths])
        if url == 'https://gitlab.com/api/graphql':
            payload = json.loads(req.data.decode('utf-8'))
            gql_calls.append(payload)
            nodes = []
            for p in payload['variables']['paths']:
                if p.endswith('M01.msg'):
                    nodes.append({'path': p, 'rawTextBlob': None, 'binary': True})
                elif not p.endswith('M02.msg'):
                    nodes.append({'path': p, 'rawTextBlob': f'# gl {p}\nint32 x\n', 'binary': False})
            return mock_http_response({'data': {'project': {'repository': {'blobs': {'nodes': nodes}}}}})
        rest_calls.append(url)
        if 'pkg_a%2Fpackage.xml/raw?' in url:
            return mock_http_response(pkg_xml('pkg_a', '1.0.0', fmt=2))
        if 'pkg_a%2Fmsg%2FM02.msg/raw?' in url:
            return mock_http_response('int32 rest_fallback\n')
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    monkeypatch.delenv('ROSDISTRO_GITLAB_GRAPHQL', raising=False)
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)), \
            patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=fake_urlopen):
        cache = gitlab_source_manifest_provider(src_repo('https://gitlab.com/org/my_repo.git'), filepaths=('msg_definitions',), metadata=())

    assert len(gql_calls) == 1 and len(rest_calls) == 2
    defs = cache.get_package_resources('pkg_a')['msg_definitions']
    assert len(defs) == 11 and defs['msg/M00.msg'] == '# gl pkg_a/msg/M00.msg\nint32 x\n'
    assert defs['msg/M01.msg'] is None and defs['msg/M02.msg'] == 'int32 rest_fallback\n'
    assert ('source:interface_prefetch', 'gitlab_graphql') in _extract_sub_fetch_pairs(stream.getvalue())


def test_provider_hardening_and_tar_security(monkeypatch):
    import http.client
    import os
    import subprocess
    import sys
    from urllib.error import URLError
    from rosdistro.manifest_provider.engine import ManifestQuery
    import rosdistro.manifest_provider.tar as tar_mp
    from rosdistro.rate_limiter import RateLimiter, get_retry_max, use_rate_limiter

    # C023: empty/float ROSDISTRO_RETRY_MAX never crashes import; post-import env is honored
    for val in ('', '0.5'):
        subprocess.run([sys.executable, '-c', 'import rosdistro'], env=dict(os.environ, PYTHONPATH='src', ROSDISTRO_RETRY_MAX=val), check=True)
    monkeypatch.setattr(github_mp, 'ROSDISTRO_RETRY_MAX', None)
    monkeypatch.setenv('ROSDISTRO_RETRY_MAX', '2.5')
    assert get_retry_max(github_mp.ROSDISTRO_RETRY_MAX) == 2.5

    # C024: GitLab WAF 403 HTML is transient; GitHub headerless 403 fails fast without raising interval
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=HTTPError('https://gitlab.com/x', 403, 'F', {}, io.BytesIO(b'<html>CF</html>'))):
        with pytest.raises(HTTPError) as e:
            gitlab_manifest_provider('rolling', _rel_repo('https://gitlab.com/o/r.git'), 'pkg_a')
        assert not isinstance(e.value, PermanentManifestError)
    lim, sleeps = RateLimiter(http_host_intervals={'raw.githubusercontent.com': 0.05}), []
    with use_rate_limiter(lim), patch('rosdistro.manifest_provider.github.time.sleep', side_effect=sleeps.append), \
            patch('rosdistro.manifest_provider.github.urlopen', side_effect=HTTPError('https://raw.githubusercontent.com/o/r/m/p', 403, 'F', {}, None)) as mo:
        with pytest.raises(HTTPError):
            github_mp._get_url_contents('https://raw.githubusercontent.com/o/r/m/p')
    assert mo.call_count == 1 and sleeps == [] and lim._get_bucket('http', 'raw.githubusercontent.com').current_interval == 0.05
    assert github_mp._is_github_retryable(HTTPError('u', 403, 'F', {'X-RateLimit-Remaining': '0'}, None), None)
    assert github_mp._is_github_retryable(HTTPError('u', 403, 'F', {}, io.BytesIO(b'abuse detection')), None)

    # C025: GitLab exact host match, RuntimeError->Skip, and userinfo stripping
    for bad in ('https://evilgitlab.com/o/r.git', 'https://evil-gitlab.com/o/r.git', 'file:///tmp/r.git', 'ssh://git@gitlab.com/o/r.git', 'https://u:p@gitlab.com/o/r.git'):
        with pytest.raises(SkipManifestProvider):
            gitlab_source_manifest_provider(src_repo(bad))
    tok40, seen = 'a' * 40, []
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=lambda req, timeout=None: (seen.append(req.get_full_url()), mock_http_response('ok'))[1]):
        assert gitlab_manifest_provider('rolling', _rel_repo(f'https://{tok40}@gitlab.com/o/r.git'), 'pkg_a') == 'ok'
    assert seen and tok40 not in seen[0] and seen[0].startswith('https://gitlab.com/')
    monkeypatch.setenv('ROSDISTRO_GITLAB_SERVER', 'GitLab.Example.COM')
    gitlab_mp.GITLAB.accepts(src_repo('https://gitlab.example.com/o/r.git'))
    with pytest.raises(SkipManifestProvider):
        gitlab_mp.GITLAB.accepts(src_repo('https://evilgitlab.example.com/o/r.git'))

    # C050: Bitbucket skips has_remote_tag & sends Basic Auth; GitHub keeps auth git error transient
    bb_repo, bb_hdrs = _rel_repo('https://bitbucket.org/o/priv.git'), []
    for k, v in (('BITBUCKET_USER', 'u'), ('BITBUCKET_PASSWORD', 'p'), ('GITHUB_TOKEN', 'tok')):
        monkeypatch.setenv(k, v)
    with patch.object(bb_repo, 'has_remote_tag', side_effect=AssertionError('skip')), \
            patch('rosdistro.manifest_provider.bitbucket.urlopen', side_effect=lambda req, timeout=None: (bb_hdrs.append(req.get_header('Authorization')), mock_http_response('<package/>'))[1]):
        assert bitbucket_manifest_provider('rolling', bb_repo, 'pkg_a') == '<package/>' and bb_hdrs == ['Basic dTpw']
    gh_rel = _rel_repo('https://github.com/o/priv.git')
    with patch.object(gh_rel, 'has_remote_tag', side_effect=RuntimeError('fatal: terminal prompts disabled')):
        with pytest.raises(RuntimeError) as e:
            github_manifest_provider('rolling', gh_rel, 'pkg_a')
        assert not isinstance(e.value, PermanentManifestError)

    # C054 & C055 & C051
    with patch('rosdistro.manifest_provider.github.urlopen', side_effect=AssertionError('no http')), \
            patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=AssertionError('no http')):
        for prov, u in ((github_source_manifest_provider, 'https://github.com/o/r.git'), (gitlab_source_manifest_provider, 'https://gitlab.com/o/r.git')):
            with pytest.raises(SkipManifestProvider):
                prov(src_repo(u, version=None))
    for code, rl in ((404, False), (410, True)):
        with patch('rosdistro.manifest_provider.github.urlopen', side_effect=HTTPError('u', code, 'E', {}, io.BytesIO(b''))):
            with pytest.raises(PermanentManifestError) as pe:
                github_source_manifest_provider(src_repo('https://github.com/o/r.git', version='b' * 40))
            assert pe.value.repo_level is rl
    gh_q, gl_q = ManifestQuery.for_source(src_repo('https://github.com/o/r.git')), ManifestQuery.for_source(src_repo('https://gitlab.com/o/r.git'))
    for err in (http.client.IncompleteRead(b''), OSError('reset'), ValueError('bad json')):
        with patch('rosdistro.manifest_provider.github.urlopen', side_effect=err), patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=err):
            assert github_mp._GitHubSession(gh_q).fetch_metadata(('stars',)) == {} and gitlab_mp._GitLabSession(gl_q).fetch_metadata(('stars',)) == {}
    with patch('rosdistro.manifest_provider.gitlab.urlopen', side_effect=http.client.IncompleteRead(b'')):
        sess = gitlab_mp._GitLabSession(gl_q)
        sess.prefetch_files([f'm{i}.msg' for i in range(10)])
        assert sess._prefetched_files == {}

    # C057: TarProvider scheme allowlist, HTTPS host-scoped auth, and redirect stripping
    for bad in ('file:///tmp/a.tar.gz', 'ftp://example.com/a.tar.gz', 'data:text/plain,x'):
        with pytest.raises(SkipManifestProvider):
            tar_source_manifest_provider(src_repo(bad, repo_type='tar', version=None))
        with pytest.raises(URLError):
            tar_mp._build_tar_request(bad)
    monkeypatch.setenv('TAR_USER', 'u')
    monkeypatch.setenv('TAR_PASSWORD', 'p')
    monkeypatch.delenv('ROSDISTRO_TAR_AUTH_HOSTS', raising=False)
    assert all(tar_mp._build_tar_request(u).header_items() == [] for u in ('https://files.example.com/a.tar.gz', 'http://files.example.com/a.tar.gz'))
    monkeypatch.setenv('ROSDISTRO_TAR_AUTH_HOSTS', 'Files.Example.COM')
    assert all(tar_mp._build_tar_request(u).header_items() == [] for u in ('http://files.example.com/a.tar.gz', 'https://evil-files.example.com/a.tar.gz'))
    req = tar_mp._build_tar_request('https://files.example.com/a.tar.gz')
    assert req.get_header('Authorization') == 'Basic dTpw'
    monkeypatch.delenv('TAR_USER', raising=False)
    req_tok = tar_mp._build_tar_request('https://files.example.com/a.tar.gz')
    assert req_tok.get_header('Private-token') == 'p'
    h = tar_mp._TarRedirectHandler()
    for base_req, hdr in ((req, 'Authorization'), (req_tok, 'Private-token')):
        assert all(h.redirect_request(base_req, None, 302, 'F', {}, u).has_header(hdr) for u in ('/b.tar.gz', 'https://files.example.com:443/b.tar.gz'))
        assert not any(h.redirect_request(base_req, None, 302, 'F', {}, u).has_header(hdr) for u in ('https://cdn.example.com/b.tar.gz', 'http://files.example.com/b.tar.gz', 'https://files.example.com:8443/b.tar.gz'))
    for bad_redir in ('ftp://files.example.com/b.tar.gz', 'file:///etc/passwd'):
        with pytest.raises(URLError):
            h.redirect_request(req, None, 302, 'F', {}, bad_redir)
