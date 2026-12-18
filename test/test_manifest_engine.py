import io
from unittest.mock import MagicMock, patch

import pytest

from rosdistro.fetch_reporter import FetchReporter, use_reporter
from rosdistro.manifest_provider import PermanentManifestError, SkipManifestProvider
from rosdistro.manifest_provider.engine import (
    ManifestProvider,
    ManifestQuery,
    ManifestSession,
    execute_query,
    fetch_release_file,
    fetch_source_cache,
    provider_for,
)
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.source_repository_specification import SourceRepositorySpecification

from . import path_to_url
from .helpers import capture_logs, pkg_xml, src_repo, write_index_and_distros


class DictSession(ManifestSession):
    """In-memory session backing ``DictProvider`` for unit tests."""

    def __init__(self, provider, query):
        self._provider = provider
        self._query = query
        self.ref = provider.resolved_ref
        self.closed = False

    def list_files(self):
        self._provider.events.append(('list_files', self._query.repo.name, self._query.ref))
        if self._provider.list_error is not None:
            raise self._provider.list_error
        return sorted(self._provider.files.keys())

    def read_file(self, path):
        self._provider.events.append(('read_file', self._query.repo.name, path))
        if path in self._provider.file_errors:
            raise self._provider.file_errors[path]
        return self._provider.files.get(path)

    def fetch_metadata(self, keys):
        self._provider.events.append(('fetch_metadata', self._query.repo.name, keys))
        if keys is None:
            return dict(self._provider.metadata)
        return {k: v for k, v in self._provider.metadata.items() if k in keys}

    def close(self):
        self.closed = True
        self._provider.events.append(('close', self._query.repo.name))


class DictProvider(ManifestProvider):
    """In-memory ManifestProvider test double (reused across engine/batch/unified tests)."""

    name = 'dict'

    def __init__(
        self,
        files=None,
        resolved_ref='a' * 40,
        metadata=None,
        accept_predicate=None,
        permanent_missing=False,
        permanent_error_types=(),
        list_error=None,
        file_errors=None,
    ):
        self.files = dict(files or {})
        self.resolved_ref = resolved_ref
        self.metadata = dict(metadata or {})
        self.accept_predicate = accept_predicate
        self.permanent_missing = permanent_missing
        self.permanent_error_types = tuple(permanent_error_types)
        self.list_error = list_error
        self.file_errors = dict(file_errors or {})
        self.events = []
        self.sessions = []

    def accepts(self, repo):
        if self.accept_predicate is not None and not self.accept_predicate(repo):
            raise SkipManifestProvider('rejected by predicate')

    def open(self, query):
        self.events.append(('open', query.repo.name, query.ref, query.discover))
        session = DictSession(self, query)
        self.sessions.append(session)
        return session

    def is_permanent_error(self, err, repo):
        return isinstance(err, self.permanent_error_types)

    def missing_is_permanent(self, repo):
        return self.permanent_missing


def _rel_repo(repo_type='git', url='https://example.com/repo-release.git', tag='release/rolling/{package}/{version}'):
    return ReleaseRepositorySpecification('my_repo', {
        'type': repo_type,
        'url': url,
        'version': '1.0.0-1',
        'tags': {'release': tag},
    })


def _src_repo(url='https://example.com/repo.git', version='main'):
    return src_repo(url=url, version=version)


def test_manifest_query_profiles_and_properties():
    git_rel = _rel_repo(repo_type='git')
    q_git_rel = ManifestQuery.for_release(git_rel, 'pkg_a', ('package.xml', 'README.md'))
    assert q_git_rel.ref == 'release/rolling/pkg_a/1.0.0-1'
    assert q_git_rel.ref_is_tag is True
    assert q_git_rel.subpath == ''
    assert q_git_rel.package_name == 'pkg_a'
    assert q_git_rel.discover is False
    assert q_git_rel.needs_tree is False
    assert q_git_rel.required == frozenset(('package.xml',))
    assert q_git_rel.has_metadata_request is False

    tar_rel = _rel_repo(repo_type='tar', url='https://example.com/r.tar.gz', tag='rel-{package}-{version}')
    q_tar_rel = ManifestQuery.for_release(tar_rel, 'pkg_a', ('README.md',))
    assert q_tar_rel.ref is None
    assert q_tar_rel.ref_is_tag is False
    assert q_tar_rel.subpath == 'rel-pkg_a-1.0.0-1'
    assert q_tar_rel.required == frozenset()

    src = _src_repo()
    q_src = ManifestQuery.for_source(src)
    assert q_src.ref == 'main'
    assert q_src.ref_is_tag is False
    assert q_src.discover is True
    assert q_src.needs_tree is True
    assert q_src.required == frozenset(('package.xml',))
    assert q_src.has_metadata_request is True
    assert q_src.wants_metadata('stars') is True


def test_engine_tree_query_discovery_assets_metadata_and_not_in_tree():
    files = {
        'README.md': '# Root README\n',
        'pkg_a/package.xml': pkg_xml('pkg_a', '1.0.0'),
        'pkg_a/README.md': '# pkg_a README\n',
        'pkg_a/msg/Alpha.msg': 'int32 a\n',
        'pkg_a/srv/Query.srv': '---\nbool ok\n',
        'pkg_a/action/Go.action': '---\n---\n',
        'pkg_a/launch/start.launch.py': '# launch\n',
        'pkg_a/test/nested/package.xml': pkg_xml('nested'),
        'ignored/CATKIN_IGNORE': '',
        'ignored/package.xml': pkg_xml('ignored'),
    }
    provider = DictProvider(
        files=files,
        resolved_ref='b' * 40,
        metadata={'stars': 42, 'description': 'Desc', 'tags': ['ros2']},
    )
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(provider, _src_repo())

    assert cache.ref() == 'b' * 40
    assert set(cache.keys()) == {'pkg_a'}
    assert cache.get_metadata('stars') == 42
    assert cache.get_metadata('description') == 'Desc'
    assert cache.get_metadata('tags') == ['ros2']
    assert cache.get_metadata('readme') == '# Root README\n'
    assert cache.get_metadata('contributing') is None
    pkg_a = cache.get_package_resources('pkg_a')
    assert pkg_a['README.md'] == '# pkg_a README\n'
    assert 'CHANGELOG.rst' not in pkg_a
    assert pkg_a['msg_files'] == ['msg/Alpha.msg']
    assert pkg_a['srv_files'] == ['srv/Query.srv']
    assert pkg_a['action_files'] == ['action/Go.action']
    assert pkg_a['launch_files'] == ['launch/start.launch.py']
    # Session closed and absent files were never passed to read_file()
    assert provider.sessions[0].closed is True
    read_paths = [e[2] for e in provider.events if e[0] == 'read_file']
    assert 'pkg_a/CHANGELOG.rst' not in read_paths
    assert 'CONTRIBUTING.md' not in read_paths
    assert 'source:repo_tree' in stream.getvalue()
    assert 'source:partition_tree' in stream.getvalue()


def test_engine_direct_query_required_optional_and_error_classification():
    files = {
        'package.xml': pkg_xml('pkg_a'),
        'README.md': '# Release README\n',
    }
    provider = DictProvider(
        files=files,
        permanent_missing=True,
        permanent_error_types=(PermissionError,),
    )
    repo = _rel_repo()

    # Single query fetches all files in one session and records None for missing optional file
    query = ManifestQuery.for_release(repo, 'pkg_a', ('README.md', 'package.xml', 'CHANGELOG.rst'))
    result = execute_query(provider, query)
    assert result.file('package.xml', 'pkg_a') == files['package.xml']
    assert result.file('README.md', 'pkg_a') == files['README.md']
    assert result.file('CHANGELOG.rst', 'pkg_a') is None
    assert len(provider.sessions) == 1
    assert provider.sessions[0].closed is True
    # Required package.xml was read BEFORE optional files
    read_paths = [e[2] for e in provider.events if e[0] == 'read_file']
    assert read_paths[0] == 'package.xml'

    # Missing required package.xml raises PermanentManifestError when missing_is_permanent=True
    missing_perm = DictProvider(files={}, permanent_missing=True)
    with pytest.raises(PermanentManifestError):
        fetch_release_file(missing_perm, repo, 'pkg_a', 'package.xml')

    # Missing required package.xml raises transient RuntimeError when missing_is_permanent=False
    missing_transient = DictProvider(files={}, permanent_missing=False)
    with pytest.raises(RuntimeError) as exc_info:
        fetch_release_file(missing_transient, repo, 'pkg_a', 'package.xml')
    assert not isinstance(exc_info.value, PermanentManifestError)

    # Permanent error on required file -> PermanentManifestError; optional error recorded in result.errors
    err_provider = DictProvider(
        files={'package.xml': pkg_xml('pkg_a')},
        file_errors={'README.md': RuntimeError('500')},
    )
    res = execute_query(err_provider, ManifestQuery.for_release(repo, 'pkg_a', ('package.xml', 'README.md')))
    assert res.file('package.xml', 'pkg_a') == pkg_xml('pkg_a')
    assert 'README.md' in res.errors
    with pytest.raises(RuntimeError, match='500'):
        res.file('README.md', 'pkg_a')

    # Permanent error on required file stops before reading optional files
    perm_req = DictProvider(
        files={'README.md': '# unused'},
        permanent_error_types=(PermissionError,),
        file_errors={'package.xml': PermissionError('403 blocked')},
    )
    with pytest.raises(PermanentManifestError):
        execute_query(perm_req, ManifestQuery.for_release(repo, 'pkg_a', ('README.md', 'package.xml')))
    assert [e[2] for e in perm_req.events if e[0] == 'read_file'] == ['package.xml']


def test_engine_skips_before_opening_session_and_provider_for_ignores_magicmock():
    provider = DictProvider(accept_predicate=lambda _repo: False)
    with pytest.raises(SkipManifestProvider):
        fetch_source_cache(provider, _src_repo())
    assert provider.events == []
    assert provider.sessions == []

    # provider_for() uses isinstance only, never fooled by MagicMock dynamic attributes
    assert provider_for(provider) is provider
    assert provider_for(MagicMock()) is None

    def legacy_fn(repo):
        return None

    assert provider_for(legacy_fn) is None
    legacy_fn._unified_provider = provider
    assert provider_for(legacy_fn) is provider
    legacy_fn._unified_provider = MagicMock()
    assert provider_for(legacy_fn) is None


def test_single_provider_list_serves_both_release_and_source_queries(tmp_path):
    from contextlib import contextmanager
    import logging
    from unittest.mock import patch

    import yaml

    from rosdistro import (
        CacheConfig,
        Distribution,
        DistributionCache,
        DistributionFile,
        ManifestProvider as ExportedProvider,
        ManifestQuery as ExportedQuery,
        get_cached_distribution,
        get_index,
        get_provider_name,
        logger,
    )
    from rosdistro.manifest_provider.bitbucket import BITBUCKET
    from rosdistro.manifest_provider.cache import CachedSourceManifestProvider
    from rosdistro.manifest_provider.git import GIT

    assert ExportedProvider is ManifestProvider
    assert ExportedQuery is ManifestQuery
    assert [get_provider_name(p) for p in Distribution.default_providers] == [
        'github', 'gitlab', 'bitbucket', 'git', 'tar'
    ]
    assert get_provider_name(MagicMock()) == 'MagicMock'

    dist_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            'my_repo': {
                'release': {
                    'packages': ['pkg_a'],
                    'tags': {'release': 'release/rolling/{package}/{version}'},
                    'url': 'https://example.com/my_repo-release.git',
                    'version': '1.0.0-1',
                },
                'source': {
                    'type': 'git',
                    'url': 'https://example.com/my_repo.git',
                    'version': 'main',
                },
            },
        },
    }
    dist_file = DistributionFile('rolling', dist_data)

    unified = DictProvider(
        files={
            'package.xml': pkg_xml('pkg_a', '1.0.0'),
            'README.md': '# pkg_a README\n',
        },
        resolved_ref='c' * 40,
        metadata={'stars': 9},
    )

    # 1. Direct Distribution(..., providers=[unified])
    dist = Distribution(dist_file, providers=[unified])
    assert '<name>pkg_a</name>' in dist.get_release_package_xml('pkg_a')
    assert dist.get_release_resource('pkg_a', 'README.md') == '# pkg_a README\n'
    assert '<name>pkg_a</name>' in dist.get_source_package_xml('pkg_a')
    assert dist.get_source_repo_metadata('my_repo', 'stars') == 9

    # 2. Cached get_cached_distribution(..., providers=[unified])
    index_path = write_index_and_distros(tmp_path, {'rolling': dist_data['repositories']})
    index = get_index(path_to_url(index_path))
    cache = DistributionCache('rolling', distribution_file_data=dist_data, config=CacheConfig.extended())
    cached_dist = get_cached_distribution(
        index, 'rolling', cache=cache, allow_lazy_load=True, providers=[unified]
    )
    assert '<name>pkg_a</name>' in cached_dist.get_release_package_xml('pkg_a')
    assert cached_dist.get_source_repo_metadata('my_repo', 'stars') == 9
    assert 'pkg_a' in cache.release_resources
    assert 'my_repo' in cache.source_repo_resources

    # 3. BITBUCKET in a unified provider list skips cleanly on source queries and falls back to GIT
    bb_src = src_repo('https://bitbucket.org/org/bb_repo.git', name='bb_repo')
    git_dir = tmp_path / 'bb_clone'
    git_dir.mkdir()
    (git_dir / 'package.xml').write_text(pkg_xml('bb_pkg', '1.0.0'))

    @contextmanager
    def fake_clone(_url, _ref):
        yield str(git_dir)

    class FakeGit:
        def __init__(self, cwd=None):
            self.cwd = cwd

        def command(self, *args):
            if args == ('rev-parse', 'HEAD'):
                return {'returncode': 0, 'output': 'd' * 40}
            return {'returncode': 0, 'output': ''}

    bb_cache = DistributionCache('rolling', distribution_file_data=dist_data)
    cached_src = CachedSourceManifestProvider(bb_cache, [BITBUCKET, GIT])
    with patch('rosdistro.manifest_provider.git._temp_git_clone', fake_clone), \
            patch('rosdistro.manifest_provider.git.Git', FakeGit):
        res = cached_src(bb_src)
    assert res is not None
    assert 'bb_pkg' in res
    assert cached_src.last_fetch_info['fetch_type'] == 'git'

    # If GIT also fails, BITBUCKET's SkipManifestProvider is excluded from error logs
    with capture_logs(logging.ERROR) as records:
        bb_cache2 = DistributionCache('rolling', distribution_file_data=dist_data)
        cached_src2 = CachedSourceManifestProvider(bb_cache2, [BITBUCKET, GIT])
        with patch('rosdistro.manifest_provider.git._temp_git_clone', side_effect=RuntimeError('clone boom')):
            assert cached_src2(bb_src) is None
    assert len(records) == 1
    msg = records[0].getMessage()
    assert 'git():' in msg
    assert 'bitbucket():' not in msg


def test_engine_interface_definitions_reuse_tree_paths_and_handle_errors():
    from rosdistro.rate_limiter import HostRateLimitError

    files = {
        'pkg_a/package.xml': pkg_xml('pkg_a', '1.0.0'),
        'pkg_a/msg/Alpha.msg': '# Alpha comment\r\nint32 a  \r\n',
        'pkg_a/msg/BadUtf8.msg': 'placeholder',
        'pkg_a/msg/Missing.msg': None,
        'pkg_a/srv/Query.srv': 'string req\n---\nbool ok\n',
        'pkg_a/test/nested/package.xml': pkg_xml('nested'),
        'pkg_a/test/nested/msg/Nested.msg': 'int32 n\n',
        'pkg_a/ignored_sub/AMENT_IGNORE': '',
        'pkg_a/ignored_sub/msg/Ignored.msg': 'int32 ig\n',
    }
    provider = DictProvider(
        files=files,
        resolved_ref='e' * 40,
        file_errors={
            'pkg_a/msg/BadUtf8.msg': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte'),
        },
    )

    # 1. Requesting only *_definitions (without *_files) still discovers paths via partition_repo_tree
    stream = io.StringIO()
    with use_reporter(FetchReporter(debug=True, console_stream=stream)):
        cache = fetch_source_cache(
            provider,
            _src_repo(),
            filepaths=('msg_definitions', 'srv_definitions', 'action_definitions'),
            metadata=(),
        )

    pkg_a = cache.get_package_resources('pkg_a')
    assert 'msg_files' not in pkg_a
    assert 'srv_files' not in pkg_a
    assert 'action_files' not in pkg_a
    assert list(pkg_a['msg_definitions'].keys()) == [
        'msg/Alpha.msg', 'msg/BadUtf8.msg', 'msg/Missing.msg',
    ]
    assert pkg_a['msg_definitions']['msg/Alpha.msg'] == '# Alpha comment\r\nint32 a  \r\n'
    assert pkg_a['msg_definitions']['msg/BadUtf8.msg'] is None
    assert pkg_a['msg_definitions']['msg/Missing.msg'] is None
    assert pkg_a['srv_definitions'] == {'srv/Query.srv': 'string req\n---\nbool ok\n'}
    assert pkg_a['action_definitions'] == {}
    output = stream.getvalue()
    assert 'source:msg_definitions' in output
    assert 'source:srv_definitions' in output
    assert 'source:action_definitions' in output

    # 2. When *_definitions are NOT requested, zero read_file calls happen for .msg/.srv/.action
    no_def_provider = DictProvider(files={
        'pkg_a/package.xml': pkg_xml('pkg_a'),
        'pkg_a/msg/Alpha.msg': 'int32 a\n',
        'pkg_a/srv/Query.srv': '---\nbool ok\n',
        'pkg_a/action/Go.action': '---\n---\n',
    })
    fetch_source_cache(
        no_def_provider,
        _src_repo(),
        filepaths=('msg_files', 'srv_files', 'action_files'),
        metadata=(),
    )
    read_paths = [e[2] for e in no_def_provider.events if e[0] == 'read_file']
    assert read_paths == ['pkg_a/package.xml']

    # 3. Transient transport errors and HostRateLimitError propagate instead of poisoning cache
    for err in (
        RuntimeError('transient read failure'),
        HostRateLimitError('example.com', 5.0, reason='429'),
    ):
        fail_provider = DictProvider(
            files={'pkg_a/package.xml': pkg_xml('pkg_a'), 'pkg_a/msg/Alpha.msg': 'int32 a\n'},
            file_errors={'pkg_a/msg/Alpha.msg': err},
        )
        with pytest.raises(type(err)):
            fetch_source_cache(fail_provider, _src_repo(), filepaths=('msg_definitions',), metadata=())

    # 4. ManifestQuery.needs_tree recognizes *_definitions even on direct queries
    q_direct = ManifestQuery.for_release(_rel_repo(), 'pkg_a', ('msg_definitions',))
    assert q_direct.needs_tree is True


def test_repo_doc_and_exact_package_file_error_propagation_and_utf8_fallback():
    from urllib.error import URLError
    from rosdistro.rate_limiter import HostRateLimitError

    # C008: RepoDocResourceScanner skips non-UTF-8 README.md and falls back to README.rst
    fallback_provider = DictProvider(
        files={
            'README.md': 'bad',
            'README.rst': 'Fallback RST\n',
            'CONTRIBUTING.md': 'bad',
            'pkg_a/package.xml': pkg_xml('pkg_a'),
            'pkg_a/README.md': 'bad',
            'pkg_a/CHANGELOG.rst': 'Good changelog\n',
        },
        file_errors={
            'README.md': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
            'CONTRIBUTING.md': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
            'pkg_a/README.md': UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad'),
        },
    )
    rc = fetch_source_cache(
        fallback_provider,
        _src_repo(),
        filepaths=('README.md', 'CHANGELOG.rst'),
        metadata=('readme', 'contributing'),
    )
    assert rc.get_metadata('readme') == 'Fallback RST\n'
    assert rc.get_metadata('readme_filename') == 'README.rst'
    assert rc.get_metadata('contributing') is None
    assert 'README.md' not in rc.get_package_resources('pkg_a')
    assert rc.get_package_resources('pkg_a')['CHANGELOG.rst'] == 'Good changelog\n'

    # C008 & C017: Rate-limit, permanent, skip, and transport errors propagate with exact types
    for err in (
        HostRateLimitError('example.com', 5.0, reason='429'),
        PermanentManifestError('gone', repo_level=True),
        SkipManifestProvider('skip'),
        URLError('dns glitch'),
        TimeoutError('timed out'),
    ):
        repo_doc_fail = DictProvider(
            files={'README.md': 'x', 'pkg_a/package.xml': pkg_xml('pkg_a')},
            file_errors={'README.md': err},
        )
        with pytest.raises(type(err)) as exc_info:
            fetch_source_cache(repo_doc_fail, _src_repo(), filepaths=(), metadata=('readme',))
        if isinstance(err, PermanentManifestError):
            assert exc_info.value.repo_level is True

    for err in (
        HostRateLimitError('example.com', 5.0, reason='429'),
        PermanentManifestError('gone', repo_level=True),
        SkipManifestProvider('skip'),
    ):
        pkg_doc_fail = DictProvider(
            files={'pkg_a/package.xml': pkg_xml('pkg_a'), 'pkg_a/README.md': 'x'},
            file_errors={'pkg_a/README.md': err},
        )
        with pytest.raises(type(err)) as exc_info:
            fetch_source_cache(pkg_doc_fail, _src_repo(), filepaths=('README.md',), metadata=())
        if isinstance(err, PermanentManifestError):
            assert exc_info.value.repo_level is True


@pytest.mark.parametrize('bad_xml', [
    '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><package><name>&xxe;</name></package>',
    '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><package><name>&lol2;</name></package>',
    '<a>' * 130 + '</a>' * 130,
    '<package><name>unclosed</package>',
])
def test_engine_tree_query_rejects_unsafe_package_xml(bad_xml):
    provider = DictProvider(files={'package.xml': bad_xml})
    with patch('rosdistro.manifest_provider.engine.parse_package_string', side_effect=AssertionError('must not call')):
        with pytest.raises(PermanentManifestError):
            fetch_source_cache(provider, _src_repo(), filepaths=(), metadata=())

