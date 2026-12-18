# Software License Agreement (BSD License)
# Copyright (c) 2026, Open Source Robotics Foundation, Inc. All rights reserved.
# SPDX-License-Identifier: BSD-3-Clause

import copy
import datetime
import gzip
import http.client
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import urlopen
import zlib

import yaml

from . import logger
from .cache_profiler import trace_fetch
from .common import format_utc_timestamp, parse_iso_timestamp, sanitize_url_for_trace
from .fetch_reporter import (
    emit_console,
    format_duration,
    format_phase_summary,
    get_active_reporter,
)
from .manifest_provider import get_http_timeout
from .rate_limiter import HostRateLimitError, get_retry_max, open_url_with_backoff

DEFAULT_PIP_PROGRESS_INTERVAL_S = 5.0
DEFAULT_PIP_PROGRESS_STEP = 50

DEFAULT_ROSDEP_SOURCES = (
    'rosdep/osx-homebrew.yaml', 'rosdep/base.yaml', 'rosdep/python.yaml', 'rosdep/ruby.yaml',
)
DEFAULT_ROSDEP_SOURCE_TAGS = {'rosdep/osx-homebrew.yaml': frozenset({'osx'})}
DEFAULT_ROSDEP_CONFIG = {
    'enabled': False, 'sources': list(DEFAULT_ROSDEP_SOURCES), 'platforms': 'all',
    'limit': None, 'min_update_delta': 86400,
    'debian_base_url': 'https://packages.debian.org', 'ubuntu_base_url': 'https://packages.ubuntu.com',
    'pypi_base_url': 'https://pypi.org/pypi', 'debian_fallback_release': 'stable', 'ubuntu_fallback_release': 'noble',
}
DEFAULT_OS_INSTALLERS = {
    'debian': 'apt', 'ubuntu': 'apt', 'mint': 'apt', 'elementary': 'apt', 'raspbian': 'apt', 'pop': 'apt',
    'mx': 'apt', 'zorin': 'apt', 'linaro': 'apt', 'fedora': 'dnf', 'rhel': 'dnf', 'centos': 'dnf',
    'almalinux': 'dnf', 'rocky': 'dnf', 'oracle': 'dnf', 'openeuler': 'dnf', 'arch': 'pacman',
    'manjaro': 'pacman', 'gentoo': 'portage', 'osx': 'homebrew', 'alpine': 'apk', 'opensuse': 'zypper',
    'suse': 'zypper', 'freebsd': 'pkg', 'nixos': 'nix', 'openembedded': 'opkg', 'cygwin': 'apt-cyg', 'slackware': 'sbotools',
}
KNOWN_INSTALLERS = frozenset({
    'apt', 'dnf', 'yum', 'pacman', 'portage', 'homebrew', 'macports', 'pip', 'pip3', 'gem', 'source',
    'apk', 'zypper', 'pkg', 'conda', 'choco', 'chocolatey', 'vcpkg', 'cargo', 'npm', 'nix',
    'aur', 'apt-cyg', 'sbotools', 'slackpkg', 'opkg',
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
    if isinstance(obj, datetime.datetime):
        return format_utc_timestamp(_parse_utc_timestamp(obj), strip_microseconds=True)
    return copy.deepcopy(obj)


def deep_merge_rosdep(base, overlay):
    """Merge *overlay* into *base* at ``(key, os_name)`` level (matching ``rosdep2`` reverse_merge)."""
    out = _stringify_dict_keys(base)
    for k, v in _stringify_dict_keys(overlay).items():
        if k not in out:
            out[k] = v
        elif isinstance(out[k], dict) and isinstance(v, dict):
            for os_name, rules in v.items():
                out[k].setdefault(os_name, rules)
    return out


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


def _norm_leaf_spec(default_inst, spec):
    if not (isinstance(spec, (list, str)) or (isinstance(spec, dict) and any(k in spec for k in ('packages', 'depends', 'uri')))):
        return None
    inst = 'source' if isinstance(spec, dict) and 'uri' in spec and 'packages' not in spec else default_inst
    return {inst: _norm_inst(inst, spec)}


def _norm_os_rule(os_name, os_spec):
    default_inst = DEFAULT_OS_INSTALLERS.get(os_name, os_name)
    if os_spec is None:
        return {'*': None}
    leaf = _norm_leaf_spec(default_inst, os_spec)
    if leaf is not None:
        return {'*': leaf}
    if not isinstance(os_spec, dict):
        return {}
    versions, inst_block = {}, {}
    for k, v in os_spec.items():
        ks = _stringify_key(k)
        if ks in KNOWN_INSTALLERS:
            inst_block[ks] = _norm_inst(ks, v)
        elif v is None:
            versions[ks] = None
        elif (vleaf := _norm_leaf_spec(default_inst, v)) is not None:
            versions[ks] = vleaf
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


def _iter_pkgs(keys_dict, rel_plats, deb_fb, ubu_fb=None):
    fbs = {'debian': deb_fb, 'ubuntu': ubu_fb}
    for entry in (keys_dict or {}).values():
        res = entry.get('resolved') if isinstance(entry, dict) else None
        for os_n, vers in (res.items() if isinstance(res, dict) else ()):
            for ver, insts in (vers.items() if isinstance(vers, dict) else ()):
                if not isinstance(insts, dict):
                    continue
                if os_n in fbs and isinstance(insts.get('apt'), dict):
                    plats, fb = rel_plats.get(os_n), fbs[os_n]
                    code = ver if ver != '*' else (str(plats[-1]) if plats else (str(fb) if fb else None))
                    if code:
                        yield ('apt', os_n, code, insts['apt'].get('packages') or {}, ver == '*')
                for pip_key in ('pip', 'pip3'):
                    if isinstance(insts.get(pip_key), dict):
                        yield ('pip', None, None, insts[pip_key].get('packages') or {}, False)


def _collect_cached_pkgs(keys_dict, rel_plats, deb_fb, ubu_fb, apt_bases, state=None):
    apt_out, pip_out = {}, {}
    wild_empty, wild_matched, wild_mismatch = {}, set(), set()
    for kind, os_n, code, pkgs, is_wild in _iter_pkgs(keys_dict, rel_plats, deb_fb, ubu_fb):
        if kind == 'apt':
            suite = (os_n, code)
            st = state.get('apt:%s:%s' % suite) if isinstance(state, dict) else None
            is_ok = isinstance(st, dict) and st.get('status') == 'ok'
            base = apt_bases[os_n]
            prefixes = ('%s/%s/' % (base, code),) + (('%s/%s/' % (base, deb_fb),) if os_n == 'debian' and deb_fb else ())
            bucket = apt_out.setdefault(suite, {})
            for p, m in pkgs.items():
                if not isinstance(m, dict):
                    continue
                if not m:
                    if is_ok and p not in bucket:
                        (wild_empty.setdefault(suite, set()).add(p) if is_wild else bucket.setdefault(p, {}))
                elif not is_wild:
                    if not bucket.get(p):
                        bucket[p] = copy.deepcopy(m)
                elif isinstance(m.get('url'), str) and m['url'].startswith(prefixes):
                    wild_matched.add(suite)
                    if not bucket.get(p):
                        bucket[p] = copy.deepcopy(m)
                else:
                    wild_mismatch.add(suite)
        else:
            for p, m in pkgs.items():
                if isinstance(m, dict) and m and p not in pip_out:
                    pip_out[p] = copy.deepcopy(m)
    for suite, empties in wild_empty.items():
        if suite in wild_matched and suite not in wild_mismatch:
            bucket = apt_out.setdefault(suite, {})
            for p in empties:
                bucket.setdefault(p, {})
    return apt_out, pip_out


def _mirror_compat(cand_cfg, apt_bases, pypi_base, deb_fb, ubu_fb):
    if not isinstance(cand_cfg, dict):
        return {'debian': True, 'ubuntu': True}, True
    apt_compat = {
        os_n: (
            str(cand_cfg.get(os_n + '_base_url', DEFAULT_ROSDEP_CONFIG[os_n + '_base_url'])).rstrip('/') == apt_bases[os_n]
            and cand_cfg.get(os_n + '_fallback_release', DEFAULT_ROSDEP_CONFIG[os_n + '_fallback_release']) == fb
        )
        for os_n, fb in (('debian', deb_fb), ('ubuntu', ubu_fb))
    }
    return apt_compat, str(cand_cfg.get('pypi_base_url', DEFAULT_ROSDEP_CONFIG['pypi_base_url'])).rstrip('/') == pypi_base


def _parse_utc_timestamp(ts):
    dt = parse_iso_timestamp(ts)
    if dt is None:
        return None
    return dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None else dt.astimezone(datetime.timezone.utc)


def _is_fresh(state, ttl, now):
    if ttl <= 0 or not isinstance(state, dict):
        return False
    dt = _parse_utc_timestamp(state.get('last_update_time'))
    return dt is not None and (now - dt).total_seconds() < ttl


def _normalize_prior_state(prior):
    return _normalize_rosdep_timestamp(dict(prior))


def _fetch_url(url, cache, key, timeout, label):
    if key in cache and cache[key][0] in ('ok', 'not_found'):
        return cache[key]
    safe_url = sanitize_url_for_trace(url)
    if not urlparse(url).scheme:
        logger.warning('Skipping %s with missing URL scheme: %s', label, safe_url)
        return ('error', None)
    try:
        resp, slot_cm = open_url_with_backoff(
            url, urlopen_fn=urlopen, fetch_type='rosdep', timeout=get_http_timeout() if timeout is None else timeout,
            retry_max=get_retry_max(), is_retryable_fn=lambda e, _ra: e.code in (429, 500, 502, 503),
            sleep_fn=time.sleep, warn_fn=logger.warning, provider_label=label,
        )
        try:
            with resp as fh:
                cache[key] = ('ok', fh.read())
        finally:
            if slot_cm is not None:
                slot_cm.__exit__(None, None, None)
        return cache[key]
    except HTTPError as e:
        if e.code == 404:
            cache[key] = ('not_found', None)
            return cache[key]
        logger.warning('HTTP %s fetching %s %s: %s', e.code, label, safe_url, e)
    except (URLError, OSError, ValueError, http.client.HTTPException, HostRateLimitError) as e:
        logger.warning('Failed fetching %s %s: %s', label, safe_url, e)
    return ('error', None)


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
        or (prior.get('status') == 'ok' and bool(prev_pip.get(pkg)))
    )


def _prepare_rosdep_candidates(
    previous_cache, extra_previous_caches, rel_plats, apt_bases, pypi_base, deb_fb, ubu_fb=None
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
        apt_compat, pip_compat = _mirror_compat(cand_cfg, apt_bases, pypi_base, deb_fb, ubu_fb)

        state = data.get('provider_state') if isinstance(data.get('provider_state'), dict) else {}
        pip_state = state.get('pip') if isinstance(state.get('pip'), dict) else {}
        prev_apt, prev_pip = _collect_cached_pkgs(data.get('keys'), rel_plats, deb_fb, ubu_fb, apt_bases, state=state)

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


def _select_fresh_apt(candidates, os_n, code, pkgs, ttl, now_dt):
    skey = 'apt:%s:%s' % (os_n, code)
    compat = [c for c in candidates if c['apt_compat'].get(os_n, True)]
    single_hits = []
    fresh_ok = []
    for c in compat:
        prior = c['state'].get(skey)
        cached = c['apt'].get((os_n, code), {})
        if _is_apt_prev_fresh(prior, cached, pkgs, ttl, now_dt):
            dt = _parse_utc_timestamp(prior.get('last_update_time'))
            single_hits.append(((dt.timestamp(), -c['priority']), prior, cached))
        elif _is_fresh(prior, ttl, now_dt) and prior.get('status') == 'ok':
            dt = _parse_utc_timestamp(prior.get('last_update_time'))
            fresh_ok.append(((dt.timestamp(), -c['priority']), dt, prior, cached))

    if single_hits:
        _, prior, cached = max(single_hits, key=lambda item: item[0])
        return dict(prior), cached

    if len(fresh_ok) > 1:
        union_keys = set()
        for _, _, _, cached in fresh_ok:
            union_keys.update(cached.keys())
        if pkgs <= union_keys:
            merged_cached = {}
            for _, _, _, cached in sorted(fresh_ok, key=lambda item: item[0], reverse=True):
                for p, m in cached.items():
                    if p not in merged_cached or (not merged_cached[p] and m):
                        merged_cached[p] = m
            oldest = min(fresh_ok, key=lambda item: item[1])
            return {'last_update_time': oldest[2]['last_update_time'], 'status': 'ok'}, merged_cached
    return None, None


def _fallback_apt(candidates, os_n, code, pkgs=None):
    skey = 'apt:%s:%s' % (os_n, code)
    ranked = []
    for c in candidates:
        if not c['apt_compat'].get(os_n, True):
            continue
        prior, cached = c['state'].get(skey), c['apt'].get((os_n, code), {})
        if not cached and not isinstance(prior, dict):
            continue
        dt = _parse_utc_timestamp(prior.get('last_update_time')) if isinstance(prior, dict) else None
        ranked.append(((1 if dt is not None else 0, dt.timestamp() if dt is not None else float('-inf'), -c['priority']), prior, dt, cached))
    if not ranked:
        return None, {}
    ranked.sort(key=lambda item: item[0], reverse=True)
    best_prior = next((dict(p) for _, p, _, _ in ranked if isinstance(p, dict)), None)
    merged_cached, owner_prior = {}, {}
    for _, prior, dt, cached in ranked:
        for p, m in cached.items():
            if p not in merged_cached or (not merged_cached[p] and m):
                merged_cached[p] = m
                owner_prior[p] = (prior, dt)
    if isinstance(best_prior, dict) and best_prior.get('status') == 'ok':
        check_pkgs = set(pkgs) if pkgs is not None else set(merged_cached)
        owners = [owner_prior.get(p) for p in check_pkgs]
        if check_pkgs and all(o and isinstance(o[0], dict) and o[0].get('status') == 'ok' and o[1] is not None for o in owners):
            best_prior = dict(min(owners, key=lambda o: o[1])[0])
        else:
            best_prior = None
    return best_prior, merged_cached


def _select_fresh_pip(candidates, pkg, ttl, now_dt):
    hits = []
    for c in candidates:
        if not c['pip_compat']:
            continue
        prior = c['pip_state'].get(pkg)
        if _is_pip_prev_fresh(prior, pkg, c['pip'], ttl, now_dt):
            dt = _parse_utc_timestamp(prior.get('last_update_time'))
            hits.append(((dt.timestamp(), -c['priority']), prior, c['pip'].get(pkg)))
    if not hits:
        return None, None
    _, prior, meta = max(hits, key=lambda item: item[0])
    return dict(prior), meta


def _fallback_pip(candidates, pkg):
    ranked = []
    for c in candidates:
        if not c['pip_compat']:
            continue
        prior = c['pip_state'].get(pkg)
        has_meta = bool(c['pip'].get(pkg))
        if not has_meta and not isinstance(prior, dict):
            continue
        dt = _parse_utc_timestamp(prior.get('last_update_time')) if isinstance(prior, dict) else None
        key = (1 if has_meta else 0, 1 if dt is not None else 0, dt.timestamp() if dt is not None else float('-inf'), -c['priority'])
        ranked.append((key, prior, c['pip'].get(pkg) if has_meta else None, has_meta))
    if not ranked:
        return None, None, False
    _, prior, meta, has_meta = max(ranked, key=lambda item: item[0])
    return (dict(prior) if isinstance(prior, dict) else None), meta, has_meta


def _select_offline_fallback(candidates, resolved_urls):
    if not candidates:
        return {}
    matching = [c for c in candidates if c['data'].get('sources') == resolved_urls]
    pool = matching if matching else candidates

    def _sort_key(c):
        dt = _parse_utc_timestamp(c['data'].get('last_update_time'))
        return (1 if dt is not None else 0, dt.timestamp() if dt is not None else float('-inf'), -c['priority'])

    return max(pool, key=_sort_key)['data']


def _format_platforms_desc(platforms):
    if isinstance(platforms, dict):
        return ','.join(sorted(str(k) for k in platforms)) or 'none'
    return str(platforms)


def _load_rosdep_sources(sources, resolved_urls, session, timeout, effective_dist, record_fn):
    src_cache, raw_cache, merged, loaded_urls, failed_urls = session.setdefault('sources', {}), session.setdefault('_raw', {}), {}, [], []
    for raw_source, url in zip(sources, resolved_urls):
        target = str(raw_source)
        was_session_cached = url in src_cache and isinstance(src_cache[url], dict)
        fetch_type = (
            'session_cache' if was_session_cached
            else ('local_file' if urlparse(url).scheme == 'file' else 'http')
        )
        data = src_cache[url] if was_session_cached else None
        with trace_fetch('rosdep:source', target, fetch_type, dist_name=effective_dist) as sspan:
            if not was_session_cached:
                st, raw = _fetch_url(url, raw_cache, url, timeout, 'rosdep source')
                if st == 'ok':
                    try:
                        parsed = yaml.safe_load(raw.decode('utf-8', errors='replace'))
                        data = src_cache[url] = _stringify_dict_keys(parsed) if isinstance(parsed, dict) else {}
                    except yaml.YAMLError as e:
                        logger.warning('Invalid YAML in rosdep source %s: %s', sanitize_url_for_trace(url), e)
                        raw_cache.pop(url, None)
                sspan.status = 'ok' if data is not None else ('not_found' if st == 'not_found' else 'failed')
            else:
                sspan.status = 'ok'
            if data is not None:
                sspan.detail = 'keys=%d' % len(data)
        record_fn(fetch_type, sspan.duration_s)
        if data is None:
            failed_urls.append(url)
            continue
        loaded_urls.append(url)
        tags = next((t for sfx, t in DEFAULT_ROSDEP_SOURCE_TAGS.items() if target == sfx or urlparse(url).path.endswith('/' + sfx)), None)
        if tags:
            data = {k: f for k, v in data.items() if isinstance(v, dict) and (f := {o: r for o, r in v.items() if o in tags})}
        merged = deep_merge_rosdep(merged, data)
    return merged, loaded_urls, failed_urls


def _enrich_apt_suites(
    apt_items, fresh_apt_by_suite, candidates, apt_bases, deb_fb, apt_http,
    timeout, now_iso, effective_dist, record_fn,
):
    provider_state, apt_meta = {}, {}
    for os_n, code, pkgs in apt_items:
        target = '%s:%s' % (os_n, code)
        skey = 'apt:%s:%s' % (os_n, code)
        fresh_prior, fresh_cached = fresh_apt_by_suite[(os_n, code)]
        with trace_fetch('rosdep:apt', target, dist_name=effective_dist) as aspan:
            if fresh_prior is not None:
                provider_state[skey], apt_meta[(os_n, code)] = _normalize_prior_state(fresh_prior), fresh_cached
                aspan.fetch_type = 'cache'
                aspan.status = fresh_prior.get('status') or 'ok'
                if aspan.status == 'ok':
                    matched = sum(1 for p in pkgs if fresh_cached.get(p))
                    aspan.detail = 'packages=%d/%d' % (matched, len(pkgs))
            else:
                eff, base = code, apt_bases[os_n]
                did_fetch = (base, code) not in apt_http
                st, raw = _fetch_url('%s/%s/allpackages?format=txt.gz' % (base, quote(code, safe='')), apt_http, (base, code), timeout, 'apt index')
                if st == 'not_found' and os_n == 'debian' and deb_fb and code != deb_fb:
                    eff = str(deb_fb)
                    did_fetch = did_fetch or (base, eff) not in apt_http
                    st, raw = _fetch_url('%s/%s/allpackages?format=txt.gz' % (base, quote(eff, safe='')), apt_http, (base, eff), timeout, 'apt index')
                aspan.fetch_type = 'apt' if did_fetch else 'session_cache'
                parsed_ok = False
                if st == 'ok':
                    try:
                        parsed = parse_apt_allpackages(raw, base, eff, pkgs)
                        apt_meta[(os_n, code)], provider_state[skey] = parsed, {'last_update_time': now_iso, 'status': 'ok'}
                        aspan.status = 'ok'
                        detail = 'packages=%d/%d' % (len(parsed), len(pkgs))
                        aspan.detail = (detail + ', fallback=%s' % eff) if eff != code else detail
                        parsed_ok = True
                    except (OSError, EOFError, ValueError, zlib.error) as e:
                        logger.warning('Failed parsing apt index %s:%s: %s', os_n, eff, e)
                        apt_http.pop((base, eff), None)
                elif st == 'not_found':
                    provider_state[skey] = {'last_update_time': now_iso, 'status': 'not_found'}
                    aspan.status = 'not_found'
                    aspan.detail = 'packages=0/%d' % len(pkgs)
                    parsed_ok = True
                if not parsed_ok:
                    aspan.status = 'failed'
                    fb_prior, fb_cached = _fallback_apt(candidates, os_n, code, pkgs=pkgs)
                    apt_meta[(os_n, code)] = fb_cached
                    if isinstance(fb_prior, dict):
                        provider_state[skey] = _normalize_prior_state(fb_prior)
        record_fn(aspan.fetch_type, aspan.duration_s)
    return provider_state, apt_meta


def _enrich_pip_packages(
    pip_sorted, fresh_pip_by_pkg, pip_to_fetch, candidates, pypi_base, pip_cache,
    timeout, now_iso, effective_dist, record_fn,
):
    pip_total = len(pip_sorted)
    if pip_to_fetch > 0:
        if pip_to_fetch < pip_total:
            emit_console(
                '- fetch rosdep PyPI metadata (%d of %d package%s to fetch)'
                % (pip_to_fetch, pip_total, '' if pip_total == 1 else 's')
            )
        else:
            emit_console(
                '- fetch rosdep PyPI metadata (%d package%s)'
                % (pip_to_fetch, '' if pip_to_fetch == 1 else 's')
            )

    pip_state, pip_meta = {}, {}
    pip_start = last_progress_time = time.perf_counter()
    pip_fetched = pip_since_report = pip_ok = pip_not_found = pip_failed = 0
    dist_prefix = '[%s] ' % effective_dist if effective_dist else ''

    for pkg in pip_sorted:
        skey = (pypi_base, pkg)
        fresh_prior, fresh_meta = fresh_pip_by_pkg.get(pkg, (None, None))
        was_live_fetch = False
        with trace_fetch('rosdep:pip', pkg, dist_name=effective_dist, level='sub') as pspan:
            if skey not in pip_cache and fresh_prior is not None:
                pip_state[pkg] = _normalize_prior_state(fresh_prior)
                if fresh_meta is not None:
                    pip_meta[pkg] = fresh_meta
                pspan.fetch_type = 'cache'
                pspan.status = fresh_prior.get('status') or 'ok'
            else:
                was_session_cached = skey in pip_cache
                was_live_fetch = not was_session_cached
                pspan.fetch_type = 'session_cache' if was_session_cached else 'pypi'
                qn = _PIP_SPEC_RE.split(pkg, 1)[0] or pkg
                st, raw = _fetch_url('%s/%s/json' % (pypi_base, quote(qn, safe='')), pip_cache, skey, timeout, 'PyPI')
                handled = False
                if st == 'ok':
                    try:
                        meta = raw if isinstance(raw, dict) else parse_pypi_metadata(raw, qn)
                        pip_cache[skey], pip_meta[pkg], pip_state[pkg] = ('ok', meta), meta, {'last_update_time': now_iso, 'status': 'ok'}
                        pspan.status = 'ok'
                        handled = True
                    except ValueError as e:
                        logger.warning('Failed parsing PyPI metadata %s: %s', pkg, e)
                        pip_cache.pop(skey, None)
                elif st == 'not_found':
                    pip_state[pkg] = {'last_update_time': now_iso, 'status': 'not_found'}
                    pspan.status = 'not_found'
                    handled = True
                if not handled:
                    pspan.status = 'failed'
                    fb_prior, fb_meta, fb_has_meta = _fallback_pip(candidates, pkg)
                    if fb_has_meta:
                        pip_meta[pkg] = fb_meta
                    if isinstance(fb_prior, dict) and (fb_prior.get('status') != 'ok' or fb_has_meta):
                        pip_state[pkg] = _normalize_prior_state(fb_prior)
        record_fn(pspan.fetch_type, pspan.duration_s)
        if was_live_fetch:
            pip_fetched += 1
            pip_since_report += 1
            if pspan.status == 'ok':
                pip_ok += 1
            elif pspan.status == 'not_found':
                pip_not_found += 1
            else:
                pip_failed += 1
            now_mono = time.perf_counter()
            if pip_fetched < pip_to_fetch and (
                pip_since_report >= DEFAULT_PIP_PROGRESS_STEP
                or (now_mono - last_progress_time) >= DEFAULT_PIP_PROGRESS_INTERVAL_S
            ):
                elapsed = now_mono - pip_start
                eta_part = (
                    ', ~%s remaining' % format_duration((elapsed / pip_fetched) * (pip_to_fetch - pip_fetched))
                    if elapsed > 0 else ''
                )
                emit_console(
                    '  %s[rosdep:pip] %d/%d (ok=%d, not_found=%d, failed=%d, %s%s)'
                    % (dist_prefix, pip_fetched, pip_to_fetch, pip_ok, pip_not_found, pip_failed, format_duration(elapsed), eta_part)
                )
                last_progress_time, pip_since_report = now_mono, 0

    if pip_fetched > 0:
        emit_console(
            '  %s[rosdep:pip] %d/%d (ok=%d, not_found=%d, failed=%d, %s)'
            % (dist_prefix, pip_fetched, pip_to_fetch, pip_ok, pip_not_found, pip_failed, format_duration(time.perf_counter() - pip_start))
        )
    return pip_state, pip_meta


def build_rosdep_cache(
    index, rosdep_config, distribution_file=None, previous_cache=None,
    session_cache=None, now=None, timeout=None, dist_name=None,
    extra_previous_caches=None,
):
    """Load, merge, resolve, and enrich rosdep rules for Format 3 ``rosdep_resources``."""
    cfg = dict(DEFAULT_ROSDEP_CONFIG, **(rosdep_config or {}))
    session = {} if session_cache is None else session_cache
    now_dt = _parse_utc_timestamp(now) or datetime.datetime.now(datetime.timezone.utc)
    now_iso, ttl = format_utc_timestamp(now_dt, strip_microseconds=True), int(cfg['min_update_delta'])
    base_url = index.base_url if isinstance(getattr(index, 'base_url', None), str) else None
    url_query = index.url_query if isinstance(getattr(index, 'url_query', None), str) else ''

    reporter = get_active_reporter()
    effective_dist = dist_name or (reporter.current_dist_name() if reporter is not None else None)
    phase_start = time.perf_counter()
    counts, durations = {}, {}

    def _record(fetch_type, dur_s):
        counts[fetch_type] = counts.get(fetch_type, 0) + 1
        durations[fetch_type] = durations.get(fetch_type, 0.0) + dur_s

    sources = DEFAULT_ROSDEP_SOURCES if cfg['sources'] is None else cfg['sources']
    resolved_urls = [resolve_source_url(s, base_url, url_query) for s in sources]
    limit_hdr = ', limit=%d' % int(cfg['limit']) if cfg['limit'] is not None else ''
    emit_console(
        '- fetch rosdep resources (%d source%s, platforms=%s%s)'
        % (len(sources), '' if len(sources) == 1 else 's', _format_platforms_desc(cfg['platforms']), limit_hdr)
    )

    merged, loaded_urls, failed_urls = _load_rosdep_sources(sources, resolved_urls, session, timeout, effective_dist, _record)

    rp = getattr(distribution_file, 'release_platforms', None)
    rel_plats = rp if isinstance(rp, dict) else {}
    target_plats = rel_plats if cfg['platforms'] == 'release_platforms' else cfg['platforms']
    apt_bases = {'debian': cfg['debian_base_url'].rstrip('/'), 'ubuntu': cfg['ubuntu_base_url'].rstrip('/')}
    pypi_base, deb_fb, ubu_fb = cfg['pypi_base_url'].rstrip('/'), cfg['debian_fallback_release'], cfg['ubuntu_fallback_release']
    candidates = _prepare_rosdep_candidates(
        previous_cache, extra_previous_caches, rel_plats, apt_bases, pypi_base, deb_fb, ubu_fb
    )
    fallback = _select_offline_fallback(candidates, resolved_urls) if (not loaded_urls or failed_urls) else {}
    if not loaded_urls or (failed_urls and fallback):
        if failed_urls and loaded_urls:
            logger.warning('Incomplete rosdep sources (%d failed); falling back to previous cache', len(failed_urls))
        emit_console(format_phase_summary('rosdep fetch', counts, durations, time.perf_counter() - phase_start, dist_name=effective_dist))
        return _normalize_rosdep_timestamp(fallback)

    names = sorted(merged)[:int(cfg['limit'])] if cfg['limit'] is not None else sorted(merged)
    keys_out = {
        _stringify_key(k): {
            'raw': _stringify_dict_keys(merged[k]),
            'resolved': resolve_rosdep_rule(merged[k], target_plats),
        }
        for k in names
    }
    needed_apt, needed_pip = {}, set()
    for kind, os_n, code, pkgs, _ in _iter_pkgs(keys_out, rel_plats, deb_fb, ubu_fb):
        (needed_apt.setdefault((os_n, code), set()) if kind == 'apt' else needed_pip).update(pkgs)

    apt_http, pip_cache = session.setdefault('apt_http', {}), session.setdefault('pip', {})
    apt_items = [(os_n, code, pkgs) for (os_n, code), pkgs in sorted(needed_apt.items()) if pkgs]
    fresh_apt_by_suite = {
        (os_n, code): _select_fresh_apt(candidates, os_n, code, pkgs, ttl, now_dt)
        for os_n, code, pkgs in apt_items
    }
    apt_to_fetch = sum(
        1 for os_n, code, _ in apt_items
        if fresh_apt_by_suite[(os_n, code)][0] is None
        and not _is_apt_session_cached(apt_http, apt_bases[os_n], os_n, code, deb_fb)
    )
    pip_sorted = sorted(needed_pip)
    fresh_pip_by_pkg = {
        pkg: _select_fresh_pip(candidates, pkg, ttl, now_dt)
        for pkg in pip_sorted if (pypi_base, pkg) not in pip_cache
    }
    pip_to_fetch = sum(
        1 for pkg in pip_sorted
        if (pypi_base, pkg) not in pip_cache and fresh_pip_by_pkg[pkg][0] is None
    )
    limit_note = (
        ' (limited to %d of %d)' % (len(names), len(merged))
        if cfg['limit'] is not None and len(merged) > len(names) else ''
    )
    emit_console(
        '- rosdep resolved %d key%s%s (%d apt suite%s: %d to fetch, %d cached; %d pip package%s: %d to fetch, %d cached)'
        % (
            len(names), '' if len(names) == 1 else 's', limit_note,
            len(apt_items), '' if len(apt_items) == 1 else 's', apt_to_fetch, len(apt_items) - apt_to_fetch,
            len(pip_sorted), '' if len(pip_sorted) == 1 else 's', pip_to_fetch, len(pip_sorted) - pip_to_fetch,
        )
    )

    provider_state, apt_meta = _enrich_apt_suites(
        apt_items, fresh_apt_by_suite, candidates, apt_bases, deb_fb, apt_http,
        timeout, now_iso, effective_dist, _record,
    )
    pip_state, pip_meta = _enrich_pip_packages(
        pip_sorted, fresh_pip_by_pkg, pip_to_fetch, candidates, pypi_base, pip_cache,
        timeout, now_iso, effective_dist, _record,
    )
    if pip_state:
        provider_state['pip'] = pip_state

    for kind, os_n, code, pkgs, _ in _iter_pkgs(keys_out, rel_plats, deb_fb, ubu_fb):
        src = apt_meta.get((os_n, code), {}) if kind == 'apt' else pip_meta
        for p in list(pkgs):
            if p in src and src[p]:
                pkgs[p] = copy.deepcopy(src[p])

    emit_console(format_phase_summary('rosdep fetch', counts, durations, time.perf_counter() - phase_start, dist_name=effective_dist))
    return {'last_update_time': now_iso, 'sources': loaded_urls, 'provider_state': provider_state, 'keys': keys_out}


def _normalize_rosdep_timestamp(rosdep_dict):
    dt = _parse_utc_timestamp(rosdep_dict.get('last_update_time'))
    if dt is not None:
        rosdep_dict['last_update_time'] = format_utc_timestamp(dt, strip_microseconds=True)
    return rosdep_dict


def _should_take_other_state(bst, ost, has_other_data):
    """Return True if *ost* should replace *bst* during offline rosdep cache merge."""
    o_ok = ost.get('status') == 'ok'
    if o_ok and not has_other_data:
        return False
    if not isinstance(bst, dict):
        return True
    b_ok = bst.get('status') == 'ok'
    if o_ok and not b_ok:
        return True
    if b_ok and not o_ok:
        return False
    ots = _parse_utc_timestamp(ost.get('last_update_time'))
    bts = _parse_utc_timestamp(bst.get('last_update_time'))
    return ots is not None and (bts is None or ots > bts)


def merge_rosdep_caches_offline(
    primary_rosdep,
    secondary_rosdep,
    distribution_file=None,
    primary_config=None,
    secondary_config=None,
):
    """Merge two cached ``rosdep_resources`` dicts purely offline without network queries.

    Uses the fresher cache (by ``last_update_time``) as the base for rules and
    sources, then overlays any newer per-suite apt or per-package PyPI enrichment
    from the other cache when mirror URLs are compatible.
    """
    has_primary = isinstance(primary_rosdep, dict) and bool(primary_rosdep)
    has_secondary = isinstance(secondary_rosdep, dict) and bool(secondary_rosdep)
    if not has_primary and not has_secondary:
        return {}
    if not has_secondary:
        return _normalize_rosdep_timestamp(_stringify_dict_keys(copy.deepcopy(primary_rosdep)))
    if not has_primary:
        return _normalize_rosdep_timestamp(_stringify_dict_keys(copy.deepcopy(secondary_rosdep)))

    p_ts = _parse_utc_timestamp(primary_rosdep.get('last_update_time'))
    s_ts = _parse_utc_timestamp(secondary_rosdep.get('last_update_time'))
    if s_ts is not None and (p_ts is None or s_ts > p_ts):
        base_raw, other_raw, base_cfg, other_cfg = secondary_rosdep, primary_rosdep, secondary_config, primary_config
    else:
        base_raw, other_raw, base_cfg, other_cfg = primary_rosdep, secondary_rosdep, primary_config, secondary_config

    merged = _normalize_rosdep_timestamp(_stringify_dict_keys(copy.deepcopy(base_raw)))
    other = _stringify_dict_keys(other_raw)

    base_eff = dict(DEFAULT_ROSDEP_CONFIG, **(base_cfg or {})) if isinstance(base_cfg, dict) else dict(DEFAULT_ROSDEP_CONFIG)
    other_eff = dict(DEFAULT_ROSDEP_CONFIG, **(other_cfg or {})) if isinstance(other_cfg, dict) else dict(DEFAULT_ROSDEP_CONFIG)
    deb_fb, ubu_fb = base_eff.get('debian_fallback_release'), base_eff.get('ubuntu_fallback_release')
    base_apt_bases = {k: str(base_eff.get(k + '_base_url', '')).rstrip('/') for k in ('debian', 'ubuntu')}
    other_apt_bases = {k: str(other_eff.get(k + '_base_url', '')).rstrip('/') for k in ('debian', 'ubuntu')}
    if isinstance(base_cfg, dict) and isinstance(other_cfg, dict):
        apt_compat, pip_compat = _mirror_compat(other_eff, base_apt_bases, str(base_eff.get('pypi_base_url', '')).rstrip('/'), deb_fb, ubu_fb)
    else:
        apt_compat, pip_compat = {'debian': True, 'ubuntu': True}, True

    rp = getattr(distribution_file, 'release_platforms', None)
    rel_plats = rp if isinstance(rp, dict) else {}

    def _apt_pkgs_by_suite(keys_dict):
        out = {}
        for kind, os_n, code, pkgs, _ in _iter_pkgs(keys_dict, rel_plats, deb_fb, ubu_fb):
            if kind == 'apt':
                out.setdefault((os_n, code), set()).update(pkgs)
        return out

    # If base was built with an explicit rosdep limit and other has extra keys, fill missing keys
    base_apt_pkgs = None
    if isinstance(base_cfg, dict) and base_cfg.get('limit') is not None:
        base_apt_pkgs = _apt_pkgs_by_suite(merged.get('keys'))
        merged_keys = merged.setdefault('keys', {})
        for k, v in (other.get('keys') or {}).items():
            if k not in merged_keys:
                merged_keys[k] = copy.deepcopy(v)

    other_apt, other_pip = _collect_cached_pkgs(other.get('keys'), rel_plats, deb_fb, ubu_fb, other_apt_bases)
    merged_apt_pkgs = _apt_pkgs_by_suite(merged.get('keys'))

    merged_state = merged.setdefault('provider_state', {})
    other_state = other.get('provider_state') if isinstance(other.get('provider_state'), dict) else {}

    updated_apt, replaced_apt = {}, set()
    for skey, ost in other_state.items():
        if not isinstance(skey, str) or not skey.startswith('apt:') or not isinstance(ost, dict):
            continue
        parts = skey.split(':', 2)
        if len(parts) != 3 or not apt_compat.get(parts[1], True):
            continue
        _, os_n, code = parts
        ocached = other_apt.get((os_n, code), {})
        covers_all = bool(ocached) and merged_apt_pkgs.get((os_n, code), set()) <= set(ocached)
        if _should_take_other_state(merged_state.get(skey), ost, bool(ocached)):
            if covers_all or ost.get('status') != 'ok':
                merged_state[skey] = _normalize_rosdep_timestamp(copy.deepcopy(ost))
                replaced_apt.add(skey)
            if ocached:
                updated_apt[(os_n, code)] = ocached
    if base_apt_pkgs is not None:
        for (os_n, code), mpkgs in merged_apt_pkgs.items():
            skey = 'apt:%s:%s' % (os_n, code)
            if skey not in replaced_apt and not (mpkgs <= base_apt_pkgs.get((os_n, code), set())):
                if isinstance(merged_state.get(skey), dict) and merged_state[skey].get('status') == 'ok':
                    merged_state.pop(skey, None)

    updated_pip = {}
    other_pip_state = other_state.get('pip') if isinstance(other_state.get('pip'), dict) else {}
    if pip_compat and other_pip_state:
        merged_pip_state = merged_state.setdefault('pip', {})
        for pkg, ost in other_pip_state.items():
            if isinstance(ost, dict) and _should_take_other_state(merged_pip_state.get(pkg), ost, pkg in other_pip):
                merged_pip_state[pkg] = _normalize_rosdep_timestamp(copy.deepcopy(ost))
                if pkg in other_pip:
                    updated_pip[pkg] = other_pip[pkg]

    if updated_apt or updated_pip:
        for kind, os_n, code, pkgs, _ in _iter_pkgs(merged.get('keys'), rel_plats, deb_fb, ubu_fb):
            src = updated_apt.get((os_n, code), {}) if kind == 'apt' else updated_pip
            if not src:
                continue
            for p in list(pkgs):
                if p in src and src[p]:
                    pkgs[p] = copy.deepcopy(src[p])

    return merged
