# Software License Agreement (BSD License)
#
# Copyright (c) 2020, Canonical Ltd.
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
#  * Neither the name of Canonical Ltd. nor the names of its contributors
#    may be used to endorse or promote products derived from this software
#    without specific prior written permission.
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
import io
import os
import socket
import ssl
import tarfile
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import (
    HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPHandler,
    HTTPRedirectHandler, HTTPSHandler, OpenerDirector, ProxyHandler, Request, UnknownHandler,
)

from rosdistro.cache_profiler import sanitize_url_for_trace, trace_operation
from rosdistro.manifest_provider import (
    PermanentManifestError,
    SkipManifestProvider,
    get_http_timeout,
    is_permanent_network_error,
    is_unauthenticated_http_url,
)
from rosdistro.manifest_provider.engine import (
    ManifestProvider,
    ManifestSession,
    fetch_release_file,
    fetch_source_cache,
)

_TAR_USER = os.getenv('TAR_USER', None)
_TAR_PASSWORD = os.getenv('TAR_PASSWORD', None)
_ALLOWED_SCHEMES = frozenset(('http', 'https'))
_AUTH_HEADERS = frozenset(('authorization', 'private-token'))


def _validate_tar_url(url):
    err_msg = 'Unsupported tar URL: %s' % sanitize_url_for_trace(url)
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as e:
        raise URLError(err_msg) from e
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES or not parsed.hostname:
        raise URLError(err_msg)
    return scheme, parsed.hostname.lower(), port if port is not None else (443 if scheme == 'https' else 80)


class _TarRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        new_origin = _validate_tar_url(resolved)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None and _validate_tar_url(req.full_url) != new_origin:
            for hdrs in (new_req.headers, new_req.unredirected_hdrs):
                for key in [k for k in hdrs if k.lower() in _AUTH_HEADERS]:
                    del hdrs[key]
        return new_req


_TAR_OPENER = None


def urlopen(*args, **kwargs):
    global _TAR_OPENER
    if _TAR_OPENER is None:
        opener = OpenerDirector()
        for cls in (ProxyHandler, UnknownHandler, HTTPHandler, HTTPDefaultErrorHandler, _TarRedirectHandler, HTTPErrorProcessor, HTTPSHandler):
            opener.add_handler(cls())
        _TAR_OPENER = opener
    return _TAR_OPENER.open(*args, **kwargs)


def _normalize_tar_path(name):
    path = name.replace('\\', '/')
    while path.startswith('./'):
        path = path[2:]
    return path.lstrip('/')


def _build_tar_request(url):
    scheme, host, _ = _validate_tar_url(url)
    request = Request(url)
    allowed = {h.strip().lower() for h in os.getenv('ROSDISTRO_TAR_AUTH_HOSTS', '').split(',') if h.strip()}
    if scheme == 'https' and host in allowed:
        user = _TAR_USER if os.getenv('TAR_USER') is None else os.getenv('TAR_USER')
        password = _TAR_PASSWORD if os.getenv('TAR_PASSWORD') is None else os.getenv('TAR_PASSWORD')
        if user and password:
            authheader = 'Basic %s' % base64.b64encode(('%s:%s' % (user, password)).encode()).decode()
            request.add_header('Authorization', authheader)
        elif password:
            request.add_header('Private-Token', password)
    return request


class _TarSession(ManifestSession):

    def __init__(self, query):
        self._query = query
        self._tar = None
        self._members = None
        self.ref = None

    def _ensure_open(self):
        if self._tar is not None:
            return
        repo = self._query.repo
        request = _build_tar_request(repo.url)
        with trace_operation('http:get', fetch_type='tar', target=sanitize_url_for_trace(repo.url)):
            try:
                with urlopen(request, timeout=get_http_timeout()) as response:
                    tar_bytes = response.read()
            except HTTPError as e:
                if e.code in (404, 410, 451) and is_unauthenticated_http_url(repo.url):
                    raise PermanentManifestError(
                        'Failed to fetch "%s": %s' % (repo.url, e),
                        repo_level=True,
                    ) from e
                raise
            except (URLError, ssl.SSLError, socket.gaierror) as e:
                if is_permanent_network_error(e):
                    raise PermanentManifestError(
                        'Failed to fetch "%s": %s' % (repo.url, e),
                        repo_level=True,
                    ) from e
                raise
        self._tar = tarfile.open(fileobj=io.BytesIO(tar_bytes))
        members = {}
        for member in self._tar.getmembers():
            if not member.isfile():
                continue
            norm = _normalize_tar_path(member.name)
            if norm:
                members[norm] = member
        self._members = members

    def list_files(self):
        self._ensure_open()
        return list(self._members.keys())

    def read_file(self, path):
        self._ensure_open()
        norm = _normalize_tar_path(path)
        member = self._members.get(norm)
        if member is None:
            return None
        with trace_operation('tar:extract', fetch_type='tar', target=norm):
            extracted = self._tar.extractfile(member)
            if extracted is None:
                return None
            return extracted.read().decode('utf-8', errors='replace')

    def close(self):
        if self._tar is not None:
            self._tar.close()
            self._tar = None
            self._members = None


class TarProvider(ManifestProvider):

    name = 'tar'

    def accepts(self, repo):
        if getattr(repo, 'type', 'git') != 'tar':
            raise SkipManifestProvider('Cannot handle non-tar repository.')
        try:
            _validate_tar_url(repo.url)
        except URLError as e:
            raise SkipManifestProvider(str(e)) from e

    def open(self, query):
        return _TarSession(query)

    def is_permanent_error(self, err, repo):
        return (
            (getattr(err, 'code', None) in (404, 410, 451) and is_unauthenticated_http_url(repo.url))
            or is_permanent_network_error(err)
        )


TAR = TarProvider()


def tar_manifest_provider(_dist_name, repo, pkg_name, filepath='package.xml'):
    return fetch_release_file(TAR, repo, pkg_name, filepath)


tar_manifest_provider._unified_provider = TAR


def tar_source_manifest_provider(repo, filepaths=None, metadata=None):
    TAR.accepts(repo)
    try:
        return fetch_source_cache(TAR, repo, filepaths=filepaths, metadata=metadata)
    except (SkipManifestProvider, PermanentManifestError):
        raise
    except Exception as e:
        raise RuntimeError('Unable to fetch source package.xml files: %s' % e) from e


tar_source_manifest_provider._unified_provider = TAR
