import datetime
from errno import EACCES, EPERM
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from urllib.parse import unquote_plus, urlparse, urlsplit, urlunsplit
from urllib.request import url2pathname

_quiet = False


def quiet(state=True):
    global _quiet
    _quiet = state


def _print_func(msg, end, file):
    global _quiet
    if not _quiet:
        print(msg, end=end, file=file)


def override_print(print_func=_print_func):
    global _print
    _print = print_func


_print = _print_func


def info(msg, end=None, file=None):
    global _print
    _print(msg, end=end, file=file)


def warning(msg, end=None, file=None):
    global _print
    _print(msg, end=end, file=file)


def error(msg, end=None, file=None):
    global _print
    file = sys.stderr if file is None else file
    _print(msg, end=end, file=file)


def rmtree(path):
    kwargs = {}
    if sys.platform == 'win32':
        kwargs['onerror'] = _onerror_windows
    return shutil.rmtree(path, **kwargs)


def _onerror_windows(function, path, excinfo):
    if isinstance(excinfo[1], OSError) and excinfo[1].errno in (EACCES, EPERM):
        os.chmod(path, stat.S_IWRITE)
        function(path)


def path_to_url(path):
    return Path(os.path.abspath(path)).as_uri()


def url_to_path(url):
    parsed = urlparse(url)
    if parsed.scheme.lower() != 'file':
        raise ValueError('Not a file:// URL: %s' % url)
    if parsed.netloc and parsed.netloc.lower() != 'localhost':
        raw_path = '//' + parsed.netloc + parsed.path
    else:
        raw_path = parsed.path
    return url2pathname(raw_path)


_ISO_TS_NORM_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2})?)(?:\.(\d+))?(?:([Zz])|([+-]\d{2})(?::?(\d{2})(?::?(\d{2}))?)?)?$'
)
_SENSITIVE_QUERY_PARAMS = frozenset((
    'token', 'private_token', 'access_token', 'auth', 'auth_token', 'key', 'api_key', 'apikey',
    'secret', 'password', 'passwd', 'pwd', 'sig', 'signature', 'credential',
    'x-amz-signature', 'x-amz-security-token', 'x-amz-credential', 'x-goog-signature',
))
_SENSITIVE_PARAM_SUFFIXES = ('_token', '_secret', '_key', '_password', '_signature', '-signature', '-token')
_URL_USERINFO_RE = re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/?#\'"<>]+@')
_SCP_CRED_RE = re.compile(
    r'(^|[\s\'"(=<])(?:[^\s:@/\'"<>]+:[^\s/\'"<>]+|[0-9a-fA-F]{40})@(?=(?:\[[0-9a-fA-F:]+\]|[\w.-]+):[^\s\'"<>]*)'
)
_QUERY_PARAM_RE = re.compile(r'([?&])([^=&#\s\'"<>]+)=([^&#\s\'"<>]*)')


def _is_sensitive_param(key):
    norm = unquote_plus(key).lower()
    return norm in _SENSITIVE_QUERY_PARAMS or norm.endswith(_SENSITIVE_PARAM_SUFFIXES)


def _redact_query_match(match):
    return '%s%s=REDACTED' % (match.group(1), match.group(2)) if _is_sensitive_param(match.group(2)) else match.group(0)


def redact_credentials_in_text(text):
    """Strip embedded URL/SCP credentials and sensitive query parameters from *text*."""
    if text is None:
        return ''
    text = str(text)
    if '@' not in text and '?' not in text and '&' not in text:
        return text
    return _QUERY_PARAM_RE.sub(_redact_query_match, _SCP_CRED_RE.sub(r'\1', _URL_USERINFO_RE.sub(r'\1', text)))


def sanitize_url_for_trace(url):
    """Strip embedded credentials and sensitive query parameters from *url*."""
    if not isinstance(url, str):
        return '' if url is None else str(url)
    if '://' not in url:
        return redact_credentials_in_text(url)
    try:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return redact_credentials_in_text(url)
        netloc = parts.netloc.rsplit('@', 1)[-1]
        query = '&'.join(
            ('%s=REDACTED' % p.split('=', 1)[0]) if ('=' in p and _is_sensitive_param(p.split('=', 1)[0])) else p
            for p in parts.query.split('&')
        ) if parts.query else ''
        return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    except Exception:
        redacted = _QUERY_PARAM_RE.sub(
            _redact_query_match, re.sub(r'^([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/?#]+@', r'\1', url),
        )
        rest = redacted.split('://', 1)[1] if '://' in redacted else ''
        return '<redacted-url>' if '@' in re.split(r'[/?#]', rest, maxsplit=1)[0] else redacted


def parse_iso_timestamp(value):
    """Parse an ISO-8601 / RFC-3339 timestamp string (including ``Z``) into a ``datetime``."""
    if value is None or isinstance(value, datetime.datetime):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    m = _ISO_TS_NORM_RE.match(text)
    if m:
        base, frac, z, tz_h, tz_m, tz_s = m.groups()
        text = base[:10] + 'T' + base[11:] + (('.' + (frac + '000000')[:6]) if frac is not None else '')
        if z:
            text += '+00:00'
        elif tz_h:
            text += '%s:%s%s' % (tz_h, tz_m or '00', (':' + tz_s) if tz_s else '')
    elif text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def format_utc_timestamp(value=None, strip_microseconds=False):
    """Format *value* (default: current UTC time) as RFC-3339 UTC with ``Z`` suffix.

    Naive datetimes/strings are interpreted as local time (falling back to UTC on error).
    """
    if value is None:
        dt = datetime.datetime.now(datetime.timezone.utc)
    elif isinstance(value, datetime.datetime):
        dt = value
    elif isinstance(value, str):
        dt = parse_iso_timestamp(value)
        if dt is None:
            raise ValueError('Invalid ISO-8601 timestamp: %r' % (value,))
    else:
        raise TypeError('Expected datetime, ISO-8601 str, or None, got %s' % type(value).__name__)
    try:
        dt = dt.astimezone(datetime.timezone.utc)
    except (OSError, OverflowError, ValueError):
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    if strip_microseconds:
        dt = dt.replace(microsecond=0)
    return dt.isoformat().replace('+00:00', 'Z')
