import copy
import datetime
import gzip
import io
import json
import logging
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
import rosdistro.rosdep_cache as rosdep_cache_mod
from rosdistro.rosdep_cache import (
    _stringify_dict_keys,
    build_rosdep_cache,
    deep_merge_rosdep,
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
    assert merged['libdc1394-dev']['osx']['homebrew']['packages'] == ['libdc1394']
    assert merged['libdc1394-dev']['osx']['macports']['packages'] == ['libdc1394']
    assert merged['libdc1394-dev']['debian'] == ['libdc1394-dev']
    assert merged['mercurial'] == {'ubuntu': ['hg-override'], 'debian': None}
    assert merged['numpy'] == {'*': {'pip': ['numpy']}}


def test_resolve_rosdep_rule_rep111():
    assert resolve_rosdep_rule({'debian': ['a'], 'fedora': ['b'], 'arch': ['c'], 'gentoo': ['d'], 'osx': ['e'], 'alpine': ['f']}) == {
        'debian': {'*': {'apt': {'packages': {'a': {}}}}}, 'fedora': {'*': {'dnf': {'packages': {'b': {}}}}},
        'arch': {'*': {'pacman': {'packages': {'c': {}}}}}, 'gentoo': {'*': {'portage': {'packages': {'d': {}}}}},
        'osx': {'*': {'homebrew': {'packages': {'e': {}}}}}, 'alpine': {'*': {'alpine': {'packages': {'f': {}}}}},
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
    with patch('rosdistro.rosdep_cache.urlopen', side_effect=fake_open):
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
    assert dep_entry['resolved']['opensuse']['15.5'] == {'opensuse': {'packages': {'pkg-d': {}}}}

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
    assert merged == {'my-dep': {'rhel': {'8': ['winner'], '9': {'dnf': ['winner-9'], 'pip': ['extra-9']}}}}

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
    assert '- rosdep resolved 2 keys (3 apt suites: 0 to fetch, 3 cached; 4 pip packages: 0 to fetch, 4 cached)' in sess_out
    assert '[rosdep:source]' not in sess_out and '[rosdep:apt]' not in sess_out and '- fetch rosdep PyPI metadata' not in sess_out
    assert '- rosdep fetch summary [distro_b]: 8 item(s) in ' in sess_out and 'session_cache=8' in sess_out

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
