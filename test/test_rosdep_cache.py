import gzip
import json

from rosdistro import Index
from rosdistro.rosdep_cache import (
    deep_merge_rosdep,
    parse_apt_allpackages,
    parse_pypi_metadata,
    resolve_rosdep_rule,
    resolve_source_url,
)


def _idx(base='https://example.org/rosdistro', query=''):
    return Index({'type': 'index', 'version': 4, 'distributions': {}}, base_url=base, url_query=query)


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
