import copy
import datetime
import gzip
import http.client
import io
import json
import logging
import socket
import time
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen as real_urlopen

import pytest
import yaml

from rosdistro import (
    CacheConfig,
    CacheProfiler,
    DistributionCache,
    FetchReporter,
    Index,
    ResourceNotCrawledError,
    get_cached_distribution,
    load_cache_data,
    use_profiler,
    use_reporter,
)
import rosdistro.cache_profiler as cache_profiler_mod
from rosdistro.distribution_cache_generator import generate_distribution_caches, write_distribution_cache
from rosdistro.distribution_file import DistributionFile
from rosdistro.rate_limiter import RateLimiter, use_rate_limiter
import rosdistro.rosdep_cache as rosdep_cache_mod
from rosdistro.rosdep_cache import (
    _stringify_dict_keys,
    build_rosdep_cache,
    deep_merge_rosdep,
    merge_rosdep_caches_offline,
    parse_apt_allpackages,
    parse_pypi_metadata,
    resolve_rosdep_rule,
    resolve_source_url,
)

from .helpers import assert_all_dict_keys_str, validate_cache_data

_NOW = datetime.datetime(2026, 11, 24, 12, 0, tzinfo=datetime.timezone.utc)


def _resp(d):
    return io.BytesIO(d if isinstance(d, bytes) else d.encode('utf-8'))


def _err(u, c):
    return HTTPError(u, c, 'err', {}, io.BytesIO(b''))


def _idx(base='https://example.org/rosdistro', q=''):
    return Index({'type': 'index', 'version': 4, 'distributions': {}}, base, url_query=q)


def _dist(p=None):
    return {
        'type': 'distribution', 'version': 2, 'repositories': {},
        'release_platforms': {'debian': ['bookworm'], 'ubuntu': ['noble']} if p is None else p,
    }


def test_source_url_and_deep_merge_precedence():
    i = _idx('https://example.org/fork', 'raw&at=master')
    assert (i.base_url, i.url_query) == ('https://example.org/fork', 'raw&at=master')
    assert resolve_source_url('rosdep/base.yaml', i.base_url, i.url_query) == 'https://example.org/fork/rosdep/base.yaml?raw&at=master'
    assert resolve_source_url('https://other.org/r.yaml', i.base_url, i.url_query) == 'https://other.org/r.yaml'
    osx_hb = {'libdc1394-dev': {'osx': {'homebrew': {'packages': ['libdc1394']}}}, 'mercurial': {'ubuntu': ['hg-override'], 'debian': None}}
    base = {'libdc1394-dev': {'debian': ['libdc1394-dev'], 'osx': {'homebrew': {'packages': ['old']}, 'macports': {'packages': ['libdc1394']}}}, 'mercurial': {'debian': ['mercurial'], 'ubuntu': ['mercurial']}}
    merged = deep_merge_rosdep(deep_merge_rosdep(osx_hb, base), {'mercurial': {'ubuntu': ['py']}, 'numpy': {'*': {'pip': ['numpy']}}})
    assert merged['libdc1394-dev']['osx'] == {'homebrew': {'packages': ['libdc1394']}}
    assert 'macports' not in merged['libdc1394-dev']['osx']
    assert merged['libdc1394-dev']['debian'] == ['libdc1394-dev']
    assert merged['mercurial'] == {'ubuntu': ['hg-override'], 'debian': None}
    assert merged['numpy'] == {'*': {'pip': ['numpy']}}


def test_resolve_rosdep_rule_rep111():
    assert resolve_rosdep_rule({'debian': ['a'], 'fedora': ['b'], 'arch': ['c'], 'gentoo': ['d'], 'osx': ['e'], 'alpine': ['f']}) == {
        'debian': {'*': {'apt': {'packages': {'a': {}}}}}, 'fedora': {'*': {'dnf': {'packages': {'b': {}}}}},
        'arch': {'*': {'pacman': {'packages': {'c': {}}}}}, 'gentoo': {'*': {'portage': {'packages': {'d': {}}}}},
        'osx': {'*': {'homebrew': {'packages': {'e': {}}}}}, 'alpine': {'*': {'apk': {'packages': {'f': {}}}}},
    }
    rule = {'*': {'pip': {'packages': ['a', 'b'], 'depends': ['python3-pip']}}, 'ubuntu': {'*': ['foo'], 'jammy': ['bar'], 'focal': None, 'ok': []}}
    res = resolve_rosdep_rule(rule, platforms={'ubuntu': ['focal', 'jammy', 'noble', 'ok'], 'debian': []})
    assert res['ubuntu']['focal'] is None
    assert res['ubuntu']['jammy'] == {'apt': {'packages': {'bar': {}}}}
    assert res['ubuntu']['noble'] == {'apt': {'packages': {'foo': {}}}}
    assert res['ubuntu']['ok'] == {'apt': {'packages': {}}}
    assert res['debian']['*'] == {'pip': {'packages': {'a': {}, 'b': {}}, 'depends': ['python3-pip']}}
    ruby = {'osx': {'homebrew': {'packages': ['x']}, 'macports': ['y']}, 'ubuntu': {'gem': ['bundler'], 'noble': {'source': {'uri': 'https://example.org/p.tgz', 'md5sum': 'abc'}}}}
    rr = resolve_rosdep_rule(ruby)
    assert rr['osx']['*'] == {'homebrew': {'packages': {'x': {}}}, 'macports': {'packages': {'y': {}}}}
    assert rr['ubuntu']['*'] == {'gem': {'packages': {'bundler': {}}}}
    assert rr['ubuntu']['noble']['source'] == {'uri': 'https://example.org/p.tgz', 'md5sum': 'abc'}


def test_apt_and_pypi_parsers():
    raw = (
        'All Debian Packages\nlibace-dev (7.0.8-2) [universe] C++ network framework\n'
        'ignored-pkg (1.0-1) Skip me\nmulti (2.0-1 [amd64], 1.9-1 [arm64]) Desc \xff end\n'
    ).encode('latin-1')
    p_txt = parse_apt_allpackages(raw, 'https://packages.debian.org', 'bookworm', {'libace-dev', 'multi'})
    assert set(p_txt) == {'libace-dev', 'multi'}
    assert p_txt['libace-dev'] == {'description': 'C++ network framework', 'version': '7.0.8-2', 'url': 'https://packages.debian.org/bookworm/libace-dev'}
    assert p_txt['multi']['version'] == '2.0-1' and '\ufffd' in p_txt['multi']['description']
    assert parse_apt_allpackages(gzip.compress(raw), 'https://packages.debian.org', 'bookworm', {'libace-dev'}) == {'libace-dev': p_txt['libace-dev']}

    ok = json.dumps({'info': {'summary': 'DM env', 'version': '1.6', 'package_url': 'https://pypi.org/project/dm-env/', 'project_urls': {'Homepage': 'https://github.com/dm/env'}, 'license_expression': 'Apache-2.0', 'license': 'Full\nmultiline'}}).encode()
    assert parse_pypi_metadata(ok, 'dm-env') == {'description': 'DM env', 'version': '1.6', 'url': 'https://pypi.org/project/dm-env/', 'homepage': 'https://github.com/dm/env', 'license': 'Apache-2.0'}
    assert 'license' not in parse_pypi_metadata(json.dumps({'info': {'summary': 'S', 'version': '1', 'license': 'a\nb'}}).encode(), 'p')
    assert 'license' not in parse_pypi_metadata(json.dumps({'info': {'summary': 'S', 'version': '1', 'license': 'X' * 121}}).encode(), 'p')


def test_build_cache_fallback_ttl_and_transient_errors(caplog):
    base_yaml = 'ace:\n  debian:\n    bullseye: [libace-dev]\n    "*": [libace-dev]\n  ubuntu:\n    trusty: [libace-dev]\nbase-pip:\n  debian:\n    pip: [pkg-from-base, missing-py]\npython3-apt-only:\n  debian: [python3-apt-only]\n'
    deb_all = gzip.compress(b'libace-dev (7.0-1) ACE dev package description\npython3-apt-only (3.1-1) Apt python pkg\n')
    pypi_hit = json.dumps({'info': {'summary': 'Base pip tool', 'version': '2.0', 'home_page': 'https://example.org'}}).encode()
    calls, fail_mode = [], [None]

    def fake_open(url, timeout=30):
        calls.append(url)
        if url.endswith('osx-homebrew.yaml'):
            return _resp('')
        if url.endswith('base.yaml'):
            return _resp(base_yaml)
        if 'bullseye/allpackages' in url or 'trusty/allpackages' in url or url.endswith('/missing-py/json'):
            raise _err(url, 404)
        if fail_mode[0] == '503' and 'allpackages' in url:
            raise _err(url, 503)
        if fail_mode[0] == '503' and 'pypi.org' in url:
            raise URLError('timeout')
        if 'bookworm/allpackages' in url or 'stable/allpackages' in url:
            return _resp(deb_all)
        if url.endswith('/pkg-from-base/json'):
            return _resp(pypi_hit)
        raise AssertionError('unexpected URL: %s' % url)

    cfg = {'sources': ['rosdep/osx-homebrew.yaml', 'rosdep/base.yaml'], 'min_update_delta': 86400}
    df = DistributionFile('rolling', _dist({'debian': ['bookworm']}))
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open), patch('rosdistro.rosdep_cache.time.sleep'):
        r1 = build_rosdep_cache(_idx(), cfg, distribution_file=df, now=_NOW)
        assert not any('apt-only' in u for u in calls)
        ace_deb = r1['keys']['ace']['resolved']['debian']
        assert ace_deb['bullseye']['apt']['packages']['libace-dev']['url'].endswith('/stable/libace-dev')
        assert 'last_update_time' not in ace_deb['*']['apt']['packages']['libace-dev']
        assert r1['provider_state']['apt:ubuntu:trusty']['status'] == 'not_found'
        assert r1['provider_state']['pip']['missing-py']['status'] == 'not_found'

        r_nofb = build_rosdep_cache(_idx(), dict(cfg, debian_fallback_release=None), distribution_file=df, now=_NOW)
        assert r_nofb['provider_state']['apt:debian:bullseye']['status'] == 'not_found'

        calls.clear()
        r2 = build_rosdep_cache(_idx(), cfg, distribution_file=df, previous_cache=r1, now=_NOW + datetime.timedelta(hours=1))
        assert all(u.endswith('.yaml') for u in calls)
        assert r2['keys']['ace']['resolved']['debian']['*']['apt']['packages']['libace-dev']['description'] == 'ACE dev package description'

        fail_mode[0], calls[:] = '503', []
        with caplog.at_level(logging.WARNING, logger='rosdistro'):
            r3 = build_rosdep_cache(_idx(), cfg, distribution_file=df, previous_cache=r1, now=_NOW + datetime.timedelta(days=2))
        assert r3['keys']['ace']['resolved']['debian']['*']['apt']['packages']['libace-dev']['description'] == 'ACE dev package description'
        assert r3['keys']['base-pip']['resolved']['debian']['*']['pip']['packages']['pkg-from-base']['description'] == 'Base pip tool'
        assert any('HTTP 503' in rec.message for rec in caplog.records)


def test_session_cache_deduplicates_across_distros(tmp_path):
    (tmp_path / 'rosdep').mkdir()
    (tmp_path / 'rosdep' / 'base.yaml').write_text('ace:\n  debian: [libace-dev]\n  ubuntu: [libace-dev]\nmytool:\n  "*":\n    pip: [dm-env]\n')
    for d in ('a', 'b'):
        (tmp_path / d).mkdir()
        (tmp_path / d / 'distribution.yaml').write_text(yaml.safe_dump(_dist()))
    idx_path = tmp_path / 'index.yaml'
    idx_path.write_text(yaml.safe_dump({'type': 'index', 'version': 4, 'distributions': {d: {'distribution': ['%s/distribution.yaml' % d]} for d in ('a', 'b')}}))
    seen = []

    def mock_open(url, timeout=30):
        seen.append(url)
        if url.startswith('file://'):
            return real_urlopen(url, timeout=timeout)
        if 'allpackages' in url:
            return _resp(gzip.compress(b'libace-dev (7.0-1) Shared apt description text\n'))
        if url.endswith('/dm-env/json'):
            return _resp(json.dumps({'info': {'summary': 'Shared pip description text', 'version': '1.6'}}))
        raise _err(url, 404)

    with patch('rosdistro.rosdep_cache.urlopen', side_effect=mock_open):
        caches = generate_distribution_caches(str(idx_path), ['a', 'b'], preclean=True, config={'rosdep': {'sources': ['rosdep/base.yaml'], 'platforms': 'release_platforms'}})
    for pat in ('base.yaml', 'packages.debian.org', 'packages.ubuntu.com', 'pypi.org'):
        assert len([u for u in seen if pat in u]) == 1
    assert 'ace' in caches['a'].rosdep_resources['keys'] and 'ace' in caches['b'].rosdep_resources['keys']


def test_aliases_schema_config_limit_and_distribution_helpers(tmp_path):
    meta = {'description': 'Shared description longer than twenty', 'version': '1.0-1', 'url': 'https://packages.debian.org/bookworm/libfoo-dev'}
    rosdep = {
        'last_update_time': '2026-11-24T12:00:00Z', 'sources': ['https://example.org/rosdep/base.yaml'],
        'provider_state': {'apt:debian:bookworm': {'last_update_time': '2026-11-24T12:00:00Z', 'status': 'ok'}, 'pip': {'dm-env': {'last_update_time': '2026-11-24T12:00:00Z', 'status': 'ok'}}},
        'keys': {
            'foo': {'raw': {'debian': ['libfoo-dev'], 'ubuntu': ['libfoo-dev']}, 'resolved': {
                'debian': {'*': {'apt': {'packages': {'libfoo-dev': copy.deepcopy(meta)}}}},
                'ubuntu': {'*': {'apt': {'packages': {'libfoo-dev': dict(meta, description='Ubuntu specific long description')}}}, 'focal': None},
            }},
            'bar': {'raw': {'debian': ['libfoo-dev']}, 'resolved': {'debian': {'*': {'apt': {'packages': {'libfoo-dev': copy.deepcopy(meta)}}}}}},
            'src': {'raw': {'ubuntu': {'source': {'uri': 'https://example.org/p.tgz', 'md5sum': 'abc'}}}, 'resolved': {'ubuntu': {'*': {'source': {'uri': 'https://example.org/p.tgz', 'md5sum': 'abc'}}}}},
            'py': {'raw': {'*': {'pip': ['dm-env']}}, 'resolved': {'*': {'*': {'pip': {'packages': {'dm-env': {'description': 'PyPI env pkg', 'version': '1.6', 'url': 'https://pypi.org/project/dm-env/'}}}}}}},
        },
    }
    snap = copy.deepcopy(rosdep)

    assert CacheConfig.minimal()['rosdep']['enabled'] is False and CacheConfig.extended()['rosdep']['enabled'] is True
    cfg = CacheConfig.from_input({'limit': 2, 'rosdep': {'limit': 1}})
    assert cfg.limit == 2 and cfg['rosdep']['limit'] == 1
    assert CacheConfig.from_input('extended', limit=3)['rosdep']['limit'] is None

    cache = DistributionCache('rolling', distribution_file_data=_dist(), config=CacheConfig.extended())
    cache.rosdep_resources = copy.deepcopy(rosdep)
    assert 'rosdep_resources' not in cache.get_legacy_data()
    validate_cache_data(cache.get_data(version=3))
    write_distribution_cache('rolling', cache, write_extended=True, output_dir=str(tmp_path))
    assert json.loads((tmp_path / 'rolling-extended-cache.json').read_text(encoding='utf-8'))['rosdep_resources'] == snap
    assert 'rosdep_resources' not in yaml.safe_load((tmp_path / 'rolling-cache.yaml').read_text(encoding='utf-8'))

    dist = get_cached_distribution(_idx(), 'rolling', cache=cache)
    assert dist.get_rosdep_raw('foo') == {'debian': ['libfoo-dev'], 'ubuntu': ['libfoo-dev']}
    assert dist.get_rosdep_resolved('foo', 'ubuntu', 'focal') is None
    assert 'libfoo-dev' in dist.get_rosdep_resolved('foo', 'ubuntu', 'noble')['apt']['packages']
    assert dist.get_rosdep_description('foo') == 'Shared description longer than twenty'
    assert dist.get_rosdep_description('foo', preferred_platforms=('ubuntu', 'debian')) == 'Ubuntu specific long description'
    assert dist.get_rosdep_description('py') == 'PyPI env pkg'

    cache.apply_config({'rosdep': False})
    assert cache.rosdep_resources == {}
    validate_cache_data(cache.get_data(version=3))
    for fn in (dist.get_rosdep_raw, dist.get_rosdep_resolved, dist.get_rosdep_description):
        with pytest.raises(ResourceNotCrawledError):
            fn('foo', require_crawled=True)
    cache.rosdep_resources = copy.deepcopy(rosdep)
    cache.apply_config({'rosdep': {'sources': ['other.yaml']}})
    assert cache.rosdep_resources == {}

    with patch('rosdistro.rosdep_cache.urlopen', return_value=_resp('b:\n  arch: [b]\na:\n  arch: [a]\nc:\n  arch: [c]\n')):
        assert list(build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml'], 'limit': 2})['keys']) == ['a', 'b']


def test_rosdep_numeric_bool_keys_and_overlay_collisions(tmp_path):
    assert _stringify_dict_keys({True: ['a'], False: ['b'], 'keep': [{15.5: 'v'}]}) == {'true': ['a'], 'false': ['b'], 'keep': [{'15.5': 'v'}]}
    assert _stringify_dict_keys({8: ['winner'], '8': ['loser']}) == {'8': ['winner']}
    assert _stringify_dict_keys({8: {'dnf': ['winner']}, '8': {'dnf': ['loser'], 'pip': ['extra']}}) == {'8': {'dnf': ['winner'], 'pip': ['extra']}}

    resolved_src = resolve_rosdep_rule({'ubuntu': {24.04: {'source': {'uri': 'https://example.org/p.tgz', 2: 'two', True: 'yes'}}}})
    assert_all_dict_keys_str(resolved_src)
    assert resolved_src['ubuntu']['24.04']['source'] == {'uri': 'https://example.org/p.tgz', '2': 'two', 'true': 'yes'}

    rosdep_yaml = 'my-dep:\n  rhel:\n    8: [pkg-a]\n    9: [pkg-b]\n  fedora:\n    40: [pkg-c]\n  opensuse:\n    15.5: [pkg-d]\n'
    with patch('rosdistro.rosdep_cache.urlopen', return_value=_resp(rosdep_yaml)):
        rosdep_res = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, now=_NOW)

    dep_entry = rosdep_res['keys']['my-dep']
    assert_all_dict_keys_str(dep_entry)
    assert dep_entry['raw'] == {'rhel': {'8': ['pkg-a'], '9': ['pkg-b']}, 'fedora': {'40': ['pkg-c']}, 'opensuse': {'15.5': ['pkg-d']}}
    assert dep_entry['resolved']['rhel']['8'] == {'dnf': {'packages': {'pkg-a': {}}}}
    assert dep_entry['resolved']['rhel']['9'] == {'dnf': {'packages': {'pkg-b': {}}}}
    assert dep_entry['resolved']['fedora']['40'] == {'dnf': {'packages': {'pkg-c': {}}}}
    assert dep_entry['resolved']['opensuse']['15.5'] == {'zypper': {'packages': {'pkg-d': {}}}}

    cache = DistributionCache(
        'rolling', distribution_file_data=_dist(), config=CacheConfig.extended(),
        distribution_type='ros2', distribution_status='rolling', python_version=3,
    )
    cache.rosdep_resources = rosdep_res
    write_distribution_cache('rolling', cache, write_extended=True, output_dir=str(tmp_path))
    disk_json = (tmp_path / 'rolling-extended-cache.json').read_text(encoding='utf-8')
    disk_gz = (tmp_path / 'rolling-extended-cache.json.gz').read_bytes()
    for quoted_key in ('"8":', '"9":', '"15.5":', '"40":'):
        assert quoted_key in disk_json
    for reloaded in (
        json.loads(json.dumps(cache.get_data(version=3), allow_nan=False)),
        load_cache_data(disk_json, filename='rolling-extended-cache.json'),
        load_cache_data(disk_gz, filename='rolling-extended-cache.json.gz'),
    ):
        assert_all_dict_keys_str(reloaded)
        validate_cache_data(reloaded)

    # Overlay numeric vs quoted key collision & legacy previous_cache normalization
    base = {'my-dep': {'rhel': {8: ['winner'], 9: {'dnf': ['winner-9']}}}}
    overlay = {'my-dep': {'rhel': {'8': ['loser'], '9': {'dnf': ['loser-9'], 'pip': ['extra-9']}}}}
    base_snap, overlay_snap = copy.deepcopy(base), copy.deepcopy(overlay)
    merged = deep_merge_rosdep(base, overlay)
    assert base == base_snap and overlay == overlay_snap
    assert_all_dict_keys_str(merged)
    assert merged == {'my-dep': {'rhel': {'8': ['winner'], '9': {'dnf': ['winner-9']}}}}

    def fake_overlay(url, timeout=30):
        if url.endswith('first.yaml'):
            return _resp('my-dep:\n  rhel:\n    8: [winner]\n')
        if url.endswith('second.yaml'):
            return _resp('my-dep:\n  rhel:\n    "8": [loser]\n')
        raise _err(url, 404)

    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_overlay):
        built = build_rosdep_cache(_idx(), {'sources': ['rosdep/first.yaml', 'rosdep/second.yaml']}, now=_NOW)
    assert_all_dict_keys_str(built)
    assert built['keys']['my-dep']['raw'] == {'rhel': {'8': ['winner']}}
    assert built['keys']['my-dep']['resolved']['rhel'] == {'8': {'dnf': {'packages': {'winner': {}}}}}

    legacy_prev = {
        'last_update_time': '2026-11-24T12:00:00Z', 'sources': ['https://example.org/rosdep/base.yaml'], 'provider_state': {},
        'keys': {'my-dep': {'raw': {'rhel': {8: ['pkg-a']}, 'opensuse': {15.5: ['pkg-d']}}, 'resolved': {'rhel': {8: {'dnf': {'packages': {'pkg-a': {}}}}}}}},
    }
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=URLError('offline')):
        fallback = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, previous_cache=legacy_prev, now=_NOW)
    assert_all_dict_keys_str(fallback)
    assert fallback['keys']['my-dep']['raw'] == {'rhel': {'8': ['pkg-a']}, 'opensuse': {'15.5': ['pkg-d']}}
    assert fallback['keys']['my-dep']['resolved'] == {'rhel': {'8': {'dnf': {'packages': {'pkg-a': {}}}}}}


def test_rosdep_progress_and_summary_reporting(monkeypatch, capsys):
    monkeypatch.setattr(rosdep_cache_mod.time, 'sleep', lambda _s: None)
    base_yaml = (
        'ace:\n  debian:\n    bullseye: [libace-dev]\n    "*": [libace-dev]\n'
        '  ubuntu:\n    trusty: [libace-dev]\npy-deps:\n  "*":\n    pip: [pkg-a, pkg-b, missing-py, bad-py]\n'
    )
    deb_all = gzip.compress(b'libace-dev (7.0-1) ACE dev package description\n')

    def fake_open(url, timeout=30):
        if url.endswith('base.yaml'):
            return _resp(base_yaml)
        if 'bullseye/allpackages' in url or 'trusty/allpackages' in url or url.endswith('/missing-py/json'):
            raise _err(url, 404)
        if url.endswith('/bad-py/json'):
            raise _err(url, 503)
        if 'bookworm/allpackages' in url or 'stable/allpackages' in url:
            return _resp(deb_all)
        if url.endswith('/pkg-a/json') or url.endswith('/pkg-b/json'):
            return _resp(json.dumps({'info': {'summary': 'A pip tool', 'version': '1.0'}}))
        raise AssertionError('unexpected URL: %s' % url)

    cfg = {'sources': ['rosdep/base.yaml'], 'min_update_delta': 86400}
    df = DistributionFile('rolling', _dist({'debian': ['bookworm']}))

    # 1. Standalone stays quiet
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        build_rosdep_cache(_idx(), cfg, distribution_file=df, now=_NOW)
    assert capsys.readouterr().out == ''

    # 2. Cold run with reporter
    monkeypatch.setattr(rosdep_cache_mod, 'DEFAULT_PIP_PROGRESS_STEP', 2)
    with use_reporter(FetchReporter(debug=False)), patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        r1 = build_rosdep_cache(_idx(), cfg, distribution_file=df, now=_NOW, dist_name='rolling')
    cold_out = capsys.readouterr().out
    for expected in (
        '- fetch rosdep resources (1 source, platforms=all)',
        '[rolling] [rosdep:source] rosdep/base.yaml via=http (ok,', 'keys=2)',
        '- rosdep resolved 2 keys (3 apt suites: 3 to fetch, 0 cached; 4 pip packages: 4 to fetch, 0 cached)',
        '[rolling] [rosdep:apt] debian:bookworm via=apt (ok,', 'packages=1/1)',
        '[rolling] [rosdep:apt] debian:bullseye via=apt (ok,', 'packages=1/1, fallback=stable)',
        '[rolling] [rosdep:apt] ubuntu:trusty via=apt (not_found,',
        '- fetch rosdep PyPI metadata (4 packages)',
        '[rolling] [rosdep:pip] 2/4 (', 'remaining)',
        '[rolling] [rosdep:pip] 4/4 (ok=2, not_found=1, failed=1,',
        '- rosdep fetch summary [rolling]: 8 item(s) in ', 'pypi=4', 'apt=3', 'http=1',
    ):
        assert expected in cold_out
    assert '[rosdep:pip] pkg-a via=pypi' not in cold_out

    # 3. Warm rebuild within TTL (non-debug vs debug)
    with use_reporter(FetchReporter(debug=False)), patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        build_rosdep_cache(_idx(), cfg, distribution_file=df, previous_cache=r1, now=_NOW + datetime.timedelta(hours=1), dist_name='rolling')
    warm_out = capsys.readouterr().out
    assert '- rosdep resolved 2 keys (3 apt suites: 0 to fetch, 3 cached; 4 pip packages: 1 to fetch, 3 cached)' in warm_out
    assert '[rosdep:apt]' not in warm_out and '- fetch rosdep PyPI metadata (1 of 4 packages to fetch)' in warm_out
    assert '[rolling] [rosdep:pip] 1/1 (ok=0, not_found=0, failed=1,' in warm_out and 'cache=6' in warm_out

    with use_reporter(FetchReporter(debug=True)), patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        build_rosdep_cache(_idx(), cfg, distribution_file=df, previous_cache=r1, now=_NOW + datetime.timedelta(hours=1), dist_name='rolling')
    debug_out = capsys.readouterr().out
    for expected in ('[rolling] [rosdep:apt] debian:bookworm via=cache (ok,', '[rolling] [rosdep:pip] pkg-a via=cache (ok,', '[rolling] [rosdep:pip] bad-py via=pypi (failed,'):
        assert expected in debug_out

    # 4. Session cache reuse across distros
    session = {}
    with use_reporter(FetchReporter(debug=False)), patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        build_rosdep_cache(_idx(), cfg, distribution_file=df, session_cache=session, now=_NOW, dist_name='distro_a')
        capsys.readouterr()
        build_rosdep_cache(_idx(), cfg, distribution_file=df, session_cache=session, now=_NOW, dist_name='distro_b')
    sess_out = capsys.readouterr().out
    assert '- rosdep resolved 2 keys (3 apt suites: 0 to fetch, 3 cached; 4 pip packages: 1 to fetch, 3 cached)' in sess_out
    assert '[rosdep:source]' not in sess_out and '[rosdep:apt]' not in sess_out and '- fetch rosdep PyPI metadata (1 of 4 packages to fetch)' in sess_out
    assert '- rosdep fetch summary [distro_b]: 8 item(s) in ' in sess_out and 'session_cache=7' in sess_out and 'pypi=1' in sess_out

    # 5. Profiler spans when OpenTelemetry is installed
    if cache_profiler_mod.HAS_OTEL_API and cache_profiler_mod.HAS_OTEL_SDK:
        profiler = CacheProfiler(enabled=True, record_spans=True, debug=False)
        with use_profiler(profiler), patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
            with profiler.span('phase:rosdep_fetch', kind='phase', dist_name='rolling'):
                build_rosdep_cache(_idx(), cfg, distribution_file=df, now=_NOW, dist_name='rolling')
        capsys.readouterr()
        prof = profiler.to_dict(include_trace_events=False)['rosdistroProfile']
        profiler.shutdown()
        assert {'rosdep:source', 'rosdep:apt', 'rosdep:pip'} <= set(prof['by_resource_type'])
        assert {'pypi', 'apt', 'http'} <= set(prof['by_fetch_type'])


def test_naive_and_datetime_timestamps_utc(monkeypatch):
    # C004: naive ISO strings and YAML-parsed datetimes normalize as UTC without local-TZ drift
    monkeypatch.setenv('TZ', 'America/Los_Angeles')
    if hasattr(time, 'tzset'):
        time.tzset()
    try:
        naive_dt = datetime.datetime(2026, 11, 24, 11, 30, 0)
        aware_dt = datetime.datetime(2026, 11, 24, 13, 45, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
        prev = {
            'last_update_time': naive_dt, 'sources': ['https://example.org/rosdistro/rosdep/base.yaml'],
            'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': '2026-11-24T11:30:00'}, 'pip': {'np': {'status': 'ok', 'last_update_time': naive_dt}}},
            'keys': {'k': {'raw': {'ubuntu': ['libk']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libk': {'version': '1', 'url': 'https://packages.ubuntu.com/noble/libk'}}}}}, '*': {'*': {'pip': {'packages': {'np': {'version': '1.0', 'url': 'https://pypi.org/project/np/'}}}}}}}},
        }
        other = copy.deepcopy(prev)
        other['last_update_time'] = other['provider_state']['apt:ubuntu:noble']['last_update_time'] = aware_dt
        merged = merge_rosdep_caches_offline(prev, other)
        assert (merged['last_update_time'], merged['provider_state']['apt:ubuntu:noble']['last_update_time'], merged['provider_state']['pip']['np']['last_update_time']) == ('2026-11-24T11:45:00Z', '2026-11-24T11:45:00Z', '2026-11-24T11:30:00Z')
        assert json.dumps(merged) and rosdep_cache_mod._normalize_prior_state({'status': 'ok', 'last_update_time': naive_dt})['last_update_time'] == '2026-11-24T11:30:00Z'
        with patch('rosdistro.rosdep_cache.urlopen', return_value=_resp('k:\n  ubuntu:\n    noble: [libk]\n')):
            assert build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml'], 'min_update_delta': 3600}, previous_cache=prev, now=_NOW)['provider_state']['apt:ubuntu:noble']['last_update_time'] == '2026-11-24T11:30:00Z'
        with patch('rosdistro.rosdep_cache.urlopen', side_effect=URLError('offline')):
            fb = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, previous_cache=prev, now=_NOW)
        assert fb['last_update_time'] == '2026-11-24T11:30:00Z' and json.dumps(fb)
    finally:
        monkeypatch.undo()
        if hasattr(time, 'tzset'):
            time.tzset()


@pytest.mark.parametrize('rule,expected', [
    ({'ubuntu': {'depends': ['other']}}, {'ubuntu': {'*': {'apt': {'packages': {}, 'depends': ['other']}}}}),
    ({'ubuntu': {'noble': {'depends': 'other'}}}, {'ubuntu': {'noble': {'apt': {'packages': {}, 'depends': ['other']}}}}),
    ({'ubuntu': {'uri': 'https://example.org/a.tgz'}}, {'ubuntu': {'*': {'source': {'uri': 'https://example.org/a.tgz'}}}}),
    ({'arch': {'aur': ['p']}, 'cygwin': {'apt-cyg': ['p']}, 'slackware': {'slackpkg': ['p']}, 'windows': {'chocolatey': ['p']}},
     {'arch': {'*': {'aur': {'packages': {'p': {}}}}}, 'cygwin': {'*': {'apt-cyg': {'packages': {'p': {}}}}}, 'slackware': {'*': {'slackpkg': {'packages': {'p': {}}}}}, 'windows': {'*': {'chocolatey': {'packages': {'p': {}}}}}}),
])
def test_rep111_depends_and_installers(rule, expected):
    assert resolve_rosdep_rule(rule) == expected
    for os_name, inst in (('suse', 'zypper'), ('freebsd', 'pkg'), ('nixos', 'nix'), ('openembedded', 'opkg'), ('almalinux', 'dnf'), ('rocky', 'dnf'), ('oracle', 'dnf'), ('cygwin', 'apt-cyg'), ('slackware', 'sbotools'), ('mint', 'apt'), ('elementary', 'apt'), ('raspbian', 'apt'), ('pop', 'apt'), ('mx', 'apt'), ('zorin', 'apt'), ('linaro', 'apt'), ('manjaro', 'pacman')):
        assert resolve_rosdep_rule({os_name: ['p']}) == {os_name: {'*': {inst: {'packages': {'p': {}}}}}}


def test_pip3_ubuntu_wildcard_fallback_and_os_tag_scoping():
    # C020 (pip3 + ubuntu wildcard fallback) & C043/C070 (os_name precedence + osx tag scoping)
    assert deep_merge_rosdep({'f': {'ubuntu': {'noble': ['new']}}}, {'f': {'ubuntu': {'*': ['old'], 'focal': ['old2']}}}) == {'f': {'ubuntu': {'noble': ['new']}}}
    replies = {
        'osx-homebrew.yaml': 'k:\n  osx:\n    homebrew: [hb-k]\n  ubuntu: [leaked-u]\n',
        'base.yaml': 'k:\n  osx:\n    macports: [mp-k]\n  ubuntu: [real-u]\npy3:\n  "*":\n    pip3: [my-py3]\n',
        'plucky/allpackages': gzip.compress(b'real-u (1.0) Real ubuntu\n'),
        '/my-py3/json': json.dumps({'info': {'summary': 'Py3', 'version': '3.0'}}),
    }
    fake_open = lambda u, timeout=None: _resp(next(v for k, v in replies.items() if k in u))
    df = DistributionFile('rolling', _dist({'debian': ['bookworm']}))
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        res = build_rosdep_cache(_idx(), {'sources': ['rosdep/osx-homebrew.yaml', 'rosdep/base.yaml'], 'ubuntu_fallback_release': 'plucky'}, distribution_file=df, now=_NOW)
        res_none = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml'], 'ubuntu_fallback_release': None}, distribution_file=df, now=_NOW)
    assert res['keys']['k']['raw'] == {'osx': {'homebrew': ['hb-k']}, 'ubuntu': ['real-u']}
    assert res['keys']['k']['resolved']['ubuntu']['*']['apt']['packages']['real-u']['version'] == '1.0'
    assert res['keys']['py3']['resolved']['*']['*']['pip3']['packages']['my-py3']['version'] == '3.0'
    assert res_none['keys']['k']['resolved']['ubuntu']['*']['apt']['packages']['real-u'] == {}


def test_fetch_url_backoff_timeout_rate_limiter_and_no_error_poisoning(monkeypatch, caplog):
    # C021 & C045 (HTTPException + HostRateLimitError + scheme-less warning + retry + timeout)
    monkeypatch.setenv('ROSDISTRO_HTTP_TIMEOUT', '7.5')
    monkeypatch.setenv('ROSDISTRO_RETRY_MAX', '5')
    clock, sleeps, timeouts, attempts = [100.0], [], [], {'flaky': 0, 'to': 0}
    monkeypatch.setattr(rosdep_cache_mod.time, 'sleep', lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)))

    def fake_open(url, timeout=None):
        timeouts.append(timeout)
        if url.endswith('/flaky'):
            attempts['flaky'] += 1
            return _resp('ok') if attempts['flaky'] > 1 else (_ for _ in ()).throw(HTTPError(url, 429, 'limit', {'Retry-After': '1'}, io.BytesIO(b'')))
        if url.endswith('/timeout'):
            attempts['to'] += 1
            return _resp('ok-to') if attempts['to'] > 1 else (_ for _ in ()).throw(socket.timeout('slow'))
        if url.endswith('/incomplete'):
            raise http.client.IncompleteRead(b'part')
        if url.endswith('/blocked'):
            raise HTTPError(url, 429, 'limit', {'Retry-After': '999'}, io.BytesIO(b''))
        raise _err(url, 404)

    cache, limiter = {}, RateLimiter(default_http_interval=0.0, monotonic_fn=lambda: clock[0])
    with use_rate_limiter(limiter), patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open), caplog.at_level(logging.WARNING, logger='rosdistro'):
        for url, key, exp in (
            ('no-scheme/x.yaml', 'ns', ('error', None)), ('https://example.org/flaky', 'f', ('ok', b'ok')),
            ('https://to.example/timeout', 't', ('ok', b'ok-to')), ('https://inc.example/incomplete', 'i', ('error', None)),
            ('https://miss.example/missing', 'm', ('not_found', None)), ('https://blocked.example/blocked', 'b', ('error', None)),
            ('https://blocked.example/after', 'b2', ('error', None)),
        ):
            assert rosdep_cache_mod._fetch_url(url, cache, key, None, 'src') == exp
    assert set(cache) == {'f', 't', 'm'} and all(t == 7.5 for t in timeouts) and sleeps == [1.0, 1.0] and any('missing URL scheme' in r.message for r in caplog.records)


def test_partial_source_failure_and_corrupt_apt_gzip(monkeypatch):
    # C022 (partial failure preserves fallback & doesn't poison session) & C045 (zlib.error)
    monkeypatch.setenv('ROSDISTRO_RETRY_MAX', '0')
    base_url = 'https://example.org/rosdistro/rosdep/'
    state = {'base_ok': False, 'apt_corrupt': False}
    prev = {
        'last_update_time': '2026-11-24T10:00:00Z', 'sources': [base_url + 'osx-homebrew.yaml', base_url + 'base.yaml'],
        'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': '2026-11-24T10:00:00Z'}},
        'keys': {'old': {'raw': {'ubuntu': ['libold']}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'libold': {'version': '1.0', 'url': 'https://packages.ubuntu.com/noble/libold'}}}}}}}},
    }

    def fake_open(url, timeout=None):
        if url.endswith('osx-homebrew.yaml'):
            return _resp('hb:\n  osx: [hb-pkg]\n')
        if url.endswith('base.yaml'):
            return _resp('old:\n  ubuntu:\n    noble: [libold]\n') if state['base_ok'] else (_ for _ in ()).throw(_err(url, 503))
        return _resp(b'\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03corrupt' if state['apt_corrupt'] else gzip.compress(b'libold (2.0) Live\n'))

    cfg, session = {'sources': ['rosdep/osx-homebrew.yaml', 'rosdep/base.yaml'], 'min_update_delta': 60}, {}
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        r_fb = build_rosdep_cache(_idx(), cfg, previous_cache=prev, session_cache=session, now=_NOW)
        assert r_fb['last_update_time'] == '2026-11-24T10:00:00Z' and 'old' in r_fb['keys']
        assert build_rosdep_cache(_idx(), cfg, session_cache=session, now=_NOW)['sources'] == [base_url + 'osx-homebrew.yaml']
        assert base_url + 'base.yaml' not in session['sources']
        state.update(base_ok=True, apt_corrupt=True)
        r_bad = build_rosdep_cache(_idx(), cfg, previous_cache=prev, session_cache=session, now=_NOW)
        assert r_bad['keys']['old']['resolved']['ubuntu']['noble']['apt']['packages']['libold']['version'] == '1.0'
        assert ('https://packages.ubuntu.com', 'noble') not in session['apt_http']
        state['apt_corrupt'] = False
        assert build_rosdep_cache(_idx(), cfg, previous_cache=prev, session_cache=session, now=_NOW)['keys']['old']['resolved']['ubuntu']['noble']['apt']['packages']['libold']['version'] == '2.0'


def test_wildcard_rebucketing_transient_apt_and_offline_merge_guards(monkeypatch):
    # C044, C046, C047, C048
    monkeypatch.setenv('ROSDISTRO_RETRY_MAX', '0')
    t1, t2 = '2026-11-24T11:50:00Z', '2026-11-24T11:55:00Z'
    prev = {
        'last_update_time': t1, 'sources': ['https://example.org/rosdistro/rosdep/base.yaml'],
        'provider_state': {'apt:debian:trixie': {'status': 'ok', 'last_update_time': t1}, 'pip': {'p': {'status': 'ok', 'last_update_time': t1}}},
        'keys': {
            'w': {'raw': {'debian': ['libw']}, 'resolved': {'debian': {'*': {'apt': {'packages': {'libw': {'version': '1-bw', 'url': 'https://packages.debian.org/bookworm/libw'}}}}}}},
            'e': {'raw': {'debian': {'trixie': ['libe']}}, 'resolved': {'debian': {'trixie': {'apt': {'packages': {'libe': {'version': '1-tx', 'url': 'https://packages.debian.org/trixie/libe'}}}}}}},
            'py': {'raw': {'*': {'pip': ['p']}}, 'resolved': {'*': {'*': {'pip': {'packages': {'p': {}}}}}}},
        },
    }
    calls, fail_apt = [], [True]

    def fake_open(url, timeout=None):
        calls.append(url)
        if url.endswith('base.yaml'):
            return _resp('w:\n  debian: [libw]\ne:\n  debian:\n    trixie: [libe]\nnew:\n  debian:\n    trixie: [libnew]\npy:\n  "*":\n    pip: [p]\n')
        if 'trixie/allpackages' in url:
            return (_ for _ in ()).throw(_err(url, 503)) if fail_apt[0] else _resp(gzip.compress(b'libw (2-tx) W\nlibe (2-tx) E\nlibnew (1-tx) N\n'))
        return _resp(json.dumps({'info': {'summary': 'P', 'version': '9.0'}}))

    df_tx = DistributionFile('rolling', _dist({'debian': ['trixie']}))
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
        r1 = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, distribution_file=df_tx, previous_cache=prev, now=_NOW)
        assert 'apt:debian:trixie' not in r1['provider_state'] and r1['keys']['w']['resolved']['debian']['*']['apt']['packages']['libw'] == {}
        assert r1['keys']['e']['resolved']['debian']['trixie']['apt']['packages']['libe']['version'] == '1-tx' and r1['keys']['py']['resolved']['*']['*']['pip']['packages']['p']['version'] == '9.0'
        fail_apt[0] = False
        r2 = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, distribution_file=df_tx, previous_cache=r1, now=_NOW + datetime.timedelta(minutes=5))
    assert r2['keys']['w']['resolved']['debian']['*']['apt']['packages']['libw']['version'] == '2-tx' and r2['keys']['new']['resolved']['debian']['trixie']['apt']['packages']['libnew']['version'] == '1-tx' and sum('trixie/allpackages' in u for u in calls) == 2

    older_pip = {'last_update_time': t1, 'provider_state': {'pip': {'p': {'status': 'ok', 'last_update_time': t1}}}, 'keys': {'py': {'raw': {}, 'resolved': {'*': {'*': {'pip': {'packages': {'p': {'version': '1.0'}}}}}}}}}
    newer_empty = {'last_update_time': t2, 'provider_state': {'pip': {'p': {'status': 'ok', 'last_update_time': t2}}}, 'keys': {'py': {'raw': {}, 'resolved': {'*': {'*': {'pip': {'packages': {'p': {}}}}}}}}}
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=lambda u, timeout=None: _resp('py:\n  "*":\n    pip: [p]\n') if u.endswith('base.yaml') else (_ for _ in ()).throw(_err(u, 503))):
        assert build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml'], 'min_update_delta': 0}, previous_cache=newer_empty, extra_previous_caches=[older_pip], now=_NOW)['keys']['py']['resolved']['*']['*']['pip']['packages']['p'] == {'version': '1.0'}

    base = {'last_update_time': t2, 'provider_state': {}, 'keys': {'a': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pa': {}}}}}}}, 'b': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pb': {'version': '1.0'}}}}}}}, 'py': {'raw': {}, 'resolved': {'*': {'*': {'pip': {'packages': {'p': {'version': '1.0'}}}}}}}}}
    partial = {'last_update_time': t1, 'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t2}, 'pip': {'p': {'status': 'ok', 'last_update_time': t2}}}, 'keys': {'a': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pa': {'version': '2.0'}}}}}}}, 'py': {'raw': {}, 'resolved': {'*': {'*': {'pip': {'packages': {'p': {}}}}}}}}}
    m = merge_rosdep_caches_offline(base, partial)
    assert 'apt:ubuntu:noble' not in m['provider_state'] and 'p' not in m['provider_state'].get('pip', {})
    assert m['keys']['a']['resolved']['ubuntu']['noble']['apt']['packages']['pa'] == {'version': '2.0'} and m['keys']['b']['resolved']['ubuntu']['noble']['apt']['packages']['pb'] == {'version': '1.0'} and m['keys']['py']['resolved']['*']['*']['pip']['packages']['p'] == {'version': '1.0'}
    # C044 in offline merge: bookworm wildcard does not overwrite/promote trixie
    m_wild = merge_rosdep_caches_offline({'last_update_time': t2, 'provider_state': {}, 'keys': {'w': {'raw': {}, 'resolved': {'debian': {'*': {'apt': {'packages': {'libw': {}}}}}}}}}, prev, distribution_file=df_tx)
    assert 'apt:debian:trixie' not in m_wild['provider_state'] and m_wild['keys']['w']['resolved']['debian']['*']['apt']['packages']['libw'] == {}
    # C044-1: same-codename warm rebuild preserves wildcard {} for absent/virtual packages when populated wildcard matches
    warm_prev = {'last_update_time': t2, 'provider_state': {'apt:debian:trixie': {'status': 'ok', 'last_update_time': t2}}, 'keys': {'w': {'raw': {}, 'resolved': {'debian': {'*': {'apt': {'packages': {'libw': {'version': '2-tx', 'url': 'https://packages.debian.org/trixie/libw'}}}}}}}, 'virt': {'raw': {}, 'resolved': {'debian': {'*': {'apt': {'packages': {'virtual-pkg': {}}}}}}}}}
    warm_apt_calls = []
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=lambda u, timeout=None: _resp('w:\n  debian: [libw]\nvirt:\n  debian: [virtual-pkg]\n') if u.endswith('base.yaml') else warm_apt_calls.append(u)):
        r_warm = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, distribution_file=df_tx, previous_cache=warm_prev, now=_NOW)
    assert warm_apt_calls == [] and r_warm['provider_state']['apt:debian:trixie']['status'] == 'ok'
    # C020-2: bare uri+depends dict resolves to source installer
    assert rosdep_cache_mod.resolve_rosdep_rule({'ubuntu': {'uri': 'https://example.org/a.tar.gz', 'depends': ['cmake']}})['ubuntu']['*'] == {'source': {'uri': 'https://example.org/a.tar.gz', 'depends': ['cmake']}}
    # C046 multi-candidate fallback: fresh partial + expired remote keeps oldest contributing timestamp (not fresh)
    t_old = '2026-10-01T00:00:00Z'
    fresh_part = {'last_update_time': t2, 'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t2}}, 'keys': {'a': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pa': {'version': '1'}}}}}}}}}
    old_full = {'last_update_time': t_old, 'provider_state': {'apt:ubuntu:noble': {'status': 'ok', 'last_update_time': t_old}}, 'keys': {'a': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pa': {'version': '0'}}}}}}}, 'b': {'raw': {}, 'resolved': {'ubuntu': {'noble': {'apt': {'packages': {'pb': {}}}}}}}}}
    df_nb = DistributionFile('rolling', _dist({'ubuntu': ['noble']}))
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=lambda u, timeout=None: _resp('a:\n  ubuntu:\n    noble: [pa]\nb:\n  ubuntu:\n    noble: [pb]\n') if u.endswith('base.yaml') else (_ for _ in ()).throw(_err(u, 503))):
        r_fb = build_rosdep_cache(_idx(), {'sources': ['rosdep/base.yaml']}, distribution_file=df_nb, previous_cache=fresh_part, extra_previous_caches=[old_full], now=_NOW)
    assert r_fb['provider_state']['apt:ubuntu:noble']['last_update_time'] == t_old
    # C047 base-limited offline merge drops base 'ok' when injected keys expand suite without replacing state
    m_lim = merge_rosdep_caches_offline(fresh_part, {'last_update_time': t1, 'provider_state': {}, 'keys': old_full['keys']}, distribution_file=df_nb, primary_config={'limit': 1}, secondary_config={})
    assert 'b' in m_lim['keys'] and 'apt:ubuntu:noble' not in m_lim['provider_state']
