import http.client
import urllib.parse
import urllib.request

import pytest

from rosdistro.manifest_provider import github as github_mp

_ALLOWED_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


def _check_host(host, target):
    if (host or '').strip('[]').lower() not in _ALLOWED_HOSTS:
        pytest.fail(f'Unexpected outbound network call in offline test: {target}')


def _check_url(url):
    raw = getattr(url, 'full_url', url)
    if isinstance(raw, str):
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme.lower() not in ('', 'file'):
            _check_host(parsed.hostname, raw)


@pytest.fixture(autouse=True)
def _isolate_offline_tests(request, monkeypatch):
    """Clear ambient GITHUB_TOKEN and block non-localhost HTTP in offline tests."""
    if request.node.get_closest_marker('network') is not None:
        return
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    monkeypatch.setattr(github_mp, 'GITHUB_TOKEN', None)

    orig_urlopen = urllib.request.urlopen
    orig_open = urllib.request.OpenerDirector.open
    orig_http_connect = http.client.HTTPConnection.connect
    orig_https_connect = http.client.HTTPSConnection.connect

    def _guarded_urlopen(url, *args, **kwargs):
        _check_url(url)
        return orig_urlopen(url, *args, **kwargs)

    def _guarded_open(self, fullurl, *args, **kwargs):
        _check_url(fullurl)
        return orig_open(self, fullurl, *args, **kwargs)

    def _guarded_connect(orig):
        def _connect(self):
            _check_host(self.host, f'{self.host}:{self.port}')
            tunnel = getattr(self, '_tunnel_host', None)
            if tunnel:
                _check_host(tunnel, tunnel)
            return orig(self)
        return _connect

    monkeypatch.setattr(urllib.request, 'urlopen', _guarded_urlopen)
    monkeypatch.setattr(urllib.request.OpenerDirector, 'open', _guarded_open)
    monkeypatch.setattr(http.client.HTTPConnection, 'connect', _guarded_connect(orig_http_connect))
    monkeypatch.setattr(http.client.HTTPSConnection, 'connect', _guarded_connect(orig_https_connect))
