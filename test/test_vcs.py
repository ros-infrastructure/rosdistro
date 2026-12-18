import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import logging
import os
import tempfile
import threading
from unittest.mock import patch

from rosdistro.common import rmtree
from rosdistro.distribution import Distribution
from rosdistro.distribution_cache import DistributionCache
from rosdistro.manifest_provider.cache import CachedManifestProvider, CachedSourceManifestProvider
from rosdistro.release_repository_specification import ReleaseRepositorySpecification
from rosdistro.repository_specification import RepositorySpecification
from rosdistro.source_repository_specification import SourceRepositorySpecification
import pytest

from rosdistro.vcs import (
    _extract_git_trace_target,
    _run_command,
    _version_gte,
    Git,
    is_permanent_git_checkout_error,
    is_permanent_git_error,
    non_interactive_git_env,
    normalize_git_url,
    ref_is_hash,
)

from .helpers import capture_logs as _capture_logs


class _AuthChallengeHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        auth = self.headers.get('Authorization', '')
        expected = 'Basic ' + base64.b64encode(b'validuser:validpass').decode()
        if auth == expected:
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-git-upload-pack-advertisement')
            self.end_headers()
            self.wfile.write(b'001e# service=git-upload-pack\n00000000')
            return
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="GitHub"')
        self.end_headers()
        self.wfile.write(b'remote: Repository not found.\n')

    def log_message(self, format, *args):
        pass


@contextmanager
def _auth_challenge_git_server(extra_gitconfig=''):
    server = HTTPServer(('127.0.0.1', 0), _AuthChallengeHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()

    temp_home = tempfile.mkdtemp('rosdistro_test_home')
    gitconfig_path = os.path.join(temp_home, '.gitconfig')
    with open(gitconfig_path, 'w') as f:
        f.write('[url "http://127.0.0.1:%d/"]\n' % port)
        f.write('\tinsteadOf = https://github.com/\n')
        if extra_gitconfig:
            f.write(extra_gitconfig)

    env_overrides = {
        'HOME': temp_home,
        'XDG_CONFIG_HOME': temp_home,
        'GIT_CONFIG_NOSYSTEM': '1',
        'SSH_ASKPASS': '/bin/sleep',
        'GIT_ASKPASS': '/bin/sleep',
        'DISPLAY': ':0',
        'no_proxy': '127.0.0.1,localhost',
        'NO_PROXY': '127.0.0.1,localhost',
    }
    try:
        with patch.dict(os.environ, env_overrides, clear=False):
            yield port
    finally:
        server.shutdown()
        server.server_close()
        rmtree(temp_home)


def test_non_interactive_git_env():
    base_env = {
        'PATH': '/usr/bin',
        'SSH_ASKPASS': '/usr/bin/ssh-askpass',
        'GIT_ASKPASS': '/usr/bin/git-askpass',
        'LC_ALL': 'de_DE.UTF-8',
        'LANGUAGE': 'de:fr',
    }
    env = non_interactive_git_env(base_env)
    assert env['GIT_TERMINAL_PROMPT'] == '0'
    assert env['GIT_ASKPASS'] == ''
    assert env['GCM_INTERACTIVE'] == 'never'
    assert env['SSH_ASKPASS_REQUIRE'] == 'never'
    assert 'SSH_ASKPASS' not in env
    assert 'LC_ALL' not in env
    assert env['LC_CTYPE'] == 'de_DE.UTF-8'
    assert env['LC_MESSAGES'] == 'C'
    assert env['LANGUAGE'] == 'C'
    assert env['GIT_HTTP_LOW_SPEED_LIMIT'] == '1000'
    assert env['GIT_HTTP_LOW_SPEED_TIME'] == '30'
    assert env['GIT_LFS_SKIP_SMUDGE'] == '1'
    assert 'BatchMode=yes' in env['GIT_SSH_COMMAND']
    assert 'ConnectTimeout=' in env['GIT_SSH_COMMAND']

    # Existing user overrides are preserved
    custom_env = non_interactive_git_env({
        'PATH': '/usr/bin',
        'GIT_HTTP_LOW_SPEED_TIME': '5',
        'GIT_LFS_SKIP_SMUDGE': '0',
        'GIT_SSH_COMMAND': 'ssh -i /tmp/key',
    })
    assert custom_env['GIT_HTTP_LOW_SPEED_TIME'] == '5'
    assert custom_env['GIT_LFS_SKIP_SMUDGE'] == '0'
    assert custom_env['GIT_SSH_COMMAND'] == 'ssh -i /tmp/key'


def test_git_command_does_not_prompt_on_credential_challenge():
    with _auth_challenge_git_server() as port:
        url = 'http://127.0.0.1:%d/owner/private-repo.git' % port
        with _capture_logs(level=logging.DEBUG) as records:
            result = Git().command('ls-remote', url)

        assert result['returncode'] != 0
        assert result['error']
        assert any(url in r.getMessage() for r in records)


def test_git_command_allows_non_interactive_credential_helper():
    helper_cfg = (
        '[credential]\n'
        '\thelper = "!f() { echo username=validuser; echo password=validpass; }; f"\n'
    )
    with _auth_challenge_git_server(extra_gitconfig=helper_cfg) as port:
        url = 'http://127.0.0.1:%d/owner/private-repo.git' % port
        result = Git().command('ls-remote', url)
        assert result['returncode'] == 0


def test_repository_specification_remote_refs_auth_failure():
    with _auth_challenge_git_server() as port:
        url = 'http://127.0.0.1:%d/owner/private-repo.git' % port
        repo = RepositorySpecification('private_repo', {'url': url})
        try:
            _ = repo.remote_refs
            assert False, 'Expected RuntimeError'
        except RuntimeError as e:
            assert url in str(e)
            assert 'Could not git ls-remote repository' in str(e)
            assert len(str(e)) > len('Could not git ls-remote repository "%s"' % url)


def test_cached_manifest_provider_logs_private_repo_failure():
    with _auth_challenge_git_server():
        dist_file_data = {
            'type': 'distribution',
            'version': 2,
            'repositories': {
                'fmi_adapter': {
                    'release': {
                        'url': 'https://github.com/boschresearch/fmi_adapter_ros2-release.git',
                        'version': '2.1.2-1',
                        'tags': {'release': 'release/rolling/{package}/{version}'},
                    }
                }
            }
        }
        cache = DistributionCache('rolling', distribution_file_data=dist_file_data)
        provider = CachedManifestProvider(cache, Distribution.default_manifest_providers)
        repo = ReleaseRepositorySpecification('fmi_adapter', {
            'url': 'https://github.com/boschresearch/fmi_adapter_ros2-release.git',
            'version': '2.1.2-1',
            'tags': {'release': 'release/rolling/{package}/{version}'},
        })

        with _capture_logs() as records:
            pkg_xml = provider('rolling', repo, 'fmi_adapter')

        assert pkg_xml is None
        error_msgs = [r.getMessage() for r in records if r.levelno == logging.ERROR]
        assert len(error_msgs) == 1
        assert 'Failed to fetch package.xml for package "fmi_adapter"' in error_msgs[0]
        assert 'fmi_adapter_ros2-release.git' in error_msgs[0]
        assert 'github_manifest_provider()' in error_msgs[0]
        # Auth denial on ls-remote is permanent, so git_manifest_provider clone fallback is skipped
        assert 'git_manifest_provider()' not in error_msgs[0]
        assert 'gitlab_manifest_provider()' not in error_msgs[0]
        assert 'tar_manifest_provider()' not in error_msgs[0]
        assert 'fmi_adapter' in cache.failed_release_packages
        assert cache.failed_release_packages['fmi_adapter']['permanent'] is True


def test_cached_source_manifest_provider_logs_private_repo_failure():
    with _auth_challenge_git_server() as port:
        url = 'http://127.0.0.1:%d/boschresearch/fmi_adapter_ros2.git' % port
        dist_file_data = {
            'type': 'distribution',
            'version': 2,
            'repositories': {
                'fmi_adapter': {
                    'source': {
                        'type': 'git',
                        'url': url,
                        'version': 'main',
                    }
                }
            }
        }
        cache = DistributionCache('rolling', distribution_file_data=dist_file_data)
        provider = CachedSourceManifestProvider(cache, Distribution.default_source_manifest_providers)
        repo = SourceRepositorySpecification('fmi_adapter', {
            'type': 'git',
            'url': url,
            'version': 'main',
        })

        with _capture_logs() as records:
            repo_cache = provider(repo)

        assert repo_cache is None
        error_msgs = [r.getMessage() for r in records if r.levelno == logging.ERROR]
        assert len(error_msgs) == 1
        assert 'Failed to fetch source package.xml files for repo "fmi_adapter"' in error_msgs[0]
        assert url in error_msgs[0]
        assert 'git_source_manifest_provider()' in error_msgs[0]


def test_distribution_cache_update_logs_private_source_repo():
    with _auth_challenge_git_server() as port:
        url = 'http://127.0.0.1:%d/boschresearch/fmi_adapter_ros2.git' % port
        dist_file_data = [{
            'type': 'distribution',
            'version': 2,
            'repositories': {
                'fmi_adapter': {
                    'source': {
                        'type': 'git',
                        'url': url,
                        'version': 'main',
                    }
                }
            }
        }]
        cache_data = {
            'type': 'cache',
            'version': 2,
            'name': 'rolling',
            'distribution_file': dist_file_data,
            'release_package_xmls': {},
            'source_repo_package_xmls': {
                'fmi_adapter': {
                    '_ref': '0123456789abcdef0123456789abcdef01234567',
                    'fmi_adapter': ['', '<package><name>fmi_adapter</name></package>'],
                }
            }
        }
        cache = DistributionCache('rolling', data=cache_data)
        with _capture_logs() as records:
            cache.update_distribution(dist_file_data)

        assert 'fmi_adapter' not in cache.source_repo_package_xmls
        assert 'fmi_adapter' in cache.failed_source_repos
        assert cache.failed_source_repos['fmi_adapter']['permanent'] is True
        warning_msgs = [r.getMessage() for r in records if r.levelno == logging.WARNING]
        assert len(warning_msgs) == 1
        assert 'Unable to check hash for branch main of %s' % url in warning_msgs[0]


def test_tar_repo_does_not_invoke_git_providers():
    dist_file_data = {
        'type': 'distribution',
        'version': 2,
        'repositories': {}
    }
    cache = DistributionCache('melodic', distribution_file_data=dist_file_data)
    repo = ReleaseRepositorySpecification('genmsg', {
        'url': 'https://github.com/ros-gbp/genmsg-release/archive/release/melodic/genmsg/0.5.16-1.tar.gz',
        'tags': {'release': '{package}-release-release-melodic-{package}-{version}'},
        'version': '0.5.16-1',
        'type': 'tar',
    })
    fake_xml = '<package><name>genmsg</name><version>0.5.16</version></package>'
    with patch('rosdistro.manifest_provider.tar.tar_manifest_provider', return_value=fake_xml) as mock_tar, \
            patch.object(Git, 'command') as mock_git_cmd:
        providers = Distribution.default_manifest_providers[:-1] + [mock_tar]
        provider = CachedManifestProvider(cache, providers)
        with _capture_logs() as records:
            pkg_xml = provider('melodic', repo, 'genmsg')

        assert '<name>genmsg</name>' in pkg_xml
        mock_git_cmd.assert_not_called()
        assert records == []


@pytest.mark.parametrize("version, required_version, expected", [
    ("2.50.0", "2.51.0", False),
    ("2.51.0", "2.51.0", True),
    ("2.52.0", "2.51.0", True),
    ("2.51.0-rc1", "2.51.0", False),
    ("2.51.0-rc1", "2.51.0-rc1", True),
    ("2.51.0-rc1", "2.51.0-rc2", False),
    ("2.51.0-rc1", "2.51.0-rc0", True),
    ("2.51.0-rc1", "2.51.0-rc0+post1", True),
    ("2.51.0-rc1", "2.51.0-rc1+post1", False),
    ("2.51.0.windows.1", "2.50.0", True),
    ("2.51.0.windows.1", "2.51.0", True),
    ("2.51.0.windows.1", "2.52", False),
    ("2.55.0.some.non.standard.suffix", "2.56.0", False),
    ("2.55.0.some.non.standard.suffix", "2.50.0", True),
])
def test_version_gte(version: str, required_version: str, expected: bool):
    assert _version_gte(version, required_version) == expected


@pytest.mark.parametrize('output', [
    'git version 2.54.0',
    'git version 2.54.0 (Apple Git-157)',
    'git version 2.54.0.windows.1',
])
def test_git_version_output(monkeypatch, output):
    monkeypatch.setattr(Git, '_client_version', None)
    monkeypatch.setattr(Git, 'command', lambda self, *args: {'output': output})
    assert Git.version_gte('2.54.0')
    assert not Git.version_gte('2.55.0')


@pytest.mark.parametrize("raw_url, expected_url", [
    ("file:/C:/Users/runneradmin/AppData/Local/Temp/ros_repo",
     "file:///C:/Users/runneradmin/AppData/Local/Temp/ros_repo"),
    ("file:/tmp/pytest-0/ros_repo", "file:///tmp/pytest-0/ros_repo"),
    ("FILE:/C:/Users/ros_repo", "file:///C:/Users/ros_repo"),
    ("file:///C:/Users/ros_repo", "file:///C:/Users/ros_repo"),
    ("file:///tmp/ros_repo", "file:///tmp/ros_repo"),
    ("https://github.com/ros/ros.git", "https://github.com/ros/ros.git"),
    ("git@github.com:ros/ros.git", "git@github.com:ros/ros.git"),
    ("/tmp/ros_repo", "/tmp/ros_repo"),
])
def test_normalize_git_url(raw_url, expected_url):
    assert normalize_git_url(raw_url) == expected_url


def test_ref_is_hash():
    assert ref_is_hash('0123456789abcdef0123456789abcdef01234567') is True
    assert ref_is_hash('0123456') is False
    assert ref_is_hash('kinetic-devel') is False
    assert ref_is_hash(None) is False


@pytest.mark.parametrize('error_text, expected', [
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", True),
    ("fatal: could not read Password for 'https://user@bitbucket.org': terminal prompts disabled", True),
    ("remote: Repository not found.\nfatal: repository 'https://github.com/a/b.git/' not found", True),
    ("fatal: repository 'https://example.com/foo.git/' not found", True),
    ("remote: Repository not found.\nfatal: unable to access 'https://example.com/a.git/': The requested URL returned error: 403", True),
    ("fatal: unable to access 'https://example.com/a.git/': The requested URL returned error: 404", True),
    ("fatal: unable to access 'https://example.com/a.git/': The requested URL returned error: 410", True),
    ("fatal: unable to update url base from redirection:\n  asked for: https://code.google.com/p/x/", True),
    ("ssh: Could not resolve hostname dead.example.invalid: Name or service not known", True),
    ("fatal: unable to access 'https://git.fawkesrobotics.org/f.git/': SSL: certificate subject name (other) does not match target hostname 'git.fawkesrobotics.org'", True),
    ("fatal: unable to access 'https://expired.example/r.git/': SSL certificate problem: certificate has expired", True),
    ("fatal: unable to access 'https://selfsigned.example/r.git/': server certificate verification failed", True),
    # Non-permanent / transient errors must NOT be classified as permanent
    ("fatal: unable to access 'https://example.com/a.git/': The requested URL returned error: 403", False),
    ("fatal: unable to access 'https://git.gitorious.org/x.git/': Could not resolve host: git.gitorious.org", False),
    ("fatal: unable to access 'https://example.com/a.git/': getaddrinfo failed", False),
    ("ssh: Could not resolve hostname github.com: Temporary failure in name resolution", False),
    ("fatal: unable to access 'https://github.com/a/b.git/': Name resolution: Try again", False),
    ("fatal: unable to access 'https://github.com/a/b.git/': The requested URL returned error: 429", False),
    ("remote: Too many requests / rate limit exceeded", False),
    ("fatal: unable to access 'https://example.com/a.git/': The requested URL returned error: 503", False),
    ("fatal: Remote branch deadbeef not found in upstream origin", False),
    ("Command timed out after 120 seconds", False),
    ("fatal: unable to access 'https://example.com/a.git/': Connection reset by peer", False),
    ("", False),
    (None, False),
])
def test_is_permanent_git_error(error_text, expected):
    assert is_permanent_git_error(error_text) is expected


@pytest.mark.parametrize('error_text, expected', [
    ("error: pathspec 'master' did not match any file(s) known to git", True),
    ("fatal: invalid reference: production-lunar", True),
    ("fatal: reference is not a tree: abc123", True),
    ("fatal: not a valid object name: missing_branch", True),
    ("fatal: unable to read tree", False),
    ("", False),
])
def test_is_permanent_git_checkout_error(error_text, expected):
    assert is_permanent_git_checkout_error(error_text) is expected


def test_repository_specification_remote_refs_caches_permanent_error_only():
    perm_calls = []

    def fake_perm_cmd(self, *args):
        perm_calls.append(args)
        return {
            'returncode': 128,
            'output': '',
            'error': "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
        }

    repo_perm = RepositorySpecification('dead_repo', {'url': 'https://github.com/org/dead-release.git'})
    with patch.object(Git, 'command', fake_perm_cmd):
        with pytest.raises(RuntimeError, match='terminal prompts disabled'):
            _ = repo_perm.remote_refs
        # Second access on the same repo object must raise cached error without running git again
        with pytest.raises(RuntimeError, match='terminal prompts disabled'):
            _ = repo_perm.remote_refs
    assert len(perm_calls) == 1

    # Transient error is NOT cached on the repo object
    transient_calls = []

    def fake_transient_cmd(self, *args):
        transient_calls.append(args)
        if len(transient_calls) == 1:
            return {'returncode': 128, 'output': '', 'error': 'The requested URL returned error: 503'}
        return {'returncode': 0, 'output': 'a' * 40 + '\trefs/tags/v1.0.0'}

    repo_transient = RepositorySpecification('flaky_repo', {'url': 'https://github.com/org/flaky.git'})
    with patch.object(Git, 'command', fake_transient_cmd):
        with pytest.raises(RuntimeError, match='503'):
            _ = repo_transient.remote_refs
        assert repo_transient.has_remote_tag('v1.0.0') is True
    assert len(transient_calls) == 2


def test_git_command_redacts_credentials_and_extracts_trace_target():
    import sys

    assert _extract_git_trace_target(('log', '-1', '--format=%cI', 'HEAD')) == 'HEAD'
    assert _extract_git_trace_target(('clone', '--depth', '1', 'https://u:s3cr3t@example.com/r.git', '.')) == 'https://example.com/r.git'
    assert _extract_git_trace_target(('ls-remote', '--', 'user:s3cr3t@github.com:org/r.git')) == 'github.com:org/r.git'
    assert _extract_git_trace_target(('--version',)) is None

    secret_url = 'https://user:TOPSECRET@example.com/org/repo.git?private_token=glpat-HIDDEN'
    res = _run_command([sys.executable, '-c', 'import sys; sys.stderr.write(sys.argv[1]); sys.exit(1)', secret_url])
    assert res['returncode'] == 1
    assert 'TOPSECRET' not in res['cmd'] and 'glpat-HIDDEN' not in res['cmd']
    assert 'TOPSECRET' not in res['error'] and 'glpat-HIDDEN' not in res['error']

    timed = _run_command([sys.executable, '-c', 'import time; time.sleep(5)', secret_url], timeout=0.05)
    assert timed['timed_out'] is True
    assert 'TOPSECRET' not in timed['error'] and 'glpat-HIDDEN' not in timed['error']

    with _capture_logs(level=logging.DEBUG) as records, \
            patch('rosdistro.vcs._run_command', return_value={
                'cmd': 'git ls-remote https://example.com/org/repo.git',
                'returncode': 128,
                'output': 'https://u:LEAKED@example.com/r.git',
                'error': '',
            }):
        Git().command('ls-remote', secret_url)
    assert records and all('LEAKED' not in r.getMessage() and 'TOPSECRET' not in r.getMessage() for r in records)
