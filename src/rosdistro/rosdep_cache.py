# Software License Agreement (BSD License)
# Copyright (c) 2026, Open Source Robotics Foundation, Inc. All rights reserved.
# SPDX-License-Identifier: BSD-3-Clause

import copy
import datetime
import gzip
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import urlopen

import yaml

from . import logger

DEFAULT_ROSDEP_SOURCES = (
    'rosdep/osx-homebrew.yaml', 'rosdep/base.yaml', 'rosdep/python.yaml', 'rosdep/ruby.yaml',
)
DEFAULT_ROSDEP_CONFIG = {
    'enabled': False, 'sources': list(DEFAULT_ROSDEP_SOURCES), 'platforms': 'all',
    'limit': None, 'min_update_delta': 86400, 'yaml_alias_min_length': 20,
    'debian_base_url': 'https://packages.debian.org', 'ubuntu_base_url': 'https://packages.ubuntu.com',
    'pypi_base_url': 'https://pypi.org/pypi', 'debian_fallback_release': 'stable',
}
DEFAULT_OS_INSTALLERS = {
    'debian': 'apt', 'ubuntu': 'apt', 'fedora': 'dnf', 'rhel': 'dnf',
    'centos': 'dnf', 'openeuler': 'dnf', 'arch': 'pacman', 'gentoo': 'portage', 'osx': 'homebrew',
}
KNOWN_INSTALLERS = frozenset({
    'apt', 'dnf', 'yum', 'pacman', 'portage', 'homebrew', 'macports', 'pip', 'pip3',
    'gem', 'source', 'apk', 'zypper', 'pkg', 'conda', 'choco', 'vcpkg', 'cargo', 'npm', 'nix',
})
_APT_LINE_RE = re.compile(r'^([a-z0-9][a-z0-9+.-]*)\s+\(([^)]+)\)(?:\s+\[[A-Za-z0-9/._-]+\])?\s*(.*)$')
_PIP_SPEC_RE = re.compile(r'[<>!=~;\[\s]')


def resolve_source_url(source, base_url=None, url_query=''):
    parts = urlparse(source)
    if (parts.scheme and len(parts.scheme) > 1) or not base_url:
        return source
    url = base_url.rstrip('/') + '/' + source.lstrip('/')
    return url + (('&' if '?' in url else '?') + url_query if url_query else '')


def _stringify_key(key):
    if type(key) is str:
        return key
    if isinstance(key, bool):
        return 'true' if key else 'false'
    return str(key)


def _merge_normalized(base, overlay):
    """Merge already-normalized *overlay* into *base* in place; *base* wins on leaf collision."""
    for k, v in overlay.items():
        if k not in base:
            base[k] = v
        elif isinstance(base[k], dict) and isinstance(v, dict):
            _merge_normalized(base[k], v)
    return base


def _stringify_dict_keys(obj):
    """Recursively convert all dictionary keys to JSON-compatible strings.

    Boolean keys become ``'true'`` / ``'false'``; existing ``str`` keys are
    preserved unchanged. On key collision within the same dict, the first-seen
    entry wins (deep-merging when both values are dicts).
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            sk = _stringify_key(k)
            nv = _stringify_dict_keys(v)
            if sk not in out:
                out[sk] = nv
            elif isinstance(out[sk], dict) and isinstance(nv, dict):
                _merge_normalized(out[sk], nv)
        return out
    if isinstance(obj, list):
        return [_stringify_dict_keys(item) for item in obj]
    if obj is None or type(obj) in (str, int, float, bool):
        return obj
    return copy.deepcopy(obj)


def deep_merge_rosdep(base, overlay):
    """Deep-merge *overlay* into *base*; earlier source (*base*) wins on leaf collision."""
    return _merge_normalized(_stringify_dict_keys(base), _stringify_dict_keys(overlay))


def _norm_inst(installer, spec):
    if spec is None:
        return None
    if installer == 'source':
        return _stringify_dict_keys(spec) if isinstance(spec, dict) else {'uri': str(spec)}
    raw_pkgs = spec.get('packages') if isinstance(spec, dict) else spec
    pkgs = raw_pkgs if isinstance(raw_pkgs, list) else ([raw_pkgs] if isinstance(raw_pkgs, str) else [])
    entry = {'packages': {str(p): {} for p in pkgs}}
    if isinstance(spec, dict) and spec.get('depends') is not None:
        deps = spec['depends']
        entry['depends'] = list(deps) if isinstance(deps, list) else [deps]
    return entry


def _norm_os_rule(os_name, os_spec):
    default_inst = DEFAULT_OS_INSTALLERS.get(os_name, os_name)
    if os_spec is None:
        return {'*': None}
    if isinstance(os_spec, (list, str)) or (isinstance(os_spec, dict) and 'packages' in os_spec):
        return {'*': {default_inst: _norm_inst(default_inst, os_spec)}}
    if not isinstance(os_spec, dict):
        return {}
    versions, inst_block = {}, {}
    for k, v in os_spec.items():
        ks = _stringify_key(k)
        if ks in KNOWN_INSTALLERS:
            inst_block[ks] = _norm_inst(ks, v)
        elif v is None:
            versions[ks] = None
        elif isinstance(v, (list, str)) or (isinstance(v, dict) and 'packages' in v):
            versions[ks] = {default_inst: _norm_inst(default_inst, v)}
        elif isinstance(v, dict):
            versions[ks] = {_stringify_key(ik): _norm_inst(_stringify_key(ik), iv) for ik, iv in v.items()}
    if inst_block:
        versions['*'] = dict(versions['*'], **inst_block) if isinstance(versions.get('*'), dict) else inst_block
    return versions


def resolve_rosdep_rule(rule, platforms='all'):
    """Resolve a REP-111 rosdep rule into ``{os: {ver: {installer: ...} | None}}``."""
    if not isinstance(rule, dict):
        return {}
    rule = _stringify_dict_keys(rule)
    norm = {k: _norm_os_rule(k, v) for k, v in rule.items()}
    if platforms == 'all':
        return {k: v for k, v in norm.items() if v}
    if not isinstance(platforms, dict):
        return {}
    resolved = {}
    for os_name, req_vers in platforms.items():
        os_key = _stringify_key(os_name)
        os_rules = norm.get(os_key)
        wild = _norm_os_rule(os_key, rule['*']) if '*' in rule else None
        out = {}
        for ver in (['*'] if not req_vers else [_stringify_key(v) for v in req_vers]):
            src = os_rules if (os_rules is not None and (ver in os_rules or '*' in os_rules)) else wild
            if src is not None and (ver in src or '*' in src):
                out[ver] = copy.deepcopy(src[ver] if ver in src else src['*'])
        if out:
            resolved[os_key] = out
    return resolved


def parse_apt_allpackages(raw_bytes, base_url, codename, needed_pkgs=None):
    """Parse Debian/Ubuntu ``allpackages?format=txt.gz``, keeping only *needed_pkgs*."""
    text = (gzip.decompress(raw_bytes) if raw_bytes[:2] == b'\x1f\x8b' else raw_bytes).decode('utf-8', errors='replace')
    prefix, out = '%s/%s/' % (base_url.rstrip('/'), codename), {}
    for line in text.splitlines():
        m = _APT_LINE_RE.match(line)
        if m and (needed_pkgs is None or m.group(1) in needed_pkgs) and m.group(1) not in out:
            out[m.group(1)] = {'description': m.group(3).strip(), 'version': m.group(2).split(',')[0].strip().split()[0], 'url': prefix + m.group(1)}
    return out


def parse_pypi_metadata(raw_bytes, pkg_name):
    """Extract compact metadata dict from a PyPI ``/pypi/<pkg>/json`` payload."""
    data = json.loads(raw_bytes.decode('utf-8', errors='replace'))
    info = data.get('info') if isinstance(data, dict) and isinstance(data.get('info'), dict) else {}
    homepage = (info.get('home_page') or '').strip()
    homepage = '' if homepage.upper() == 'UNKNOWN' else homepage
    if not homepage and isinstance(info.get('project_urls'), dict):
        umap = {str(k).lower(): str(v).strip() for k, v in info['project_urls'].items() if v}
        homepage = next((umap[c] for c in ('homepage', 'home', 'home page', 'repository', 'source') if umap.get(c)), '') or next(iter(umap.values()), '')
    lic = ''
    for raw_lic in (info.get('license_expression'), info.get('license')):
        if isinstance(raw_lic, str):
            txt = raw_lic.strip()
            if txt and txt.upper() != 'UNKNOWN' and '\n' not in txt and '\r' not in txt and len(txt) <= 120:
                lic = txt
                break
    pkg_url = (info.get('package_url') or info.get('project_url') or '').strip()
    meta = {
        'description': (info.get('summary') or '').strip(),
        'version': str(info.get('version') or '').strip(),
        'url': pkg_url or ('https://pypi.org/project/%s/' % pkg_name),
    }
    if homepage:
        meta['homepage'] = homepage
    if lic:
        meta['license'] = lic
    return meta


def intern_rosdep_data(keys_data, min_str_length=20):
    """Return ``(interned_copy, reused_ids)`` sharing equal non-empty containers and long strings."""
    memo, reused_ids = {}, set()

    def _intern(key, val):
        if key in memo:
            reused_ids.add(id(memo[key]))
            return memo[key], key
        memo[key] = val
        return val, key

    def _visit(node):
        if isinstance(node, str):
            return _intern(('s', node), node) if len(node) >= min_str_length else (node, ('s', node))
        if isinstance(node, list):
            parts = [_visit(x) for x in node]
            vals, k = [v for v, _ in parts], ('l', tuple(ck for _, ck in parts))
            return _intern(k, vals) if vals else (vals, k)
        if isinstance(node, dict):
            out, keys = {}, []
            for dk, dv in node.items():
                out[dk], ck = _visit(dv)
                keys.append((type(dk).__name__, str(dk), ck))
            k = ('d', tuple(sorted(keys)))
            return _intern(k, out) if out else (out, k)
        return node, (type(node).__name__, node)

    return _visit(keys_data)[0], reused_ids


def _iter_pkgs(keys_dict, rel_plats, deb_fb):
    for entry in (keys_dict or {}).values():
        res = entry.get('resolved') if isinstance(entry, dict) else None
        for os_n, vers in (res.items() if isinstance(res, dict) else ()):
            for ver, insts in (vers.items() if isinstance(vers, dict) else ()):
                if not isinstance(insts, dict):
                    continue
                if os_n in ('debian', 'ubuntu') and isinstance(insts.get('apt'), dict):
                    plats = rel_plats.get(os_n)
                    code = ver if ver != '*' else (str(plats[-1]) if plats else (str(deb_fb) if os_n == 'debian' and deb_fb else None))
                    if code:
                        yield ('apt', os_n, code, insts['apt'].get('packages') or {})
                if isinstance(insts.get('pip'), dict):
                    yield ('pip', None, None, insts['pip'].get('packages') or {})


def _is_fresh(state, ttl, now):
    ts = state.get('last_update_time') if isinstance(state, dict) else None
    if ttl <= 0 or not isinstance(ts, str):
        return False
    try:
        dt = datetime.datetime.fromisoformat(ts[:-1] + '+00:00' if ts.endswith('Z') else ts)
    except ValueError:
        return False
    return (now - (dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc))).total_seconds() < ttl


def _fetch_url(url, cache, key, timeout, label):
    if key in cache:
        return cache[key]
    if not urlparse(url).scheme:
        cache[key] = ('error', None)
    else:
        try:
            with urlopen(url, timeout=timeout) as fh:
                cache[key] = ('ok', fh.read())
        except HTTPError as e:
            cache[key] = ('not_found' if e.code == 404 else 'error', None)
            if e.code != 404:
                logger.warning('HTTP %s fetching %s %s: %s', e.code, label, url, e)
        except (URLError, OSError, ValueError) as e:
            logger.warning('Failed fetching %s %s: %s', label, url, e)
            cache[key] = ('error', None)
    return cache[key]


def build_rosdep_cache(index, rosdep_config, distribution_file=None, previous_cache=None, session_cache=None, now=None, timeout=30):
    """Load, merge, resolve, and enrich rosdep rules for Format 3 ``rosdep_resources``."""
    cfg = dict(DEFAULT_ROSDEP_CONFIG, **(rosdep_config or {}))
    session = {} if session_cache is None else session_cache
    now_dt = now or datetime.datetime.now(datetime.timezone.utc)
    now_dt = now_dt if now_dt.tzinfo else now_dt.replace(tzinfo=datetime.timezone.utc)
    now_iso, ttl = now_dt.replace(microsecond=0).isoformat(), int(cfg['min_update_delta'])
    base_url = index.base_url if isinstance(getattr(index, 'base_url', None), str) else None
    url_query = index.url_query if isinstance(getattr(index, 'url_query', None), str) else ''

    sources = DEFAULT_ROSDEP_SOURCES if cfg['sources'] is None else cfg['sources']
    resolved_urls = [resolve_source_url(s, base_url, url_query) for s in sources]
    src_cache, merged, loaded_any = session.setdefault('sources', {}), {}, False
    for url in resolved_urls:
        if url not in src_cache:
            st, raw = _fetch_url(url, session.setdefault('_raw', {}), url, timeout, 'rosdep source')
            src_cache[url] = None
            if st == 'ok':
                try:
                    parsed = yaml.safe_load(raw.decode('utf-8', errors='replace'))
                    src_cache[url] = _stringify_dict_keys(parsed) if isinstance(parsed, dict) else {}
                except yaml.YAMLError as e:
                    logger.warning('Invalid YAML in rosdep source %s: %s', url, e)
        if src_cache[url] is not None:
            merged, loaded_any = deep_merge_rosdep(merged, src_cache[url]), True

    prev = _stringify_dict_keys(previous_cache) if isinstance(previous_cache, dict) else {}
    if not loaded_any:
        return prev if prev else {}

    rp = getattr(distribution_file, 'release_platforms', None)
    rel_plats = rp if isinstance(rp, dict) else {}
    target_plats = rel_plats if cfg['platforms'] == 'release_platforms' else cfg['platforms']
    apt_bases = {'debian': cfg['debian_base_url'].rstrip('/'), 'ubuntu': cfg['ubuntu_base_url'].rstrip('/')}
    pypi_base, deb_fb = cfg['pypi_base_url'].rstrip('/'), cfg['debian_fallback_release']
    prev_state = prev.get('provider_state') if isinstance(prev.get('provider_state'), dict) else {}
    prev_apt, prev_pip = {}, {}
    for kind, os_n, code, pkgs in _iter_pkgs(prev.get('keys'), rel_plats, deb_fb):
        bucket = prev_apt.setdefault((os_n, code), {}) if kind == 'apt' else prev_pip
        for p, m in pkgs.items():
            if isinstance(m, dict) and (p not in bucket or (not bucket[p] and m)):
                bucket[p] = copy.deepcopy(m)

    names = sorted(merged)[:int(cfg['limit'])] if cfg['limit'] is not None else sorted(merged)
    keys_out = {
        _stringify_key(k): {
            'raw': _stringify_dict_keys(merged[k]),
            'resolved': resolve_rosdep_rule(merged[k], target_plats),
        }
        for k in names
    }
    needed_apt, needed_pip = {}, set()
    for kind, os_n, code, pkgs in _iter_pkgs(keys_out, rel_plats, deb_fb):
        (needed_apt.setdefault((os_n, code), set()) if kind == 'apt' else needed_pip).update(pkgs)

    provider_state, apt_meta, apt_http = {}, {}, session.setdefault('apt_http', {})
    for (os_n, code), pkgs in sorted(needed_apt.items()):
        skey, cached, prior = 'apt:%s:%s' % (os_n, code), prev_apt.get((os_n, code), {}), prev_state.get('apt:%s:%s' % (os_n, code))
        if not pkgs:
            continue
        if _is_fresh(prior, ttl, now_dt) and (prior.get('status') == 'not_found' or (prior.get('status') == 'ok' and pkgs <= set(cached))):
            provider_state[skey], apt_meta[(os_n, code)] = dict(prior), cached
            continue
        eff, base = code, apt_bases[os_n]
        st, raw = _fetch_url('%s/%s/allpackages?format=txt.gz' % (base, quote(code, safe='')), apt_http, (base, code), timeout, 'apt index')
        if st == 'not_found' and os_n == 'debian' and deb_fb and code != deb_fb:
            eff = str(deb_fb)
            st, raw = _fetch_url('%s/%s/allpackages?format=txt.gz' % (base, quote(eff, safe='')), apt_http, (base, eff), timeout, 'apt index')
        if st == 'ok':
            try:
                apt_meta[(os_n, code)], provider_state[skey] = parse_apt_allpackages(raw, base, eff, pkgs), {'last_update_time': now_iso, 'status': 'ok'}
                continue
            except (OSError, EOFError, ValueError) as e:
                logger.warning('Failed parsing apt index %s:%s: %s', os_n, eff, e)
        elif st == 'not_found':
            provider_state[skey] = {'last_update_time': now_iso, 'status': 'not_found'}
            continue
        apt_meta[(os_n, code)] = cached
        if isinstance(prior, dict):
            provider_state[skey] = dict(prior)

    prev_pip_state = prev_state.get('pip') if isinstance(prev_state.get('pip'), dict) else {}
    pip_cache, pip_state, pip_meta = session.setdefault('pip', {}), {}, {}
    for pkg in sorted(needed_pip):
        prior, skey = prev_pip_state.get(pkg), (pypi_base, pkg)
        if skey not in pip_cache and _is_fresh(prior, ttl, now_dt) and (prior.get('status') == 'not_found' or (prior.get('status') == 'ok' and pkg in prev_pip)):
            pip_state[pkg] = dict(prior)
            if pkg in prev_pip:
                pip_meta[pkg] = prev_pip[pkg]
            continue
        qn = _PIP_SPEC_RE.split(pkg, 1)[0] or pkg
        st, raw = _fetch_url('%s/%s/json' % (pypi_base, quote(qn, safe='')), pip_cache, skey, timeout, 'PyPI')
        if st == 'ok':
            try:
                meta = raw if isinstance(raw, dict) else parse_pypi_metadata(raw, qn)
                pip_cache[skey], pip_meta[pkg], pip_state[pkg] = ('ok', meta), meta, {'last_update_time': now_iso, 'status': 'ok'}
                continue
            except ValueError as e:
                logger.warning('Failed parsing PyPI metadata %s: %s', pkg, e)
                pip_cache[skey] = ('error', None)
        elif st == 'not_found':
            pip_state[pkg] = {'last_update_time': now_iso, 'status': 'not_found'}
            continue
        if pkg in prev_pip:
            pip_meta[pkg] = prev_pip[pkg]
        if isinstance(prior, dict):
            pip_state[pkg] = dict(prior)
    if pip_state:
        provider_state['pip'] = pip_state

    for kind, os_n, code, pkgs in _iter_pkgs(keys_out, rel_plats, deb_fb):
        src = apt_meta.get((os_n, code), {}) if kind == 'apt' else pip_meta
        for p in list(pkgs):
            if p in src:
                pkgs[p] = copy.deepcopy(src[p])
    return {'_last_update_time': now_iso, 'sources': resolved_urls, 'provider_state': provider_state, 'keys': keys_out}
