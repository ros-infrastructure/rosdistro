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


import os
import socket
import ssl
from urllib.parse import urlparse


DEFAULT_HTTP_TIMEOUT = 30.0

_PERMANENT_NETWORK_ERROR_STRINGS = (
    'name or service not known',
    'nodename nor servname',
    'no address associated with hostname',
    'getaddrinfo failed',
    'certificate_verify_failed',
    'certificate verify failed',
    'hostname mismatch',
    'does not match target hostname',
    'self signed certificate',
    'self-signed certificate',
    'certificate has expired',
    'wrong_version_number',
    'wrong version number',
    'unsupported_protocol',
    'unsupported protocol',
    'tlsv1_alert',
    'tlsv1 alert',
    'sslv3_alert',
    'sslv3 alert',
)


def is_permanent_network_error(err):
    """Return True if *err* represents a permanent DNS or TLS/SSL error."""
    if err is None:
        return False
    visited = set()
    queue = [err]
    eai_again = getattr(socket, 'EAI_AGAIN', None)
    transient_ssl_types = tuple(
        t for t in (
            getattr(ssl, 'SSLWantReadError', None),
            getattr(ssl, 'SSLWantWriteError', None),
            getattr(ssl, 'SSLEOFError', None),
        )
        if t is not None
    )
    while queue:
        cur = queue.pop(0)
        if cur is None or id(cur) in visited:
            continue
        visited.add(id(cur))
        if isinstance(cur, (TimeoutError, socket.timeout)):
            continue
        if isinstance(cur, socket.gaierror):
            if eai_again is not None and getattr(cur, 'errno', None) == eai_again:
                continue
            return True
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if isinstance(cur, ssl.SSLError):
            if transient_ssl_types and isinstance(cur, transient_ssl_types):
                continue
            if 'timed out' in str(cur).lower():
                continue
            return True
        if isinstance(cur, str):
            lower = cur.lower()
            if any(pat in lower for pat in _PERMANENT_NETWORK_ERROR_STRINGS):
                return True
            continue
        reason = getattr(cur, 'reason', None)
        if reason is not None:
            queue.append(reason)
        cause = getattr(cur, '__cause__', None)
        if cause is not None:
            queue.append(cause)
        context = getattr(cur, '__context__', None)
        if context is not None:
            queue.append(context)
    return False


def get_http_timeout():
    """Return the configured HTTP socket timeout in seconds, or None if disabled."""
    raw = os.getenv('ROSDISTRO_HTTP_TIMEOUT')
    if raw is None or raw == '':
        return DEFAULT_HTTP_TIMEOUT
    timeout = float(raw)
    return timeout if timeout > 0 else None


def is_unauthenticated_http_url(url):
    """Return True if *url* is an http(s) URL without embedded credentials."""
    parsed = urlparse(url)
    return parsed.scheme in ('http', 'https') and not parsed.username and not parsed.password


def get_http_header(headers, name):
    """Case-insensitive lookup of *name* in an HTTP headers mapping."""
    if not headers:
        return None
    val = headers.get(name)
    if val is not None:
        return val
    lower_name = name.lower()
    for k, v in headers.items():
        if k.lower() == lower_name:
            return v
    return None


def read_http_error_body(err):
    """Read and cache the decoded body of an ``HTTPError`` without losing it on re-reads."""
    cached = getattr(err, '_rosdistro_body', None)
    if cached is not None:
        return cached
    body = ''
    try:
        if getattr(err, 'fp', None) is not None:
            raw_body = err.read()
            if isinstance(raw_body, bytes):
                body = raw_body.decode('utf-8', errors='replace')
            elif isinstance(raw_body, str):
                body = raw_body
    except Exception:
        body = ''
    try:
        err._rosdistro_body = body
    except Exception:
        pass
    return body


def resolve_env_bool(env_var, default=True):
    """Return False if *env_var* is set to a falsy token, True if truthy, else *default*."""
    raw = os.getenv(env_var, '').strip().lower()
    if not raw:
        return default
    return raw not in ('0', 'false', 'no', 'off')


def resolve_env_int(env_var, default, minimum=1):
    """Return an integer environment variable clamped to >= *minimum*, or *default*."""
    raw = os.getenv(env_var)
    if raw is not None and raw.strip() != '':
        try:
            return max(minimum, int(raw))
        except ValueError:
            pass
    return default


def normalize_tar_path(name):
    """Normalize a tar member name to a relative POSIX path without mangling leading dots."""
    path = name.replace('\\', '/')
    while path.startswith('./'):
        path = path[2:]
    return path.lstrip('/')


def normalize_prefetch_paths(paths, already_prefetched, reject_control_chars=False):
    """Normalize and deduplicate relative blob paths eligible for GraphQL prefetch."""
    eligible = []
    seen = set()
    for raw_path in paths:
        if not isinstance(raw_path, str):
            continue
        norm = raw_path.replace('\\', '/').strip('/')
        if not norm or norm in seen or norm in already_prefetched:
            continue
        if reject_control_chars and any(ord(ch) < 32 or ord(ch) == 127 for ch in norm):
            continue
        seen.add(norm)
        eligible.append(norm)
    return eligible


class SkipManifestProvider(RuntimeError):
    """Raised when a manifest provider cannot handle a given repository."""


class PermanentManifestError(RuntimeError):
    """Raised when an authoritative provider confirms the target repo/ref is
    permanently unavailable (e.g. HTTP 404, non-rate-limit 403, git auth denial,
    DNS/TLS error), so falling back to slower providers such as ``git clone``
    should be skipped."""

    def __init__(self, *args, repo_level=False):
        super(PermanentManifestError, self).__init__(*args)
        self.repo_level = bool(repo_level)


# This function remains here as a compatibility shim because there is code
# in older rosinstall_generator versions which uses it in this location.
def get_release_tag(repo, pkg_name):
    return repo.get_release_tag(pkg_name)
