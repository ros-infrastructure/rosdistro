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
from .cache_profiler import trace_span
from .common import format_utc_timestamp, parse_iso_timestamp
from .fetch_reporter import (
    emit_console,
    format_duration,
    format_phase_summary,
    get_active_reporter,
    report_fetch,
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


def _fallback_apt(candidates, os_n, code):
    skey = 'apt:%s:%s' % (os_n, code)
    compat = [c for c in candidates if c['apt_compat'].get(os_n, True)]
    ranked = []
    for c in compat:
        prior = c['state'].get(skey)
        cached = c['apt'].get((os_n, code), {})
        if not cached and not isinstance(prior, dict):
            continue
        dt = _parse_utc_timestamp(prior.get('last_update_time')) if isinstance(prior, dict) else None
        key = (1 if dt is not None else 0, dt.timestamp() if dt is not None else float('-inf'), -c['priority'])
        ranked.append((key, prior, cached))
    if not ranked:
        return None, {}
    ranked.sort(key=lambda item: item[0], reverse=True)
    best_prior = next((dict(p) for _, p, _ in ranked if isinstance(p, dict)), None)
    merged_cached = {}
    for _, _, cached in ranked:
        for p, m in cached.items():
            if p not in merged_cached or (not merged_cached[p] and m):
                merged_cached[p] = m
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
        has_meta = pkg in c['pip']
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
        dt = _parse_utc_timestamp(c['data'].get('last_update_time') or c['data'].get('_last_update_time'))
        return (1 if dt is not None else 0, dt.timestamp() if dt is not None else float('-inf'), -c['priority'])

    return max(pool, key=_sort_key)['data']


def _format_platforms_desc(platforms):
    if isinstance(platforms, dict):
        return ','.join(sorted(str(k) for k in platforms)) or 'none'
    return str(platforms)


def build_rosdep_cache(
    index, rosdep_config, distribution_file=None, previous_cache=None,
    session_cache=None, now=None, timeout=30, dist_name=None,
    extra_previous_caches=None,
):
    """Load, merge, resolve, and enrich rosdep rules for Format 3 ``rosdep_resources``."""
    cfg = dict(DEFAULT_ROSDEP_CONFIG, **(rosdep_config or {}))
    session = {} if session_cache is None else session_cache
    now_dt = now or datetime.datetime.now(datetime.timezone.utc)
    now_dt = now_dt if now_dt.tzinfo else now_dt.replace(tzinfo=datetime.timezone.utc)
    now_iso, ttl = format_utc_timestamp(now_dt, strip_microseconds=True), int(cfg['min_update_delta'])
    base_url = index.base_url if isinstance(getattr(index, 'base_url', None), str) else None
    url_query = index.url_query if isinstance(getattr(index, 'url_query', None), str) else ''

    reporter = get_active_reporter()
    effective_dist = dist_name or (reporter.current_dist_name() if reporter is not None else None)
    phase_start = time.perf_counter()
    counts = {}
    durations = {}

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

    src_cache, merged, loaded_any = session.setdefault('sources', {}), {}, False
    for raw_source, url in zip(sources, resolved_urls):
        target = str(raw_source)
        was_session_cached = url in src_cache
        fetch_type = (
            'session_cache'
            if was_session_cached
            else ('local_file' if urlparse(url).scheme == 'file' else 'http')
        )
        with trace_span(
            'rosdep:source',
            kind='fetch',
            resource_type='rosdep:source',
            fetch_type=fetch_type,
            target=target,
            dist_name=effective_dist,
        ) as sspan:
            if not was_session_cached:
                st, raw = _fetch_url(url, session.setdefault('_raw', {}), url, timeout, 'rosdep source')
                src_cache[url] = None
                if st == 'ok':
                    try:
                        parsed = yaml.safe_load(raw.decode('utf-8', errors='replace'))
                        src_cache[url] = _stringify_dict_keys(parsed) if isinstance(parsed, dict) else {}
                    except yaml.YAMLError as e:
                        logger.warning('Invalid YAML in rosdep source %s: %s', url, e)
                if src_cache[url] is not None:
                    sspan.status = 'ok'
                    sspan.detail = 'keys=%d' % len(src_cache[url])
                else:
                    sspan.status = 'not_found' if st == 'not_found' else 'failed'
            else:
                if src_cache[url] is not None:
                    sspan.status = 'ok'
                    sspan.detail = 'keys=%d' % len(src_cache[url])
                else:
                    sspan.status = 'failed'
        report_fetch(
            'rosdep:source',
            target,
            fetch_type,
            status=sspan.status,
            duration_s=sspan.duration_s,
            dist_name=effective_dist,
            detail=sspan.detail,
            level='top',
        )
        _record(fetch_type, sspan.duration_s)
        if src_cache[url] is not None:
            merged, loaded_any = deep_merge_rosdep(merged, src_cache[url]), True

    rp = getattr(distribution_file, 'release_platforms', None)
    rel_plats = rp if isinstance(rp, dict) else {}
    target_plats = rel_plats if cfg['platforms'] == 'release_platforms' else cfg['platforms']
    apt_bases = {'debian': cfg['debian_base_url'].rstrip('/'), 'ubuntu': cfg['ubuntu_base_url'].rstrip('/')}
    pypi_base, deb_fb = cfg['pypi_base_url'].rstrip('/'), cfg['debian_fallback_release']
    candidates = _prepare_rosdep_candidates(
        previous_cache, extra_previous_caches, rel_plats, apt_bases, pypi_base, deb_fb
    )
    if not loaded_any:
        emit_console(
            format_phase_summary(
                'rosdep fetch', counts, durations, time.perf_counter() - phase_start, dist_name=effective_dist
            )
        )
        return _select_offline_fallback(candidates, resolved_urls)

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
    pip_cache, pip_state, pip_meta = session.setdefault('pip', {}), {}, {}

    apt_items = [(os_n, code, pkgs) for (os_n, code), pkgs in sorted(needed_apt.items()) if pkgs]
    apt_total = len(apt_items)
    fresh_apt_by_suite = {
        (os_n, code): _select_fresh_apt(candidates, os_n, code, pkgs, ttl, now_dt)
        for os_n, code, pkgs in apt_items
    }
    apt_to_fetch = sum(
        1 for os_n, code, pkgs in apt_items
        if fresh_apt_by_suite[(os_n, code)][0] is None
        and not _is_apt_session_cached(apt_http, apt_bases[os_n], os_n, code, deb_fb)
    )
    pip_sorted = sorted(needed_pip)
    pip_total = len(pip_sorted)
    fresh_pip_by_pkg = {
        pkg: _select_fresh_pip(candidates, pkg, ttl, now_dt)
        for pkg in pip_sorted
        if (pypi_base, pkg) not in pip_cache
    }
    pip_to_fetch = sum(
        1 for pkg in pip_sorted
        if (pypi_base, pkg) not in pip_cache
        and fresh_pip_by_pkg[pkg][0] is None
    )
    limit_note = (
        ' (limited to %d of %d)' % (len(names), len(merged))
        if cfg['limit'] is not None and len(merged) > len(names) else ''
    )
    emit_console(
        '- rosdep resolved %d key%s%s (%d apt suite%s: %d to fetch, %d cached; %d pip package%s: %d to fetch, %d cached)'
        % (
            len(names), '' if len(names) == 1 else 's', limit_note,
            apt_total, '' if apt_total == 1 else 's', apt_to_fetch, apt_total - apt_to_fetch,
            pip_total, '' if pip_total == 1 else 's', pip_to_fetch, pip_total - pip_to_fetch,
        )
    )

    for os_n, code, pkgs in apt_items:
        target = '%s:%s' % (os_n, code)
        skey = 'apt:%s:%s' % (os_n, code)
        fresh_prior, fresh_cached = fresh_apt_by_suite[(os_n, code)]
        with trace_span(
            'rosdep:apt',
            kind='fetch',
            resource_type='rosdep:apt',
            target=target,
            dist_name=effective_dist,
            deferred_label=True,
        ) as aspan:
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
                    if (base, eff) not in apt_http:
                        did_fetch = True
                    st, raw = _fetch_url('%s/%s/allpackages?format=txt.gz' % (base, quote(eff, safe='')), apt_http, (base, eff), timeout, 'apt index')
                aspan.fetch_type = 'apt' if did_fetch else 'session_cache'
                parsed_ok = False
                if st == 'ok':
                    try:
                        parsed = parse_apt_allpackages(raw, base, eff, pkgs)
                        apt_meta[(os_n, code)], provider_state[skey] = parsed, {'last_update_time': now_iso, 'status': 'ok'}
                        aspan.status = 'ok'
                        detail = 'packages=%d/%d' % (len(parsed), len(pkgs))
                        if eff != code:
                            detail += ', fallback=%s' % eff
                        aspan.detail = detail
                        parsed_ok = True
                    except (OSError, EOFError, ValueError) as e:
                        logger.warning('Failed parsing apt index %s:%s: %s', os_n, eff, e)
                elif st == 'not_found':
                    provider_state[skey] = {'last_update_time': now_iso, 'status': 'not_found'}
                    aspan.status = 'not_found'
                    aspan.detail = 'packages=0/%d' % len(pkgs)
                    parsed_ok = True
                if not parsed_ok:
                    aspan.status = 'failed'
                    fb_prior, fb_cached = _fallback_apt(candidates, os_n, code)
                    apt_meta[(os_n, code)] = fb_cached
                    if isinstance(fb_prior, dict):
                        provider_state[skey] = _normalize_prior_state(fb_prior)
        report_fetch(
            'rosdep:apt',
            target,
            aspan.fetch_type,
            status=aspan.status,
            duration_s=aspan.duration_s,
            dist_name=effective_dist,
            detail=aspan.detail,
            level='top',
        )
        _record(aspan.fetch_type, aspan.duration_s)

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

    pip_start = time.perf_counter()
    last_progress_time = pip_start
    pip_fetched = 0
    pip_since_report = 0
    pip_ok = 0
    pip_not_found = 0
    pip_failed = 0
    dist_prefix = '[%s] ' % effective_dist if effective_dist else ''

    for pkg in pip_sorted:
        skey = (pypi_base, pkg)
        fresh_prior, fresh_meta = fresh_pip_by_pkg.get(pkg, (None, None))
        was_live_fetch = False
        with trace_span(
            'rosdep:pip',
            kind='fetch',
            resource_type='rosdep:pip',
            target=pkg,
            dist_name=effective_dist,
            deferred_label=True,
        ) as pspan:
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
                        pip_cache[skey] = ('error', None)
                elif st == 'not_found':
                    pip_state[pkg] = {'last_update_time': now_iso, 'status': 'not_found'}
                    pspan.status = 'not_found'
                    handled = True
                if not handled:
                    pspan.status = 'failed'
                    fb_prior, fb_meta, fb_has_meta = _fallback_pip(candidates, pkg)
                    if fb_has_meta:
                        pip_meta[pkg] = fb_meta
                    if isinstance(fb_prior, dict):
                        pip_state[pkg] = _normalize_prior_state(fb_prior)
        report_fetch(
            'rosdep:pip',
            pkg,
            pspan.fetch_type,
            status=pspan.status,
            duration_s=pspan.duration_s,
            dist_name=effective_dist,
            level='sub',
        )
        _record(pspan.fetch_type, pspan.duration_s)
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
            if (
                pip_fetched < pip_to_fetch
                and (
                    pip_since_report >= DEFAULT_PIP_PROGRESS_STEP
                    or (now_mono - last_progress_time) >= DEFAULT_PIP_PROGRESS_INTERVAL_S
                )
            ):
                elapsed = now_mono - pip_start
                eta_part = ''
                if pip_fetched > 0 and elapsed > 0:
                    rem_s = (elapsed / pip_fetched) * (pip_to_fetch - pip_fetched)
                    eta_part = ', ~%s remaining' % format_duration(rem_s)
                emit_console(
                    '  %s[rosdep:pip] %d/%d (ok=%d, not_found=%d, failed=%d, %s%s)'
                    % (
                        dist_prefix, pip_fetched, pip_to_fetch,
                        pip_ok, pip_not_found, pip_failed,
                        format_duration(elapsed), eta_part,
                    )
                )
                last_progress_time = now_mono
                pip_since_report = 0

    if pip_fetched > 0:
        elapsed = time.perf_counter() - pip_start
        emit_console(
            '  %s[rosdep:pip] %d/%d (ok=%d, not_found=%d, failed=%d, %s)'
            % (
                dist_prefix, pip_fetched, pip_to_fetch,
                pip_ok, pip_not_found, pip_failed,
                format_duration(elapsed),
            )
        )

    if pip_state:
        provider_state['pip'] = pip_state

    for kind, os_n, code, pkgs in _iter_pkgs(keys_out, rel_plats, deb_fb):
        src = apt_meta.get((os_n, code), {}) if kind == 'apt' else pip_meta
        for p in list(pkgs):
            if p in src:
                pkgs[p] = copy.deepcopy(src[p])

    emit_console(
        format_phase_summary(
            'rosdep fetch', counts, durations, time.perf_counter() - phase_start, dist_name=effective_dist
        )
    )
    return {'last_update_time': now_iso, 'sources': resolved_urls, 'provider_state': provider_state, 'keys': keys_out}


def _normalize_rosdep_timestamp(rosdep_dict):
    if '_last_update_time' in rosdep_dict:
        legacy_ts = rosdep_dict.pop('_last_update_time')
        rosdep_dict.setdefault('last_update_time', legacy_ts)
    ts = rosdep_dict.get('last_update_time')
    if isinstance(ts, str) and parse_iso_timestamp(ts) is not None:
        rosdep_dict['last_update_time'] = format_utc_timestamp(ts, strip_microseconds=True)
    return rosdep_dict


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

    p_ts_raw = primary_rosdep.get('last_update_time') or primary_rosdep.get('_last_update_time')
    s_ts_raw = secondary_rosdep.get('last_update_time') or secondary_rosdep.get('_last_update_time')
    p_ts = _parse_utc_timestamp(p_ts_raw)
    s_ts = _parse_utc_timestamp(s_ts_raw)
    if s_ts is not None and (p_ts is None or s_ts > p_ts):
        base_raw, other_raw = secondary_rosdep, primary_rosdep
        base_cfg, other_cfg = secondary_config, primary_config
        base_ts, other_ts = s_ts, p_ts
        other_ts_raw = p_ts_raw
    else:
        base_raw, other_raw = primary_rosdep, secondary_rosdep
        base_cfg, other_cfg = primary_config, secondary_config
        base_ts, other_ts = p_ts, s_ts
        other_ts_raw = s_ts_raw

    merged = _normalize_rosdep_timestamp(_stringify_dict_keys(copy.deepcopy(base_raw)))
    other = _stringify_dict_keys(other_raw)

    base_eff = dict(DEFAULT_ROSDEP_CONFIG, **(base_cfg or {})) if isinstance(base_cfg, dict) else dict(DEFAULT_ROSDEP_CONFIG)
    other_eff = dict(DEFAULT_ROSDEP_CONFIG, **(other_cfg or {})) if isinstance(other_cfg, dict) else dict(DEFAULT_ROSDEP_CONFIG)
    deb_fb = base_eff.get('debian_fallback_release')

    if isinstance(base_cfg, dict) and isinstance(other_cfg, dict):
        apt_compat = {
            'debian': (
                str(base_eff.get('debian_base_url', '')).rstrip('/') == str(other_eff.get('debian_base_url', '')).rstrip('/')
                and base_eff.get('debian_fallback_release') == other_eff.get('debian_fallback_release')
            ),
            'ubuntu': (
                str(base_eff.get('ubuntu_base_url', '')).rstrip('/') == str(other_eff.get('ubuntu_base_url', '')).rstrip('/')
            ),
        }
        pip_compat = (
            str(base_eff.get('pypi_base_url', '')).rstrip('/') == str(other_eff.get('pypi_base_url', '')).rstrip('/')
        )
    else:
        apt_compat = {'debian': True, 'ubuntu': True}
        pip_compat = True

    rp = getattr(distribution_file, 'release_platforms', None)
    rel_plats = rp if isinstance(rp, dict) else {}

    # If base was built with an explicit rosdep limit and other has extra keys, fill missing keys
    if isinstance(base_cfg, dict) and base_cfg.get('limit') is not None:
        merged_keys = merged.setdefault('keys', {})
        for k, v in (other.get('keys') or {}).items():
            if k not in merged_keys:
                merged_keys[k] = copy.deepcopy(v)

    other_apt, other_pip = {}, {}
    for kind, os_n, code, pkgs in _iter_pkgs(other.get('keys'), rel_plats, deb_fb):
        bucket = other_apt.setdefault((os_n, code), {}) if kind == 'apt' else other_pip
        for p, m in pkgs.items():
            if isinstance(m, dict) and (p not in bucket or (not bucket[p] and m)):
                bucket[p] = copy.deepcopy(m)

    merged_state = merged.setdefault('provider_state', {})
    other_state = other.get('provider_state') if isinstance(other.get('provider_state'), dict) else {}

    updated_apt = {}
    for skey, ost in other_state.items():
        if not isinstance(skey, str) or not skey.startswith('apt:') or not isinstance(ost, dict):
            continue
        parts = skey.split(':', 2)
        if len(parts) != 3:
            continue
        _, os_n, code = parts
        if not apt_compat.get(os_n, True):
            continue
        bst = merged_state.get(skey)
        ots = _parse_utc_timestamp(ost.get('last_update_time'))
        bts = _parse_utc_timestamp(bst.get('last_update_time')) if isinstance(bst, dict) else None
        b_ok = isinstance(bst, dict) and bst.get('status') == 'ok'
        o_ok = ost.get('status') == 'ok'
        ocached = other_apt.get((os_n, code), {})
        take_other = False
        if not isinstance(bst, dict):
            take_other = True
        elif o_ok and not b_ok and ocached:
            take_other = True
        elif b_ok and not o_ok:
            take_other = False
        elif ots is not None and (bts is None or ots > bts):
            if not (o_ok and not ocached):
                take_other = True
        if take_other:
            merged_state[skey] = _normalize_prior_state(copy.deepcopy(ost))
            if ocached:
                updated_apt[(os_n, code)] = ocached

    updated_pip = {}
    other_pip_state = other_state.get('pip') if isinstance(other_state.get('pip'), dict) else {}
    if pip_compat and other_pip_state:
        merged_pip_state = merged_state.setdefault('pip', {})
        for pkg, ost in other_pip_state.items():
            if not isinstance(ost, dict):
                continue
            bst = merged_pip_state.get(pkg)
            ots = _parse_utc_timestamp(ost.get('last_update_time'))
            bts = _parse_utc_timestamp(bst.get('last_update_time')) if isinstance(bst, dict) else None
            b_ok = isinstance(bst, dict) and bst.get('status') == 'ok'
            o_ok = ost.get('status') == 'ok'
            take_other = False
            if not isinstance(bst, dict):
                take_other = True
            elif o_ok and not b_ok and pkg in other_pip:
                take_other = True
            elif b_ok and not o_ok:
                take_other = False
            elif ots is not None and (bts is None or ots > bts):
                if not (o_ok and pkg not in other_pip):
                    take_other = True
            if take_other:
                merged_pip_state[pkg] = _normalize_prior_state(copy.deepcopy(ost))
                if pkg in other_pip:
                    updated_pip[pkg] = other_pip[pkg]

    if updated_apt or updated_pip:
        for kind, os_n, code, pkgs in _iter_pkgs(merged.get('keys'), rel_plats, deb_fb):
            src = updated_apt.get((os_n, code), {}) if kind == 'apt' else updated_pip
            if not src:
                continue
            for p in list(pkgs):
                if p in src:
                    pkgs[p] = copy.deepcopy(src[p])

    if other_ts is not None and (base_ts is None or other_ts > base_ts):
        merged['last_update_time'] = other_ts_raw
        _normalize_rosdep_timestamp(merged)

    return merged
