# Software License Agreement (BSD License)
# Copyright (c) 2026, Open Source Robotics Foundation, Inc. All rights reserved.
# SPDX-License-Identifier: BSD-3-Clause

import copy
import datetime
import gzip
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import urlopen

import yaml

from . import logger
from .cache_profiler import trace_fetch
from .common import format_utc_timestamp, parse_iso_timestamp
from .fetch_reporter import (
    emit_console,
    format_duration,
    format_phase_summary,
    get_active_reporter,
)

DEFAULT_PIP_PROGRESS_INTERVAL_S = 5.0
DEFAULT_PIP_PROGRESS_STEP = 50

DEFAULT_ROSDEP_SOURCES = (
    'rosdep/osx-homebrew.yaml', 'rosdep/base.yaml', 'rosdep/python.yaml', 'rosdep/ruby.yaml',
)
DEFAULT_ROSDEP_CONFIG = {
    'enabled': False, 'sources': list(DEFAULT_ROSDEP_SOURCES), 'platforms': 'all',
    'limit': None, 'min_update_delta': 86400,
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


def _parse_utc_timestamp(ts):
    return parse_iso_timestamp(ts)


def _is_fresh(state, ttl, now):
    if ttl <= 0 or not isinstance(state, dict):
        return False
    dt = _parse_utc_timestamp(state.get('last_update_time'))
    if dt is None:
        return False
    return (now - dt).total_seconds() < ttl


def _normalize_prior_state(prior):
    out = dict(prior)
    ts = out.get('last_update_time')
    if isinstance(ts, str) and parse_iso_timestamp(ts) is not None:
        out['last_update_time'] = format_utc_timestamp(ts, strip_microseconds=True)
    return out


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


def _is_apt_prev_fresh(prior, cached, pkgs, ttl, now_dt):
    return _is_fresh(prior, ttl, now_dt) and (
        prior.get('status') == 'not_found'
        or (prior.get('status') == 'ok' and pkgs <= set(cached))
    )


def _is_apt_session_cached(apt_http, base, os_n, code, deb_fb):
    if (base, code) not in apt_http:
        return False
    if apt_http[(base, code)][0] == 'not_found' and os_n == 'debian' and deb_fb and code != deb_fb:
        return (base, str(deb_fb)) in apt_http
    return True


def _is_pip_prev_fresh(prior, pkg, prev_pip, ttl, now_dt):
    return _is_fresh(prior, ttl, now_dt) and (
        prior.get('status') == 'not_found'
        or (prior.get('status') == 'ok' and pkg in prev_pip)
    )


def _prepare_rosdep_candidates(
    previous_cache, extra_previous_caches, rel_plats, apt_bases, pypi_base, deb_fb
):
    raw_items = []
    if previous_cache is not None:
        raw_items.append(previous_cache)
    for item in (extra_previous_caches or ()):
        if item is not None:
            raw_items.append(item)

    candidates = []
    seen_ids = set()
    for priority, item in enumerate(raw_items):
        if isinstance(item, tuple) and len(item) == 2:
            raw_data, cand_cfg = item
        else:
            raw_data, cand_cfg = item, None
        if not isinstance(raw_data, dict) or not raw_data:
            continue
        if id(raw_data) in seen_ids:
            continue
        seen_ids.add(id(raw_data))
        data = _stringify_dict_keys(raw_data)
        if isinstance(cand_cfg, dict):
            deb_url = str(cand_cfg.get('debian_base_url', DEFAULT_ROSDEP_CONFIG['debian_base_url'])).rstrip('/')
            ubu_url = str(cand_cfg.get('ubuntu_base_url', DEFAULT_ROSDEP_CONFIG['ubuntu_base_url'])).rstrip('/')
            py_url = str(cand_cfg.get('pypi_base_url', DEFAULT_ROSDEP_CONFIG['pypi_base_url'])).rstrip('/')
            cand_deb_fb = cand_cfg.get('debian_fallback_release', DEFAULT_ROSDEP_CONFIG['debian_fallback_release'])
            apt_compat = {
                'debian': (deb_url == apt_bases['debian'] and cand_deb_fb == deb_fb),
                'ubuntu': (ubu_url == apt_bases['ubuntu']),
            }
            pip_compat = (py_url == pypi_base)
        else:
            apt_compat = {'debian': True, 'ubuntu': True}
            pip_compat = True

        state = data.get('provider_state') if isinstance(data.get('provider_state'), dict) else {}
        pip_state = state.get('pip') if isinstance(state.get('pip'), dict) else {}
        prev_apt, prev_pip = {}, {}
        for kind, os_n, code, pkgs in _iter_pkgs(data.get('keys'), rel_plats, deb_fb):
            bucket = prev_apt.setdefault((os_n, code), {}) if kind == 'apt' else prev_pip
            for p, m in pkgs.items():
                if isinstance(m, dict) and (p not in bucket or (not bucket[p] and m)):
                    bucket[p] = copy.deepcopy(m)

        candidates.append({
            'priority': priority,
            'data': data,
            'cfg': cand_cfg,
            'state': state,
            'pip_state': pip_state,
            'apt': prev_apt,
            'pip': prev_pip,
            'apt_compat': apt_compat,
            'pip_compat': pip_compat,
        })
    return candidates

