# Software License Agreement (BSD License)
#
# Copyright (c) 2013, Open Source Robotics Foundation, Inc.
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
#
#  * Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
#  * Redistributions in binary form must reproduce the above
#    copyright notice, this list of conditions and the following
#    disclaimer in the documentation and/or other materials provided
#    with the distribution.
#  * Neither the name of Open Source Robotics Foundation, Inc. nor
#    the names of its contributors may be used to endorse or promote
#    products derived from this software without specific prior
#    written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS
# FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
# COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT,
# INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
# BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
# LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN
# ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import base64
from contextlib import contextmanager
import gzip
import http.client
import io
import json
import os
import posixpath
import socket
import ssl
import tarfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote as urlquote
from urllib.request import Request, urlopen
import zlib

from rosdistro import logger
from rosdistro.fetch_reporter import report_sub_fetch
from rosdistro.manifest_provider import (
    PermanentManifestError,
    SkipManifestProvider,
    get_http_header,
    get_http_timeout,
    is_permanent_network_error,
    is_unauthenticated_http_url,
    normalize_prefetch_paths,
    normalize_tar_path,
    read_http_error_body,
    resolve_env_bool,
    resolve_env_int,
)
from rosdistro.manifest_provider.engine import (
    ManifestProvider,
    ManifestSession,
    fetch_release_file,
    fetch_source_cache,
)
from rosdistro.rate_limiter import (
    HostRateLimitError,
    _run_parallel,
    open_url_with_backoff,
    parse_retry_after,
)
from rosdistro.repository_specification import RepositorySpecification
from rosdistro.vcs import is_permanent_git_error, ref_is_hash

GITHUB_USER = os.getenv('GITHUB_USER', None)
GITHUB_PASSWORD = os.getenv('GITHUB_PASSWORD', None)
GITHUB_TOKEN = os.getenv('GITHUB_TOKEN', None)

ROSDISTRO_RETRY_MAX = int(os.getenv('ROSDISTRO_RETRY_MAX', '30'))

GITHUB_GRAPHQL_URL = 'https://api.github.com/graphql'
# Max repositories queried per GraphQL ref-validation request in resolve_github_remote_refs()
# (small payloads: only 40-char commit SHAs). Overridden by ROSDISTRO_GITHUB_GRAPHQL_BATCH_SIZE.
DEFAULT_GITHUB_GRAPHQL_BATCH_SIZE = 50
# Reserve of remaining GraphQL rate-limit points (out of 5,000/hr) below which batching stops
# and falls back to git ls-remote / raw.githubusercontent.com rather than exhausting the token.
DEFAULT_GITHUB_GRAPHQL_MIN_REMAINING = 50
# Minimum interface files in a repo before switching from raw.githubusercontent.com GETs to
# GraphQL blob prefetching.
DEFAULT_GITHUB_BLOB_BATCH_THRESHOLD = 10
# Max file blobs fetched per GraphQL query in _GitHubSession.prefetch_files().
# Overridden by ROSDISTRO_GITHUB_BLOB_BATCH_SIZE.
DEFAULT_GITHUB_BLOB_BATCH_SIZE = 50
# Minimum file count before _GitHubSession.prefetch_files() fetches a single commit
# tarball from codeload.github.com instead of many per-file raw or GraphQL requests.
DEFAULT_GITHUB_TARBALL_THRESHOLD_UNAUTH = 25
DEFAULT_GITHUB_TARBALL_THRESHOLD_AUTH = 100
DEFAULT_GITHUB_TARBALL_MAX_BYTES = 64 * 1024 * 1024
_TARBALL_DECOMPRESS_MULTIPLIER = 4
_TARBALL_MAX_SYMLINK_HOPS = 16
_BINARY_BLOB = object()
_GRAPHQL_TARGET_SELECTION = (
    '{ target { ... on Commit { oid } ... on Tag { target { ... on Commit { oid } } } } }'
)

_rate_limit_warn_lock = threading.Lock()
_rate_limit_warned = False

GITHUB_REPO_METADATA_FIELDS = {
    'stars': 'stargazers_count',
    'description': 'description',
    'tags': 'topics',
    'last_commit_time': 'pushed_at',
}


def _is_permanent_403(err):
    """Return True if *err* is an authoritative non-rate-limit GitHub 403."""
    if getattr(err, 'code', None) != 403:
        return False
    headers = getattr(err, 'headers', None)
    if parse_retry_after(get_http_header(headers, 'Retry-After')) is not None:
        return False
    remaining = get_http_header(headers, 'X-RateLimit-Remaining')
    if remaining is None or remaining == '0':
        return False
    body = read_http_error_body(err)
    lower_body = body.lower()
    if not body or 'rate limit' in lower_body or 'abuse' in lower_body:
        return False
    return True


def _is_definitive_github_failure(err, repo_url):
    """Return True when a GitHub HTTPError means git clone will also fail."""
    if not is_unauthenticated_http_url(repo_url):
        return False
    code = getattr(err, 'code', None)
    if code in (404, 410, 451):
        return True
    if code == 422:
        body = read_http_error_body(err).lower()
        if 'no commit found' in body:
            return True
    return _is_permanent_403(err)


def _warn_rate_limit_once(msg):
    global _rate_limit_warned
    with _rate_limit_warn_lock:
        if not _rate_limit_warned:
            _rate_limit_warned = True
            logger.warning(msg)
            return
    logger.debug(msg)


def _is_github_retryable(err, retry_after):
    if _is_permanent_403(err):
        return False
    return err.code in (403, 429) or (err.code == 503 and retry_after is not None)


def _is_github_tarball_retryable(err, retry_after):
    """Retry predicate for codeload.github.com, which omits X-RateLimit-Remaining headers."""
    code = getattr(err, 'code', None)
    if code == 429 or (code == 503 and retry_after is not None):
        return True
    if code == 403:
        if retry_after is not None:
            return True
        lower_body = read_http_error_body(err).lower()
        return 'rate limit' in lower_body or 'abuse' in lower_body
    return False


@contextmanager
def _github_open_url(
    url_or_req,
    *,
    fetch_type='github',
    is_retryable_fn=_is_github_retryable,
    warn_fn=_warn_rate_limit_once,
    rate_limit_hint='Set GITHUB_TOKEN to increase the rate limit.',
    provider_label='GitHub API',
    protocol='http',
    operation='http:get',
    detail=None,
):
    resp, slot_cm = open_url_with_backoff(
        url_or_req,
        urlopen_fn=urlopen,
        fetch_type=fetch_type,
        timeout=get_http_timeout(),
        retry_max=ROSDISTRO_RETRY_MAX,
        is_retryable_fn=is_retryable_fn,
        sleep_fn=time.sleep,
        warn_fn=warn_fn,
        rate_limit_hint=rate_limit_hint,
        provider_label=provider_label,
        protocol=protocol,
        operation=operation,
        detail=detail,
    )
    try:
        with resp:
            yield resp
    finally:
        if slot_cm is not None:
            slot_cm.__exit__(None, None, None)


def _get_url_contents(url):
    with _github_open_url(url) as resp:
        return resp.read().decode('utf-8')


def _build_github_api_request(url):
    req = Request(url)
    if GITHUB_TOKEN:
        req.add_header('Authorization', f'Bearer {GITHUB_TOKEN}')
    if GITHUB_USER and GITHUB_PASSWORD:
        credential_pair = '%s:%s' % (GITHUB_USER, GITHUB_PASSWORD)
        authheader = 'Basic %s' % base64.b64encode(credential_pair.encode()).decode()
        req.add_header('Authorization', authheader)
    return req


def _github_graphql_enabled():
    return resolve_env_bool('ROSDISTRO_GITHUB_GRAPHQL')


class _TarballLimitError(ValueError):
    """Raised when a commit tarball exceeds compressed or decompressed byte limits."""


def _download_tarball(url, max_bytes, detail=None):
    """Download *url* up to *max_bytes*, returning ``(raw_bytes, skip_reason)``."""
    with _github_open_url(
        url,
        fetch_type='github_tarball',
        is_retryable_fn=_is_github_tarball_retryable,
        warn_fn=logger.debug,
        rate_limit_hint=None,
        provider_label='GitHub Tarball',
        detail=detail,
    ) as resp:
        content_len = get_http_header(getattr(resp, 'headers', None), 'Content-Length')
        try:
            if content_len is not None and int(content_len) > max_bytes:
                return None, 'too_large=%s' % content_len
        except (TypeError, ValueError):
            pass
        raw = resp.read(max_bytes + 1)
    return (None, 'too_large=>%d' % max_bytes) if len(raw) > max_bytes else (raw, None)


def _resolve_tar_member(rel, regular_members, symlinks):
    """Resolve *rel* through in-repo symlinks (bounded hops), returning a regular TarInfo or None."""
    cur = rel
    seen = set()
    for _ in range(_TARBALL_MAX_SYMLINK_HOPS):
        if cur in regular_members:
            return regular_members[cur]
        if cur not in symlinks or cur in seen:
            return None
        seen.add(cur)
        link = symlinks[cur].replace('\\', '/')
        if not link or link.startswith('/'):
            return None
        target = posixpath.normpath(posixpath.join(posixpath.dirname(cur), link))
        if target in ('', '.', '..') or target.startswith('../'):
            return None
        cur = target
    return None


def _extract_tarball_blobs(raw, eligible, max_decompressed):
    """Decompress a commit tarball with an upper bound and decode *eligible* text blobs."""
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        tar_bytes = gz.read(max_decompressed + 1)
    if len(tar_bytes) > max_decompressed:
        raise _TarballLimitError('decompressed>%d' % max_decompressed)

    regular_members, symlinks = {}, {}
    staged, decoded_by_member = {}, {}
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode='r:') as tf:
        for member in tf.getmembers():
            _, sep, tail = normalize_tar_path(member.name).partition('/')
            if not sep or not tail:
                continue
            rel = posixpath.normpath(tail)
            if rel in ('', '.', '..') or rel.startswith(('../', '/')):
                continue
            if member.isfile():
                regular_members[rel] = member
                symlinks.pop(rel, None)
            elif member.issym():
                symlinks[rel] = member.linkname
                regular_members.pop(rel, None)

        for rel in eligible:
            member = _resolve_tar_member(rel, regular_members, symlinks)
            if member is None:
                if rel in symlinks:
                    staged[rel] = None
                continue
            mid = id(member)
            if mid not in decoded_by_member:
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                blob = extracted.read()
                try:
                    decoded_by_member[mid] = blob.decode('utf-8')
                except UnicodeDecodeError:
                    decoded_by_member[mid] = _BINARY_BLOB
            staged[rel] = decoded_by_member[mid]
    return staged


def _execute_github_graphql(query, token, batch_detail, label='batch', stop_event=None):
    """Execute one GitHub GraphQL query with backoff, error path parsing, and rate-limit cutoff.

    Returns ``(data, errored_roots, errored_fields, stop_remaining, had_error)``.
    """
    req = Request(
        GITHUB_GRAPHQL_URL,
        data=json.dumps({'query': query}).encode('utf-8'),
        method='POST',
    )
    req.add_header('Authorization', 'Bearer %s' % token)
    req.add_header('Content-Type', 'application/json')
    req.add_header('Accept', 'application/json')
    try:
        with _github_open_url(
            req,
            fetch_type='github_graphql',
            provider_label='GitHub GraphQL API',
            protocol='http_graphql',
            operation='http:post',
            detail=batch_detail,
        ) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
    except HostRateLimitError as e:
        if stop_event is not None:
            stop_event.set()
        logger.debug('GitHub GraphQL %s stopped due to rate limit: %s' % (label, e))
        return None, set(), set(), True, True
    except HTTPError as e:
        stop = e.code in (401, 403, 429)
        if stop and stop_event is not None:
            stop_event.set()
        logger.debug('GitHub GraphQL %s failed with HTTP %s: %s' % (label, e.code, e))
        return None, set(), set(), stop, True
    except (URLError, TimeoutError, socket.timeout, OSError, ValueError, TypeError) as e:
        logger.debug('GitHub GraphQL %s failed: %s' % (label, e))
        return None, set(), set(), False, True

    if not isinstance(payload, dict):
        return None, set(), set(), False, True

    stop_remaining = False
    errored_roots = set()
    errored_fields = set()
    raw_errors = payload.get('errors')
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if not isinstance(err, dict):
                continue
            if str(err.get('type') or '').upper() == 'RATE_LIMITED':
                stop_remaining = True
            err_path = err.get('path')
            if isinstance(err_path, list) and err_path:
                if len(err_path) == 1:
                    errored_roots.add(err_path[0])
                else:
                    errored_fields.add((err_path[0], err_path[1]))

    data = payload.get('data')
    if isinstance(data, dict):
        rate_limit = data.get('rateLimit')
        if isinstance(rate_limit, dict):
            remaining = rate_limit.get('remaining')
            if (
                isinstance(remaining, (int, float))
                and not isinstance(remaining, bool)
                and remaining < DEFAULT_GITHUB_GRAPHQL_MIN_REMAINING
            ):
                stop_remaining = True
                logger.debug(
                    'GitHub GraphQL rate limit low (remaining=%s); stopping remaining %s.'
                    % (remaining, label)
                )
    else:
        data = None

    if stop_remaining and stop_event is not None:
        stop_event.set()
    return data, errored_roots, errored_fields, stop_remaining, False


def _build_graphql_blobs_query(owner, name, commit_sha, indexed_paths):
    lines = [
        'query {',
        '  repository(owner: %s, name: %s) {' % (json.dumps(owner), json.dumps(name)),
    ]
    for idx, path in indexed_paths:
        expr = '%s:%s' % (commit_sha, path)
        lines.append(
            '    f%d: object(expression: %s) { ... on Blob { text isBinary } }'
            % (idx, json.dumps(expr))
        )
    lines.append('  }')
    lines.append('  rateLimit { remaining resetAt cost }')
    lines.append('}')
    return '\n'.join(lines)


class _GitHubSession(ManifestSession):

    def __init__(self, query):
        self._query = query
        self._server, self._path = query.repo.get_url_parts()
        self.ref = None
        self._prefetched_files = {}
        self._tarball_attempted = False
        if query.ref_is_tag:
            try:
                has_tag = query.repo.has_remote_tag(query.ref)
            except RuntimeError as e:
                if is_permanent_git_error(str(e)):
                    raise PermanentManifestError(str(e), repo_level=True) from e
                raise
            if not has_tag:
                raise PermanentManifestError('specified tag "%s" is not a git tag' % query.ref)

    def _resolve_commit_sha(self):
        ref_str = str(self._query.ref)
        if ref_is_hash(ref_str):
            return ref_str
        quoted_version = urlquote(ref_str, safe='/')
        commit_url = 'https://api.github.com/repos/%s/commits/%s' % (self._path, quoted_version)
        req = _build_github_api_request(commit_url)
        req.add_header('Accept', 'application/vnd.github.sha')
        try:
            body = _get_url_contents(req).strip()
        except HTTPError as e:
            if _is_definitive_github_failure(e, self._query.repo.url):
                raise PermanentManifestError(
                    'Unable to resolve commit SHA from %s: %s' % (commit_url, e),
                    repo_level=(getattr(e, 'code', None) != 422),
                ) from e
            raise RuntimeError('Unable to resolve commit SHA from %s: %s' % (commit_url, e)) from e
        except (URLError, TimeoutError, socket.timeout, ssl.SSLError, socket.gaierror) as e:
            if is_permanent_network_error(e):
                raise PermanentManifestError(
                    'Unable to resolve commit SHA from %s: %s' % (commit_url, e),
                    repo_level=True,
                ) from e
            raise RuntimeError('Unable to resolve commit SHA from %s: %s' % (commit_url, e)) from e

        if body.startswith('{'):
            commit_json = json.loads(body)
            body = str(commit_json['sha']).strip()
        if not body:
            raise RuntimeError('Empty commit SHA returned from %s' % commit_url)
        return body

    def list_files(self):
        commit_sha = self._resolve_commit_sha()
        quoted_sha = urlquote(commit_sha, safe='/')
        tree_url = 'https://api.github.com/repos/%s/git/trees/%s?recursive=1' % (
            self._path, quoted_sha
        )
        req = _build_github_api_request(tree_url)
        try:
            tree_json = json.loads(_get_url_contents(req))
        except HTTPError as e:
            if _is_definitive_github_failure(e, self._query.repo.url):
                raise PermanentManifestError(
                    'Unable to fetch JSON tree from %s: %s' % (tree_url, e),
                    repo_level=(getattr(e, 'code', None) != 422),
                ) from e
            raise RuntimeError('Unable to fetch JSON tree from %s: %s' % (tree_url, e)) from e
        except (URLError, TimeoutError, socket.timeout, ssl.SSLError, socket.gaierror) as e:
            if is_permanent_network_error(e):
                raise PermanentManifestError(
                    'Unable to fetch JSON tree from %s: %s' % (tree_url, e),
                    repo_level=True,
                ) from e
            raise RuntimeError('Unable to fetch JSON tree from %s: %s' % (tree_url, e)) from e

        if tree_json['truncated']:
            raise RuntimeError('JSON tree is truncated, must perform full clone.')

        self.ref = commit_sha
        return [
            obj['path']
            for obj in tree_json['tree']
            if obj.get('type', 'blob') not in ('tree', 'commit')
        ]

    def _prefetch_via_tarball(self, owner, name, eligible):
        """Fetch the commit tarball once and populate ``_prefetched_files`` for *eligible* paths."""
        self._tarball_attempted = True
        max_bytes = resolve_env_int(
            'ROSDISTRO_GITHUB_TARBALL_MAX_BYTES', DEFAULT_GITHUB_TARBALL_MAX_BYTES
        )
        url = 'https://codeload.github.com/%s/%s/tar.gz/%s' % (
            urlquote(owner, safe=''),
            urlquote(name, safe=''),
            urlquote(self.ref, safe=''),
        )
        req_detail = 'requested=%d' % len(eligible)
        with report_sub_fetch(
            '%s:tarball_prefetch' % self._query.label,
            self._query.repo.name,
            'github_tarball',
            detail=req_detail,
        ) as ctx:
            try:
                raw, skip_reason = _download_tarball(url, max_bytes, detail=req_detail)
            except (
                HostRateLimitError, HTTPError, URLError, http.client.HTTPException,
                TimeoutError, socket.timeout, ssl.SSLError, OSError,
            ) as e:
                ctx.status = 'failed'
                logger.debug('GitHub tarball prefetch failed for %s/%s: %s' % (owner, name, e))
                return False
            if skip_reason:
                ctx.status = 'skip'
                ctx.detail = skip_reason
                return False
            try:
                staged = _extract_tarball_blobs(
                    raw, eligible, max_bytes * _TARBALL_DECOMPRESS_MULTIPLIER
                )
            except _TarballLimitError as e:
                ctx.status = 'skip'
                ctx.detail = str(e)
                return False
            except (tarfile.TarError, zlib.error, EOFError, OSError) as e:
                ctx.status = 'failed'
                logger.debug('GitHub tarball extraction failed for %s/%s: %s' % (owner, name, e))
                return False

            self._prefetched_files.update(staged)
            ctx.detail = 'requested=%d, resolved=%d, bytes=%d' % (
                len(eligible), len(staged), len(raw)
            )
            if not staged:
                ctx.status = 'not_found'
                return False
            return True

    def prefetch_files(self, paths):
        """Batch-prefetch text blobs via commit tarball (large sets) or GitHub GraphQL."""
        if not self.ref:
            return
        parts = self._path.strip('/').split('/')
        if len(parts) != 2:
            return
        owner, name = parts
        if not owner or not name or _has_control_chars(owner) or _has_control_chars(name):
            return

        eligible = normalize_prefetch_paths(paths, self._prefetched_files, reject_control_chars=True)
        if not eligible:
            return

        token = _get_github_token()
        use_graphql = _github_graphql_enabled() and bool(token)
        tarball_threshold = resolve_env_int(
            'ROSDISTRO_GITHUB_TARBALL_THRESHOLD',
            DEFAULT_GITHUB_TARBALL_THRESHOLD_AUTH if use_graphql else DEFAULT_GITHUB_TARBALL_THRESHOLD_UNAUTH,
        )
        if (
            not self._tarball_attempted
            and resolve_env_bool('ROSDISTRO_GITHUB_TARBALL')
            and len(eligible) >= tarball_threshold
            and self._prefetch_via_tarball(owner, name, eligible)
        ):
            eligible = [p for p in eligible if p not in self._prefetched_files]

        if not use_graphql or len(eligible) < DEFAULT_GITHUB_BLOB_BATCH_THRESHOLD:
            return

        batch_size = resolve_env_int('ROSDISTRO_GITHUB_BLOB_BATCH_SIZE', DEFAULT_GITHUB_BLOB_BATCH_SIZE)
        batches = [
            list(enumerate(eligible[start:start + batch_size]))
            for start in range(0, len(eligible), batch_size)
        ]
        total_batches = len(batches)
        resolved_count = 0
        had_error = False

        with report_sub_fetch(
            '%s:interface_prefetch' % self._query.label,
            self._query.repo.name,
            'github_graphql',
            detail='requested=%d' % len(eligible),
        ) as ctx:
            for batch_idx, indexed_chunk in enumerate(batches):
                gql_query = _build_graphql_blobs_query(owner, name, self.ref, indexed_chunk)
                batch_detail = 'batch=%d/%d, files=%d' % (
                    batch_idx + 1, total_batches, len(indexed_chunk)
                )
                data, errored_roots, errored_fields, stop_remaining, batch_err = (
                    _execute_github_graphql(gql_query, token, batch_detail, label='blob prefetch')
                )
                if batch_err:
                    had_error = True
                if isinstance(data, dict) and 'repository' not in errored_roots:
                    repo_data = data.get('repository')
                    if isinstance(repo_data, dict):
                        for idx, path in indexed_chunk:
                            field_name = 'f%d' % idx
                            if ('repository', field_name) in errored_fields or field_name not in repo_data:
                                continue
                            obj = repo_data[field_name]
                            if obj is None:
                                self._prefetched_files[path] = None
                                resolved_count += 1
                            elif isinstance(obj, dict):
                                if obj.get('isBinary') is True:
                                    self._prefetched_files[path] = _BINARY_BLOB
                                    resolved_count += 1
                                elif isinstance(obj.get('text'), str):
                                    self._prefetched_files[path] = obj['text']
                                    resolved_count += 1
                if stop_remaining:
                    break

            ctx.detail = 'requested=%d, resolved=%d, batches=%d' % (
                len(eligible), resolved_count, total_batches
            )
            if resolved_count == 0 and had_error:
                ctx.status = 'failed'

    def read_file(self, path):
        norm_path = path.replace('\\', '/').strip('/') if isinstance(path, str) else path
        if norm_path in self._prefetched_files:
            cached = self._prefetched_files[norm_path]
            if cached is _BINARY_BLOB:
                raise UnicodeDecodeError(
                    'utf-8', b'', 0, 1, 'GitHub prefetch reported binary blob for "%s"' % norm_path
                )
            return cached
        if self._query.ref_is_tag:
            tag_prefetched = getattr(self._query.repo, '_prefetched_tag_files', None)
            if isinstance(tag_prefetched, dict):
                tag_key = (self._query.ref, norm_path)
                if tag_key in tag_prefetched:
                    return tag_prefetched[tag_key]
        ref_segment = (
            self.ref if self.ref is not None else urlquote(str(self._query.ref), safe='/')
        )
        quoted_path = urlquote(path, safe='/')
        url = 'https://raw.githubusercontent.com/%s/%s/%s' % (self._path, ref_segment, quoted_path)
        try:
            return _get_url_contents(url)
        except HTTPError as e:
            if e.code == 404:
                return None
            raise
        except (URLError, TimeoutError, socket.timeout, ssl.SSLError, socket.gaierror) as e:
            if is_permanent_network_error(e):
                raise PermanentManifestError(
                    'Failed to fetch "%s": %s' % (url, e),
                    repo_level=True,
                ) from e
            raise RuntimeError('Failed to fetch "%s": %s' % (url, e)) from e

    def fetch_metadata(self, keys):
        result = {}
        if keys is None or any(k in GITHUB_REPO_METADATA_FIELDS for k in keys):
            repo_url = 'https://api.github.com/repos/%s' % self._path
            repo_req = _build_github_api_request(repo_url)
            with report_sub_fetch(
                '%s:metadata:repo_info' % self._query.label,
                self._query.repo.name,
                'github',
            ) as ctx:
                try:
                    repo_json = json.loads(_get_url_contents(repo_req))
                    for meta_key, api_field in GITHUB_REPO_METADATA_FIELDS.items():
                        if (keys is None or meta_key in keys) and api_field in repo_json:
                            result[meta_key] = repo_json[api_field]
                except (URLError, TimeoutError, socket.timeout, HostRateLimitError):
                    ctx.status = 'failed'
        return result


class GitHubProvider(ManifestProvider):

    name = 'github'

    def accepts(self, repo):
        if getattr(repo, 'type', 'git') != 'git':
            raise SkipManifestProvider('Cannot handle non-git repository.')
        server, _ = repo.get_url_parts()
        if not server.endswith('github.com'):
            raise SkipManifestProvider('can not handle non github urls')

    def open(self, query):
        return _GitHubSession(query)

    def is_permanent_error(self, err, repo):
        return _is_definitive_github_failure(err, repo.url) or is_permanent_network_error(err)

    def missing_is_permanent(self, repo):
        return is_unauthenticated_http_url(repo.url)


GITHUB = GitHubProvider()


def github_manifest_provider(_dist_name, repo, pkg_name, filepath='package.xml'):
    assert repo.version
    return fetch_release_file(GITHUB, repo, pkg_name, filepath)


github_manifest_provider._unified_provider = GITHUB


def github_source_manifest_provider(repo, filepaths=None, metadata=None):
    return fetch_source_cache(GITHUB, repo, filepaths=filepaths, metadata=metadata)


github_source_manifest_provider._unified_provider = GITHUB


def _get_github_token():
    env_token = os.getenv('GITHUB_TOKEN')
    if env_token is not None:
        return env_token or None
    return GITHUB_TOKEN or None


def _has_control_chars(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _parse_github_owner_repo(url):
    if not url or not isinstance(url, str):
        return None
    match = RepositorySpecification.VCS_REGEX.match(url.strip())
    if not match:
        return None
    server, path = match.groups()
    if server.rsplit('@', 1)[-1].lower() != 'github.com':
        return None
    parts = path.strip('/').split('/')
    if len(parts) != 2:
        return None
    owner, name = parts
    if not owner or not name or _has_control_chars(owner) or _has_control_chars(name):
        return None
    return owner, name


def _extract_graphql_commit_oid(ref_obj):
    if not isinstance(ref_obj, dict):
        return None
    target = ref_obj.get('target')
    if not isinstance(target, dict):
        return None
    oid = target.get('oid')
    if not oid:
        inner = target.get('target')
        if isinstance(inner, dict):
            oid = inner.get('oid')
    if isinstance(oid, str) and ref_is_hash(oid):
        return oid
    return None


def _build_graphql_refs_query(batch):
    lines = ['query {']
    for repo_alias, owner, name, version_entries in batch:
        lines.append('  %s: repository(owner: %s, name: %s) {' % (
            repo_alias, json.dumps(owner), json.dumps(name),
        ))
        for idx, ver_str, _ in version_entries:
            if ver_str.startswith('refs/'):
                lines.append('    q%d: ref(qualifiedName: %s) %s' % (
                    idx, json.dumps(ver_str), _GRAPHQL_TARGET_SELECTION,
                ))
            else:
                lines.append('    h%d: ref(qualifiedName: %s) %s' % (
                    idx, json.dumps('refs/heads/' + ver_str), _GRAPHQL_TARGET_SELECTION,
                ))
                lines.append('    t%d: ref(qualifiedName: %s) %s' % (
                    idx, json.dumps('refs/tags/' + ver_str), _GRAPHQL_TARGET_SELECTION,
                ))
        lines.append('  }')
    lines.append('  rateLimit { remaining resetAt cost }')
    lines.append('}')
    return '\n'.join(lines)


def _resolve_graphql_batch_size(batch_size):
    if batch_size is not None:
        return max(1, int(batch_size))
    return resolve_env_int('ROSDISTRO_GITHUB_GRAPHQL_BATCH_SIZE', DEFAULT_GITHUB_GRAPHQL_BATCH_SIZE)


def resolve_github_remote_refs(url_version_pairs, batch_size=None, max_workers=1):
    """Batch-resolve ``github.com`` ``(url, version)`` pairs to peeled commit SHAs via GraphQL.

    Returns a ``dict[(url, version), commit_sha]`` containing only cleanly resolved refs;
    ambiguous, missing, errored, or unauthenticated entries are omitted so callers fall back
    to ``git ls-remote`` without recording false negative-cache entries.
    """
    if not _github_graphql_enabled():
        return {}
    token = _get_github_token()
    if not token:
        return {}

    grouped = {}
    for pair in url_version_pairs:
        if not pair or len(pair) != 2:
            continue
        url, version = pair
        if version is None:
            continue
        ver_str = str(version)
        if not ver_str or ref_is_hash(ver_str) or _has_control_chars(ver_str):
            continue
        parsed = _parse_github_owner_repo(url)
        if parsed is None:
            continue
        owner, name = parsed
        repo_key = (owner.lower(), name.lower())
        entry = grouped.get(repo_key)
        if entry is None:
            entry = (owner, name, {})
            grouped[repo_key] = entry
        pairs_for_ver = entry[2].setdefault(ver_str, [])
        if pair not in pairs_for_ver:
            pairs_for_ver.append(pair)

    if not grouped:
        return {}

    effective_batch_size = _resolve_graphql_batch_size(batch_size)
    repo_items = list(grouped.values())
    batches = []
    for start in range(0, len(repo_items), effective_batch_size):
        chunk = repo_items[start:start + effective_batch_size]
        batch = []
        for r_idx, (owner, name, versions_map) in enumerate(chunk):
            version_entries = [
                (v_idx, ver_str, orig_pairs)
                for v_idx, (ver_str, orig_pairs) in enumerate(versions_map.items())
            ]
            batch.append(('r%d' % r_idx, owner, name, version_entries))
        batches.append(batch)

    stop_graphql = threading.Event()
    total_batches = len(batches)
    indexed_batches = list(enumerate(batches))

    def _run_batch(item):
        batch_idx, batch = item
        if stop_graphql.is_set():
            return {}
        query = _build_graphql_refs_query(batch)
        batch_detail = 'batch=%d/%d, repos=%d' % (batch_idx + 1, total_batches, len(batch))
        data, errored_repos, errored_fields, _, _ = _execute_github_graphql(
            query, token, batch_detail, label='batch', stop_event=stop_graphql
        )
        if not isinstance(data, dict):
            return {}

        batch_resolved = {}
        for repo_alias, _owner, _name, version_entries in batch:
            if repo_alias in errored_repos:
                continue
            repo_data = data.get(repo_alias)
            if not isinstance(repo_data, dict):
                continue
            for idx, ver_str, orig_pairs in version_entries:
                if ver_str.startswith('refs/'):
                    q_field = 'q%d' % idx
                    if (repo_alias, q_field) in errored_fields:
                        continue
                    oid = _extract_graphql_commit_oid(repo_data.get(q_field))
                else:
                    h_field = 'h%d' % idx
                    t_field = 't%d' % idx
                    if (repo_alias, h_field) in errored_fields or (repo_alias, t_field) in errored_fields:
                        continue
                    head_oid = _extract_graphql_commit_oid(repo_data.get(h_field))
                    tag_oid = _extract_graphql_commit_oid(repo_data.get(t_field))
                    if head_oid and tag_oid and head_oid != tag_oid:
                        continue
                    oid = tag_oid or head_oid
                if oid:
                    for orig_pair in orig_pairs:
                        batch_resolved[orig_pair] = oid
        return batch_resolved

    effective_workers = min(max(1, int(max_workers or 1)), 4)
    resolved = {}
    for batch_result in _run_parallel(indexed_batches, _run_batch, effective_workers, 'rosdistro-gql'):
        if batch_result:
            resolved.update(batch_result)
    return resolved


def _build_graphql_release_query(batch):
    lines = ['query {']
    for repo_alias, owner, name, tag_entries in batch:
        lines.append('  %s: repository(owner: %s, name: %s) {' % (
            repo_alias, json.dumps(owner), json.dumps(name),
        ))
        for t_idx, tag_str, _orig_urls, paths in tag_entries:
            qual_tag = tag_str if tag_str.startswith('refs/') else ('refs/tags/' + tag_str)
            lines.append('    t%d: ref(qualifiedName: %s) %s' % (
                t_idx, json.dumps(qual_tag), _GRAPHQL_TARGET_SELECTION,
            ))
            for f_idx, path in enumerate(paths):
                expr = '%s:%s' % (qual_tag, path)
                lines.append(
                    '    f%d_%d: object(expression: %s) { ... on Blob { text isBinary } }'
                    % (t_idx, f_idx, json.dumps(expr))
                )
        lines.append('  }')
    lines.append('  rateLimit { remaining resetAt cost }')
    lines.append('}')
    return '\n'.join(lines)


def prefetch_github_release_resources(
    requests, batch_size=None, blob_batch_size=None, max_workers=1
):
    """Batch-verify GitHub release tags and prefetch requested release files via GraphQL.

    *requests* is an iterable of ``(repo_url, release_tag, filepaths)`` tuples.
    Returns ``(verified_tags, prefetched_files)`` where:
    - ``verified_tags`` maps ``(repo_url, release_tag) -> commit_sha`` for tags confirmed to exist.
    - ``prefetched_files`` maps ``(repo_url, release_tag, norm_filepath) -> str | None`` for files
      cleanly resolved on a verified tag (``None`` means confirmed absent at that tag).

    Missing, binary, errored, or unauthenticated entries are omitted so callers fall back
    to ``has_remote_tag()`` / ``raw.githubusercontent.com`` without changing error semantics.
    """
    if not _github_graphql_enabled():
        return {}, {}
    token = _get_github_token()
    if not token:
        return {}, {}

    # Group by (owner.lower(), name.lower()) -> (owner, name, {tag: (set(orig_urls), list(norm_paths))})
    grouped = {}
    for item in requests:
        if not item or len(item) != 3:
            continue
        url, tag, filepaths = item
        if not tag or not isinstance(tag, str) or _has_control_chars(tag):
            continue
        parsed = _parse_github_owner_repo(url)
        if parsed is None:
            continue
        owner, name = parsed
        norm_paths = []
        for raw_fp in (filepaths or ()):
            if not isinstance(raw_fp, str):
                continue
            norm = raw_fp.replace('\\', '/').strip('/')
            if norm and not _has_control_chars(norm) and norm not in norm_paths:
                norm_paths.append(norm)
        if not norm_paths:
            continue
        repo_key = (owner.lower(), name.lower())
        entry = grouped.get(repo_key)
        if entry is None:
            entry = (owner, name, {})
            grouped[repo_key] = entry
        tag_map = entry[2]
        tag_entry = tag_map.get(tag)
        if tag_entry is None:
            tag_entry = (set(), [])
            tag_map[tag] = tag_entry
        tag_entry[0].add(url)
        for p in norm_paths:
            if p not in tag_entry[1]:
                tag_entry[1].append(p)

    if not grouped:
        return {}, {}

    max_repos = _resolve_graphql_batch_size(batch_size)
    max_blobs = (
        max(1, int(blob_batch_size))
        if blob_batch_size is not None
        else resolve_env_int('ROSDISTRO_GITHUB_BLOB_BATCH_SIZE', DEFAULT_GITHUB_BLOB_BATCH_SIZE)
    )

    # Pack into batches bounded by both max_repos and max_blobs.
    batches = []
    cur_batch = []
    cur_blobs = 0

    def _flush_batch():
        nonlocal cur_batch, cur_blobs
        if cur_batch:
            numbered = [
                ('r%d' % r_idx, owner, name, [
                    (t_idx, t_str, urls, paths)
                    for t_idx, (t_str, urls, paths) in enumerate(t_entries)
                ])
                for r_idx, (owner, name, t_entries) in enumerate(cur_batch)
            ]
            batches.append(numbered)
            cur_batch = []
            cur_blobs = 0

    for owner, name, tag_map in grouped.values():
        cur_repo_tags = []
        for tag_str, (orig_urls, paths) in tag_map.items():
            # Split paths if a single tag somehow asks for > max_blobs files
            for p_start in range(0, len(paths), max_blobs):
                path_slice = paths[p_start:p_start + max_blobs]
                slice_cost = len(path_slice)
                if (
                    (cur_batch or cur_repo_tags)
                    and (
                        cur_blobs + slice_cost > max_blobs
                        or (not cur_repo_tags and len(cur_batch) >= max_repos)
                    )
                ):
                    if cur_repo_tags:
                        cur_batch.append((owner, name, cur_repo_tags))
                        cur_repo_tags = []
                    _flush_batch()
                cur_repo_tags.append((tag_str, tuple(orig_urls), path_slice))
                cur_blobs += slice_cost
        if cur_repo_tags:
            if len(cur_batch) >= max_repos:
                _flush_batch()
            cur_batch.append((owner, name, cur_repo_tags))
    _flush_batch()

    stop_graphql = threading.Event()
    total_batches = len(batches)
    indexed_batches = list(enumerate(batches))

    def _run_batch(item):
        batch_idx, batch = item
        if stop_graphql.is_set():
            return {}, {}
        query = _build_graphql_release_query(batch)
        blob_count = sum(len(paths) for _, _, _, t_entries in batch for _, _, _, paths in t_entries)
        batch_detail = 'batch=%d/%d, repos=%d, files=%d' % (
            batch_idx + 1, total_batches, len(batch), blob_count,
        )
        data, errored_repos, errored_fields, _, _ = _execute_github_graphql(
            query, token, batch_detail, label='release batch', stop_event=stop_graphql
        )
        if not isinstance(data, dict):
            return {}, {}

        batch_tags = {}
        batch_files = {}
        for repo_alias, _owner, _name, tag_entries in batch:
            if repo_alias in errored_repos:
                continue
            repo_data = data.get(repo_alias)
            if not isinstance(repo_data, dict):
                continue
            for t_idx, tag_str, orig_urls, paths in tag_entries:
                t_field = 't%d' % t_idx
                if (repo_alias, t_field) in errored_fields:
                    continue
                oid = _extract_graphql_commit_oid(repo_data.get(t_field))
                if not oid:
                    continue
                for orig_url in orig_urls:
                    batch_tags[(orig_url, tag_str)] = oid
                for f_idx, norm_path in enumerate(paths):
                    f_field = 'f%d_%d' % (t_idx, f_idx)
                    if (repo_alias, f_field) in errored_fields or f_field not in repo_data:
                        continue
                    obj = repo_data[f_field]
                    if obj is None:
                        for orig_url in orig_urls:
                            batch_files[(orig_url, tag_str, norm_path)] = None
                    elif isinstance(obj, dict):
                        if obj.get('isBinary') is True:
                            continue
                        if isinstance(obj.get('text'), str):
                            for orig_url in orig_urls:
                                batch_files[(orig_url, tag_str, norm_path)] = obj['text']
        return batch_tags, batch_files

    effective_workers = min(max(1, int(max_workers or 1)), 4)
    verified_tags = {}
    prefetched_files = {}
    for batch_tags, batch_files in _run_parallel(
        indexed_batches, _run_batch, effective_workers, 'rosdistro-gql-rel'
    ):
        if batch_tags:
            verified_tags.update(batch_tags)
        if batch_files:
            prefetched_files.update(batch_files)
    return verified_tags, prefetched_files
