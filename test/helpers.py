"""Shared fixtures, factories, and mock primitives for the rosdistro test suite."""

from contextlib import contextmanager
import gzip
import io
import json
import logging
import os
import subprocess
import tarfile
from unittest.mock import MagicMock
from urllib.error import HTTPError

from jsonschema import Draft202012Validator
import yaml

from rosdistro import logger as rosdistro_logger
from rosdistro.manifest_provider.engine import ManifestProvider, ManifestSession
from rosdistro.resource_scanners import get_resource_registry
from rosdistro.source_repository_cache import SourceRepositoryCache
from rosdistro.source_repository_specification import SourceRepositorySpecification

_VALIDATOR_CACHE = {}


def load_schema():
    """Return the composed Format 3 JSON schema (core + all registered scanners)."""
    return get_resource_registry().build_json_schema()


def load_validator():
    """Return a cached Draft202012Validator for the current registry's composed schema."""
    schema = load_schema()
    key = json.dumps(schema, sort_keys=True)
    validator = _VALIDATOR_CACHE.get(key)
    if validator is None:
        validator = Draft202012Validator(schema)
        _VALIDATOR_CACHE[key] = validator
    return validator


def validate_cache_data(data):
    """Validate serialized Format 3 cache *data* against the composed schema."""
    load_validator().validate(data)


def pkg_xml(name, version='1.0.0', exports=None, description=None, fmt=3):
    """Build a minimal valid ROS ``package.xml`` string."""
    desc = description if description is not None else '%s package' % name
    export_block = ''
    if exports:
        export_block = '  <export>\n%s\n  </export>\n' % exports
    return (
        '<?xml version="1.0"?>\n'
        '<package format="%s">\n'
        '  <name>%s</name>\n'
        '  <version>%s</version>\n'
        '  <description>%s</description>\n'
        '  <maintainer email="dev@example.com">Dev</maintainer>\n'
        '  <license>BSD</license>\n'
        '%s'
        '</package>\n'
    ) % (fmt, name, version, desc, export_block)


def src_repo(url='https://example.com/my_repo.git', repo_type='git', version='main', name='my_repo'):
    """Construct a ``SourceRepositorySpecification`` for tests."""
    data = {'type': repo_type, 'url': url}
    if version is not None:
        data['version'] = version
    return SourceRepositorySpecification(name, data)


def mock_http_response(body, headers=None, status=200):
    """Build a ``MagicMock`` resembling an ``urllib.request.urlopen`` response."""
    hdrs = dict(headers or {})
    if isinstance(body, (dict, list)):
        raw = json.dumps(body).encode('utf-8')
    elif isinstance(body, str):
        raw = body.encode('utf-8')
    else:
        raw = body
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = raw
    resp.headers = hdrs
    resp.getheader.side_effect = lambda k, default=None: hdrs.get(k, default)
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def build_tar_bytes(files_dict, prefix='', symlinks=None):
    """Create an in-memory ``.tar.gz`` archive from ``{rel_path: str|bytes}`` and optional symlinks."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name, content in files_dict.items():
            data = content.encode('utf-8') if isinstance(content, str) else content
            info = tarfile.TarInfo(name=prefix + name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            sym = tarfile.TarInfo(name=prefix + name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = target
            tar.addfile(sym)
    buf.seek(0)
    return buf.getvalue()


class MemorySession(ManifestSession):
    """In-memory ``ManifestSession`` backed by a ``MemoryProvider``."""

    def __init__(self, provider):
        self._provider = provider
        self.ref = provider.resolved_ref

    def list_files(self):
        return sorted(self._provider.files.keys())

    def prefetch_files(self, paths):
        self._provider.prefetched.append(list(paths))

    def read_file(self, path):
        self._provider.read_paths.append(path)
        if path in self._provider.read_errors:
            raise self._provider.read_errors[path]
        return self._provider.files.get(path)

    def fetch_metadata(self, keys):
        self._provider.metadata_queries.append(keys)
        if keys is None:
            return dict(self._provider.metadata)
        return {k: v for k, v in self._provider.metadata.items() if k in keys}


class MemoryProvider(ManifestProvider):
    """In-memory ``ManifestProvider`` for scanner and engine tests."""

    name = 'memory'

    def __init__(self, files, resolved_ref='a' * 40, metadata=None, read_errors=None):
        self.files = dict(files)
        self.resolved_ref = resolved_ref
        self.metadata = dict(metadata or {})
        self.read_errors = dict(read_errors or {})
        self.read_paths = []
        self.prefetched = []
        self.metadata_queries = []

    def accepts(self, repo):
        return True

    def open(self, query):
        return MemorySession(self)


def make_source_repo_cache(ref='a' * 40, packages=None, metadata=None, last_update_time=None, **meta_kwargs):
    """Build a ``SourceRepositoryCache`` with optional packages and repository metadata."""
    rc = SourceRepositoryCache.from_ref(ref)
    for pkg_name, pkg_data in (packages or {}).items():
        if isinstance(pkg_data, str):
            rc.add(pkg_name, pkg_name, pkg_data, 'package.xml')
        else:
            pkg_dict = dict(pkg_data)
            pkg_path = pkg_dict.pop('package_path', pkg_name)
            xml_str = pkg_dict.pop('package.xml', pkg_xml(pkg_name))
            rc.add(pkg_name, pkg_path, xml_str, 'package.xml')
            for res_key, res_val in pkg_dict.items():
                rc.add(pkg_name, pkg_path, res_val, res_key)
    combined_meta = dict(metadata or {})
    combined_meta.update(meta_kwargs)
    for key, val in combined_meta.items():
        rc.set_metadata(key, val)
    if last_update_time is not None:
        rc.set_last_update_time(last_update_time)
    return rc


def write_index_and_distros(
    tmp_path,
    distros_dict,
    index_name='index-v4.yaml',
    extra_dist_fields=None,
):
    """Write ``distribution.yaml`` files and an index v4 YAML; return index path string."""
    extra_dist_fields = extra_dist_fields or {}
    index_data = {'type': 'index', 'version': 4, 'distributions': {}}
    for dist_name, repos in distros_dict.items():
        dist_dir = tmp_path / dist_name
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / 'distribution.yaml').write_text(
            yaml.safe_dump({'type': 'distribution', 'version': 2, 'repositories': repos})
        )
        entry = {
            'distribution': ['%s/distribution.yaml' % dist_name],
            'distribution_status': 'active',
            'distribution_type': 'ros2',
            'python_version': 3,
        }
        entry.update(extra_dist_fields.get(dist_name, {}))
        index_data['distributions'][dist_name] = entry
    index_path = tmp_path / index_name
    index_path.write_text(yaml.safe_dump(index_data))
    return str(index_path)


def write_extended_cache_gz(path, cache):
    """Serialize *cache* as a Format 3 ``.json.gz`` file at *path*."""
    with gzip.open(str(path), 'wb') as f:
        f.write(json.dumps(cache.get_data(version=3)).encode('utf-8'))


def write_legacy_cache_gz(path, cache):
    """Serialize *cache* as a Format 2 ``.yaml.gz`` file at *path*."""
    with gzip.open(str(path), 'wb') as f:
        f.write(yaml.safe_dump(cache.get_data(version=2)).encode('utf-8'))


class _ListLogHandler(logging.Handler):
    def __init__(self, level=logging.NOTSET):
        super(_ListLogHandler, self).__init__(level=level)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@contextmanager
def capture_logs(level=logging.WARNING, target_logger=None):
    """Capture ``logging.LogRecord`` objects emitted by *target_logger* (default ``rosdistro.logger``)."""
    log = target_logger if target_logger is not None else rosdistro_logger
    handler = _ListLogHandler(level=level)
    old_level = log.level
    log.addHandler(handler)
    if log.level == logging.NOTSET or log.level > level:
        log.setLevel(level)
    try:
        yield handler.records
    finally:
        log.removeHandler(handler)
        log.setLevel(old_level)


def assert_all_dict_keys_str(obj, path='$'):
    """Assert recursively that every ``dict`` key in *obj* is a ``str``."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str), 'Non-str dict key %r (%s) at %s' % (k, type(k).__name__, path)
            assert_all_dict_keys_str(v, '%s.%s' % (path, k))
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            assert_all_dict_keys_str(item, '%s[%d]' % (path, i))


def sample_dist_file_data(repo_name='my_repo', url='https://github.com/org/my_repo.git', version='main'):
    """Return a minimal Format 2 distribution file dict with one source repo."""
    return {
        'type': 'distribution',
        'version': 2,
        'repositories': {
            repo_name: {
                'source': {'type': 'git', 'url': url, 'version': version},
            },
        },
    }


def init_git_repo(repo_dir, files, branch='main'):
    """Create a local git repo at *repo_dir* containing *files* and commit them."""
    for rel_path, content in files.items():
        full = repo_dir / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            full.write_bytes(content)
        else:
            full.write_text(content, encoding='utf-8')
    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    subprocess.run(['git', 'init', '-b', branch], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'add', '.'], cwd=repo_dir, check=True, env=git_env)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_dir, check=True, env=git_env)
    return repo_dir


def make_github_urlopen(
    files,
    sha='2' * 40,
    tree_sha='1' * 40,
    owner='org',
    repo='my_repo',
    repo_info=None,
    requested_urls=None,
    check_sha_accept=False,
    tarball_bytes=None,
    tarball_headers=None,
):
    """Build a mock ``urlopen`` for GitHub commits/tree/repo-info/tarball/raw endpoints."""
    raw_prefix = 'https://raw.githubusercontent.com/%s/%s/%s/' % (owner, repo, sha)
    tarball_url = 'https://codeload.github.com/%s/%s/tar.gz/%s' % (owner, repo, sha)

    def _urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if requested_urls is not None:
            requested_urls.append(url)
        if '/commits/' in url:
            if check_sha_accept:
                assert req.get_header('Accept') == 'application/vnd.github.sha'
            return mock_http_response(sha)
        if '/git/trees/' in url:
            return mock_http_response({
                'sha': tree_sha,
                'truncated': False,
                'tree': [{'path': p, 'type': 'blob'} for p in sorted(files)],
            })
        if tarball_bytes is not None and url == tarball_url:
            if callable(tarball_bytes):
                return tarball_bytes(url)
            hdrs = (
                {'Content-Length': str(len(tarball_bytes))}
                if tarball_headers is None else tarball_headers
            )
            return mock_http_response(tarball_bytes, headers=hdrs)
        if repo_info is not None and url.endswith('/repos/%s/%s' % (owner, repo)):
            return mock_http_response(repo_info)
        if url.startswith(raw_prefix):
            rel = url[len(raw_prefix):]
            if rel in files:
                return mock_http_response(files[rel])
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    return _urlopen


def make_gitlab_urlopen(
    files,
    sha='2' * 40,
    project_encoded='org%2Fmy_repo',
    project_info=None,
    committed_date=None,
    requested_urls=None,
):
    """Build a mock ``urlopen`` for GitLab commits/tree/project-info/raw endpoints."""
    commit_entry = {'id': sha}
    if committed_date:
        commit_entry['committed_date'] = committed_date

    def _urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        if requested_urls is not None:
            requested_urls.append(url)
        if '/repository/commits?' in url:
            return mock_http_response([commit_entry])
        if '/repository/tree?' in url:
            return mock_http_response([{'path': p, 'type': 'blob'} for p in sorted(files)])
        if project_info is not None and url.endswith('/projects/%s/' % project_encoded):
            return mock_http_response(project_info)
        for path, content in files.items():
            if '/repository/files/%s/raw?' % path.replace('/', '%2F') in url:
                return mock_http_response(content)
        raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))

    return _urlopen
