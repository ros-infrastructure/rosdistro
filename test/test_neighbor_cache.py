import copy
import datetime
import json
from unittest.mock import patch

import pytest
import yaml

from rosdistro import compress_gzip, get_index
from rosdistro.distribution_cache import CacheConfig, DistributionCache
from rosdistro.distribution_cache_generator import (
    generate_distribution_cache,
    generate_distribution_caches,
)
from rosdistro.manifest_provider.sanitize import set_truncation_entry, truncate_doc_with_metadata

from . import path_to_url
from .helpers import (
    make_source_repo_cache,
    pkg_xml,
    validate_cache_data,
    write_index_and_distros,
)

_REL_URL = 'https://github.com/org/shared-release.git'
_SRC_URL = 'https://github.com/org/shared.git'
_REL_TAG = 'release/shared/shared_pkg/1.0.0-1'


def _shared_repo_stanza(
    release_tag='release/shared/{package}/{version}',
    release_version='1.0.0-1',
    release_url=_REL_URL,
    source_url=_SRC_URL,
    source_version='main',
    pkg_name='shared_pkg',
):
    stanza = {
        'release': {
            'packages': [pkg_name],
            'tags': {'release': release_tag},
            'url': release_url,
            'version': release_version,
        },
    }
    if source_url is not None:
        stanza['source'] = {'type': 'git', 'url': source_url, 'version': source_version}
    return stanza


def _rel_entry(pkg_name='shared_pkg', ver='1.0.0-1', readme=None, changelog=None, include_docs=True, trunc=None):
    entry = {'version': ver, 'package.xml': pkg_xml(pkg_name, ver.split('-')[0])}
    if include_docs:
        entry['README.md'] = readme
        entry['CHANGELOG.rst'] = changelog
    elif readme is not None:
        entry['README.md'] = readme
    if trunc:
        for k, v in trunc.items():
            set_truncation_entry(entry, k, v)
    return entry


def _src_cache(
    ref,
    pkg_name='shared_pkg',
    pkg_version='1.0.0',
    readme='# Shared README\nLine 2',
    changelog='1.0.0\n* init',
    stars=42,
    description='Shared repo',
    tags=None,
    last_commit_time='2026-04-01T12:00:00Z',
    contributing='# Contributing',
    root_readme='# Root README',
    launch_files=None,
    msg_files=None,
    srv_files=None,
    action_files=None,
    msg_definitions=None,
    srv_definitions=None,
    action_definitions=None,
    plugin_definitions=None,
    launch_summaries=None,
    last_update_time=None,
    include_assets=True,
    include_definitions=True,
):
    pkg = {'package.xml': pkg_xml(pkg_name, pkg_version)}
    if readme is not None:
        pkg['README.md'] = readme
    if changelog is not None:
        pkg['CHANGELOG.rst'] = changelog
    if include_assets:
        pkg.update({
            'launch_files': list(launch_files or ['launch/run.launch.py']),
            'msg_files': list(msg_files or ['msg/Foo.msg']),
            'srv_files': list(srv_files or []),
            'action_files': list(action_files or []),
        })
        if include_definitions:
            pkg.update({
                'msg_definitions': dict(msg_definitions if msg_definitions is not None else {'msg/Foo.msg': 'int32 foo'}),
                'srv_definitions': dict(srv_definitions or {}),
                'action_definitions': dict(action_definitions or {}),
                'plugin_definitions': dict(plugin_definitions or {}),
                'launch_summaries': dict(launch_summaries or {}),
            })
    meta = {}
    for k, v in (
        ('stars', stars),
        ('description', description),
        ('tags', list(tags) if tags is not None else None),
        ('last_commit_time', last_commit_time),
        ('contributing', contributing),
        ('readme', root_readme),
    ):
        if v is not None:
            meta[k] = v
    return make_source_repo_cache(
        ref=ref, packages={pkg_name: pkg}, metadata=meta, last_update_time=last_update_time,
    )


def _bare_src_cache(ref, pkg_name='shared_pkg', pkg_version='1.0.0', **kwargs):
    """Build a minimal SourceRepositoryCache with optional docs/metadata and no default assets."""
    defaults = dict(
        readme=None, changelog=None, stars=None, description=None, tags=None,
        last_commit_time=None, contributing=None, root_readme=None, include_assets=False,
    )
    defaults.update(kwargs)
    return _src_cache(ref, pkg_name=pkg_name, pkg_version=pkg_version, **defaults)


def _make_neighbor(
    dist_name,
    repos,
    config=None,
    release=None,
    source=None,
    write_dir=None,
    compressed=False,
):
    cache = DistributionCache(
        dist_name,
        distribution_file_data={'type': 'distribution', 'version': 2, 'repositories': repos},
        config=config if config is not None else CacheConfig.extended(),
    )
    for k, v in (release or {}).items():
        cache.release_resources[k] = v
    for k, v in (source or {}).items():
        cache.source_repo_resources[k] = v
    if write_dir is not None:
        raw = json.dumps(cache.get_data(version=3)).encode('utf-8')
        ext = '.json.gz' if compressed else '.json'
        (write_dir / f'{dist_name}-extended-cache{ext}').write_bytes(
            compress_gzip(raw) if compressed else raw
        )
    return cache


def _make_fake_providers(release_map=None, source_map=None):
    release_map = release_map or {}
    source_map = source_map or {}
    rel_calls, src_calls = [], []

    def fake_rel(dist_name, repo, pkg_name, filepath='package.xml'):
        tag = repo.get_release_tag(pkg_name)
        rel_calls.append((dist_name, repo.url, tag, pkg_name, filepath))
        key = (repo.type, repo.url, tag, filepath)
        if key not in release_map:
            if filepath != 'package.xml':
                return None
            raise RuntimeError(f'Missing test release resource: {key}')
        return release_map[key]

    def fake_src(repo, filepaths=None, metadata=None):
        src_calls.append((repo.name, repo.type, repo.url, repo.version))
        key = (repo.type, repo.url, repo.version)
        if key not in source_map:
            raise RuntimeError(f'Missing test source repo: {key}')
        val = source_map[key]
        return val(repo, filepaths, metadata) if callable(val) else copy.deepcopy(val)

    return fake_rel, fake_src, rel_calls, src_calls


def _run_caches(index_path, release_map=None, source_map=None, git_side_effect=None, git_return=None, **kwargs):
    fake_rel, fake_src, rel_calls, src_calls = _make_fake_providers(release_map, source_map)
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        if git_side_effect is not None:
            mock_git.return_value.command.side_effect = git_side_effect
        if git_return is not None:
            mock_git.return_value.command.return_value = git_return
        res = generate_distribution_caches(index_path, **kwargs)
    return res, rel_calls, src_calls, mock_git


def _run_single(index, dist_name, release_map=None, source_map=None, git_return=None, **kwargs):
    fake_rel, fake_src, rel_calls, src_calls = _make_fake_providers(release_map, source_map)
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]), \
         patch('rosdistro.distribution_cache.Git') as mock_git:
        if git_return is not None:
            mock_git.return_value.command.return_value = git_return
        res = generate_distribution_cache(index, dist_name, **kwargs)
    return res, rel_calls, src_calls, mock_git


def _write_v2_cache(tmp_path, dist_name, repos, pkg_name='shared_pkg'):
    v2_data = {
        'type': 'cache',
        'version': 2,
        'name': dist_name,
        'distribution_file': {'type': 'distribution', 'version': 2, 'repositories': repos},
        'release_package_xmls': {pkg_name: pkg_xml(pkg_name, '1.0.0')},
        'source_repo_package_xmls': {},
    }
    (tmp_path / f'{dist_name}-cache.yaml').write_text(yaml.safe_dump(v2_data))


# ---------------------------------------------------------------------------
# 1. Side-by-side in-memory reuse, preclean, CLI, and deep-copy isolation
# ---------------------------------------------------------------------------

def test_side_by_side_in_memory_neighbor_copy_preclean_and_cli(tmp_path, monkeypatch):
    from rosdistro.cli.rosdistro_build_cache import main

    monkeypatch.chdir(tmp_path)
    sha = 'a' * 40
    repos = {'shared_repo': _shared_repo_stanza()}
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos, 'distro_b': repos})

    rel_map = {
        ('git', _REL_URL, _REL_TAG, 'package.xml'): pkg_xml('shared_pkg', '1.0.0'),
        ('git', _REL_URL, _REL_TAG, 'README.md'): '# Shared Release README\nLine 2\n',
        # CHANGELOG.rst intentionally absent (confirmed missing)
    }
    src_map = {('git', _SRC_URL, 'main'): _src_cache(sha, tags=['ros2', 'shared'])}

    caches, rel_calls, src_calls, mock_git = _run_caches(
        index_path, rel_map, src_map, dist_names=['distro_a', 'distro_b'], preclean=False, config='extended',
    )
    assert [c[0] for c in rel_calls] == ['distro_a', 'distro_a', 'distro_a']
    assert len(src_calls) == 1
    mock_git.return_value.command.assert_not_called()

    data_a, data_b = caches['distro_a'].get_data(version=3), caches['distro_b'].get_data(version=3)
    validate_cache_data(data_a)
    validate_cache_data(data_b)

    # preclean=True fetches both distros and yields strictly identical repo content modulo last_update_time
    clean_caches, rel_calls2, src_calls2, _ = _run_caches(
        index_path, rel_map, src_map, dist_names=['distro_a', 'distro_b'], preclean=True, config='extended',
    )
    assert [c[0] for c in rel_calls2] == ['distro_a'] * 3 + ['distro_b'] * 3
    assert len(src_calls2) == 2

    b_repo = copy.deepcopy(data_b['repositories']['shared_repo'])
    clean_repo = copy.deepcopy(clean_caches['distro_b'].get_data(version=3)['repositories']['shared_repo'])
    assert 'last_update_time' in b_repo['metadata']
    b_repo['metadata'].pop('last_update_time', None)
    clean_repo['metadata'].pop('last_update_time', None)
    assert b_repo == clean_repo

    # Deep-copy isolation between distro_a and distro_b
    caches['distro_b'].source_repo_resources['shared_repo'].get_metadata('tags').append('mutated')
    assert 'mutated' not in caches['distro_a'].source_repo_resources['shared_repo'].get_metadata('tags')

    # preclean=True also disables both on-disk and explicit neighbor_caches
    neighbor = _make_neighbor(
        'distro_a', repos,
        release={'shared_pkg': _rel_entry(readme='# Neighbor README')},
        source={'shared_repo': _src_cache('b' * 40, last_update_time=datetime.datetime.now())},
        write_dir=tmp_path,
    )
    fresh_rel = {**rel_map, ('git', _REL_URL, _REL_TAG, 'README.md'): '# Fresh Remote README'}
    fresh_src = {('git', _SRC_URL, 'main'): _src_cache('c' * 40, readme='# Fresh Remote Source')}
    cache_b, r_pre, s_pre, _ = _run_single(
        get_index(path_to_url(index_path)), 'distro_b', fresh_rel, fresh_src,
        preclean=True, config='extended', neighbor_caches={'distro_a': neighbor},
    )
    assert len(r_pre) == 3 and len(s_pre) == 1
    assert cache_b.release_resources['shared_pkg']['README.md'] == '# Fresh Remote README'
    assert cache_b.source_repo_resources['shared_repo'].ref() == 'c' * 40

    # CLI without --preclean copies in-memory; with --preclean fetches both even when files exist
    (tmp_path / 'distro_a-extended-cache.json').unlink()
    fake_rel, fake_src, cli_rel, cli_src = _make_fake_providers(rel_map, src_map)
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        assert not main([index_path, 'distro_a', 'distro_b', '--extended'])
    assert [c[0] for c in cli_rel] == ['distro_a'] * 3 and len(cli_src) == 1
    assert (tmp_path / 'distro_a-extended-cache.json').exists()
    assert (tmp_path / 'distro_b-extended-cache.json').exists()

    fake_rel2, fake_src2, cli_rel2, cli_src2 = _make_fake_providers(rel_map, src_map)
    with patch('rosdistro.Distribution.default_manifest_providers', [fake_rel2]), \
         patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src2]):
        assert not main([index_path, 'distro_a', 'distro_b', '--extended', '--preclean'])
    assert [c[0] for c in cli_rel2] == ['distro_a'] * 3 + ['distro_b'] * 3 and len(cli_src2) == 2


# ---------------------------------------------------------------------------
# 2. On-disk discovery, ignore_local, corrupt neighbors, and v2 upgrades
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('compressed', [False, True])
def test_on_disk_neighbor_cache_discovery_and_preserves_ttl(tmp_path, monkeypatch, compressed):
    monkeypatch.chdir(tmp_path)
    sha = 'd' * 40
    repos = {'shared_repo': _shared_repo_stanza()}
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos, 'distro_b': repos})

    ten_min_ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
    _make_neighbor(
        'distro_a', repos,
        release={'shared_pkg': _rel_entry(readme='# On-disk README')},
        source={'shared_repo': _src_cache(sha, last_update_time=ten_min_ago)},
        write_dir=tmp_path, compressed=compressed,
    )

    caches, rel_calls, src_calls, mock_git = _run_caches(
        index_path, dist_names=['distro_b'], preclean=False, config='extended',
    )
    assert rel_calls == [] and src_calls == []
    mock_git.return_value.command.assert_not_called()
    cache_b = caches['distro_b']
    assert cache_b.release_resources['shared_pkg']['README.md'] == '# On-disk README'
    assert cache_b.release_resources['shared_pkg']['CHANGELOG.rst'] is None
    assert cache_b.source_repo_resources['shared_repo'].ref() == sha
    assert cache_b.source_repo_resources['shared_repo'].last_update_time() == ten_min_ago


def test_ignore_local_corrupt_neighbor_and_v2_upgrades(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    repos = {'shared_repo': _shared_repo_stanza()}
    index_path = write_index_and_distros(
        tmp_path, {'distro_disk': repos, 'distro_a': repos, 'distro_b': repos},
    )

    # 1. ignore_local skips disk neighbor but still reuses in-memory builds in same run
    _make_neighbor(
        'distro_disk', repos,
        release={'shared_pkg': _rel_entry(readme='# Disk Neighbor README')},
        source={'shared_repo': _src_cache('1' * 40, last_update_time=datetime.datetime.now())},
        write_dir=tmp_path,
    )
    rel_map = {
        ('git', _REL_URL, _REL_TAG, 'package.xml'): pkg_xml('shared_pkg', '1.0.0'),
        ('git', _REL_URL, _REL_TAG, 'README.md'): '# Authoritative Remote README',
    }
    src_map = {('git', _SRC_URL, 'main'): _src_cache('2' * 40)}
    caches, rel_calls, src_calls, _ = _run_caches(
        index_path, rel_map, src_map,
        dist_names=['distro_a', 'distro_b'], preclean=False, ignore_local=True, config='extended',
    )
    assert [c[0] for c in rel_calls] == ['distro_a'] * 3 and len(src_calls) == 1
    assert caches['distro_a'].release_resources['shared_pkg']['README.md'] == '# Authoritative Remote README'
    assert caches['distro_b'].release_resources['shared_pkg']['README.md'] == '# Authoritative Remote README'
    assert caches['distro_b'].source_repo_resources['shared_repo'].ref() == '2' * 40

    # 2. Corrupt neighbor skipped and Format 2 minimal neighbor supplies only package.xml
    sub2 = tmp_path / 'corrupt_v2'
    sub2.mkdir()
    monkeypatch.chdir(sub2)
    rel_only = {'shared_repo': _shared_repo_stanza(source_url=None)}
    idx2 = write_index_and_distros(sub2, {'broken_dist': rel_only, 'v2_dist': rel_only, 'target_dist': rel_only})
    (sub2 / 'broken_dist-extended-cache.json').write_text('{not valid json', encoding='utf-8')
    _write_v2_cache(sub2, 'v2_dist', rel_only)

    caches2, rel_calls2, _, _ = _run_caches(
        idx2, {('git', _REL_URL, _REL_TAG, 'README.md'): '# Remote README'},
        dist_names=['target_dist'], preclean=False,
        config={'release_package_resources': {'package.xml': True, 'README.md': True}},
    )
    assert {(c[3], c[4]) for c in rel_calls2} == {('shared_pkg', 'README.md')}
    assert '<name>shared_pkg</name>' in caches2['target_dist'].release_resources['shared_pkg']['package.xml']
    assert caches2['target_dist'].release_resources['shared_pkg']['README.md'] == '# Remote README'

    # 3. Upgrading minimal v2 local cache copies missing extended resources from neighbor
    sub3 = tmp_path / 'upgrade_v2'
    sub3.mkdir()
    monkeypatch.chdir(sub3)
    sha = '5' * 40
    idx3 = write_index_and_distros(sub3, {'distro_a': repos, 'distro_b': repos})
    _write_v2_cache(sub3, 'distro_b', repos)
    _make_neighbor(
        'distro_a', repos,
        release={'shared_pkg': _rel_entry(readme='# Extended Neighbor README', changelog='Extended Neighbor Changelog')},
        source={'shared_repo': _src_cache(sha, last_update_time=datetime.datetime.now() - datetime.timedelta(minutes=5))},
        write_dir=sub3,
    )
    caches3, rel_calls3, src_calls3, _ = _run_caches(
        idx3, dist_names=['distro_b'], preclean=False, config='extended',
    )
    assert rel_calls3 == [] and src_calls3 == []
    assert caches3['distro_b'].release_resources['shared_pkg']['README.md'] == '# Extended Neighbor README'
    assert caches3['distro_b'].release_resources['shared_pkg']['CHANGELOG.rst'] == 'Extended Neighbor Changelog'
    assert caches3['distro_b'].source_repo_resources['shared_repo'].ref() == sha


# ---------------------------------------------------------------------------
# 3. Release strict rejections and max_lines truncation projection
# ---------------------------------------------------------------------------

def test_release_strict_rejections_and_max_lines_projection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    long_readme = '\n'.join(f'Line {i}' for i in range(1, 121))

    # 1. Different tag/version/url and upsized max_lines (50 -> 100) rejected
    repos_a = {
        'tag_diff_repo': _shared_repo_stanza(pkg_name='pkg_tag', release_tag='release/distro_a/{package}/{version}', source_url=None),
        'ver_diff_repo': _shared_repo_stanza(pkg_name='pkg_ver', release_version='1.0.0-1', source_url=None),
        'url_diff_repo': _shared_repo_stanza(pkg_name='pkg_url', release_url='https://github.com/org/a-release.git', source_url=None),
        'same_repo': _shared_repo_stanza(pkg_name='pkg_same', source_url=None),
    }
    repos_b = {
        'tag_diff_repo': _shared_repo_stanza(pkg_name='pkg_tag', release_tag='release/distro_b/{package}/{version}', source_url=None),
        'ver_diff_repo': _shared_repo_stanza(pkg_name='pkg_ver', release_version='1.0.1-1', source_url=None),
        'url_diff_repo': _shared_repo_stanza(pkg_name='pkg_url', release_url='https://github.com/org/b-release.git', source_url=None),
        'same_repo': _shared_repo_stanza(pkg_name='pkg_same', source_url=None),
    }
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos_a, 'distro_b': repos_b})
    readme_50, trunc_50 = truncate_doc_with_metadata(long_readme, 50)
    _make_neighbor(
        'distro_a', repos_a,
        config=CacheConfig({'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 50}, 'CHANGELOG.rst': True}}),
        release={
            p: _rel_entry(p, '1.0.0-1', readme=readme_50, changelog='neighbor changelog', trunc={'README.md': trunc_50})
            for p in ('pkg_tag', 'pkg_ver', 'pkg_url', 'pkg_same')
        },
        write_dir=tmp_path,
    )
    rel_map = {
        ('git', _REL_URL, 'release/distro_b/pkg_tag/1.0.0-1', 'package.xml'): pkg_xml('pkg_tag', '1.0.0'),
        ('git', _REL_URL, 'release/distro_b/pkg_tag/1.0.0-1', 'README.md'): '# distro_b tag README',
        ('git', _REL_URL, 'release/shared/pkg_ver/1.0.1-1', 'package.xml'): pkg_xml('pkg_ver', '1.0.1'),
        ('git', _REL_URL, 'release/shared/pkg_ver/1.0.1-1', 'README.md'): '# distro_b ver README',
        ('git', 'https://github.com/org/b-release.git', 'release/shared/pkg_url/1.0.0-1', 'package.xml'): pkg_xml('pkg_url', '1.0.0'),
        ('git', 'https://github.com/org/b-release.git', 'release/shared/pkg_url/1.0.0-1', 'README.md'): '# distro_b url README',
        ('git', _REL_URL, 'release/shared/pkg_same/1.0.0-1', 'README.md'): long_readme,
    }
    caches, rel_calls, _, _ = _run_caches(
        index_path, rel_map, dist_names=['distro_b'], preclean=False,
        config=CacheConfig({'release_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 100}, 'CHANGELOG.rst': True}}),
    )
    called = {(c[3], c[4]) for c in rel_calls}
    for p in ('pkg_tag', 'pkg_ver', 'pkg_url'):
        assert {(p, 'package.xml'), (p, 'README.md'), (p, 'CHANGELOG.rst')} <= called
    assert ('pkg_same', 'package.xml') not in called and ('pkg_same', 'CHANGELOG.rst') not in called
    assert ('pkg_same', 'README.md') in called
    pkg_same = caches['distro_b'].release_resources['pkg_same']
    assert 'Truncated content' not in pkg_same['README.md']
    assert len(pkg_same['README.md'].splitlines()) == 100
    assert pkg_same['_truncation'] == {'README.md': {'kept_lines': 100, 'total_lines': 120}}

    # 2. Unversioned or corrupt package.xml neighbor entries strictly rejected
    bad_repos = {
        'repo_unversioned': _shared_repo_stanza(pkg_name='pkg_unver', source_url=None),
        'repo_corrupt': _shared_repo_stanza(pkg_name='pkg_corrupt', source_url=None),
    }
    idx_bad = write_index_and_distros(tmp_path / 'bad', {'distro_a': bad_repos, 'distro_b': bad_repos})
    bad_neighbor = _make_neighbor('distro_a', bad_repos, release={
        'pkg_unver': {'package.xml': pkg_xml('pkg_unver', '1.0.0'), 'README.md': '# Unversioned README'},
        'pkg_corrupt': {'version': '1.0.0-1', 'package.xml': pkg_xml('pkg_corrupt', '9.9.9'), 'README.md': '# Corrupt'},
    })
    bad_rel_map = {
        ('git', _REL_URL, 'release/shared/pkg_unver/1.0.0-1', 'package.xml'): pkg_xml('pkg_unver', '1.0.0'),
        ('git', _REL_URL, 'release/shared/pkg_unver/1.0.0-1', 'README.md'): '# Authoritative unver README',
        ('git', _REL_URL, 'release/shared/pkg_corrupt/1.0.0-1', 'package.xml'): pkg_xml('pkg_corrupt', '1.0.0'),
    }
    cache_bad, bad_calls, _, _ = _run_single(
        get_index(path_to_url(idx_bad)), 'distro_b', bad_rel_map,
        preclean=False, ignore_local=True,
        config={'release_package_resources': {'package.xml': True, 'README.md': True}},
        neighbor_caches={'distro_a': bad_neighbor},
    )
    bad_called = {(c[3], c[4]) for c in bad_calls}
    assert {('pkg_unver', 'package.xml'), ('pkg_unver', 'README.md'), ('pkg_corrupt', 'package.xml')} <= bad_called
    assert cache_bad.release_resources['pkg_unver']['README.md'] == '# Authoritative unver README'
    assert '<version>1.0.0</version>' in cache_bad.release_resources['pkg_corrupt']['package.xml']

    # 3. Smaller target max_lines (100 -> 50) projects locally preserving total_lines=120
    sub_down = tmp_path / 'down'
    sub_down.mkdir()
    monkeypatch.chdir(sub_down)
    rel_only = {'shared_repo': _shared_repo_stanza(source_url=None)}
    idx_down = write_index_and_distros(sub_down, {'distro_a': rel_only, 'distro_b': rel_only})
    trunc_100, meta_100 = truncate_doc_with_metadata(long_readme, 100)
    _make_neighbor(
        'distro_a', rel_only,
        config=CacheConfig({'release_package_resources': {'README.md': {'max_lines': 100}}}),
        release={'shared_pkg': _rel_entry(readme=trunc_100, include_docs=False, trunc={'README.md': meta_100})},
        write_dir=sub_down,
    )
    caches_down, down_calls, _, _ = _run_caches(
        idx_down, {('git', _REL_URL, _REL_TAG, 'README.md'): long_readme},
        dist_names=['distro_b'], preclean=False,
        config={'release_package_resources': {'README.md': {'max_lines': 50}}},
    )
    assert down_calls == []
    proj = caches_down['distro_b'].release_resources['shared_pkg']
    assert 'Truncated content' not in proj['README.md']
    assert proj['README.md'].splitlines() == [f'Line {i}' for i in range(1, 51)]
    assert proj['_truncation'] == {'README.md': {'kept_lines': 50, 'total_lines': 120}}

    # 4. Untruncated neighbor (max_lines=None) truncates identically for release and source
    sub_none = tmp_path / 'none_trunc'
    sub_none.mkdir()
    monkeypatch.chdir(sub_none)
    short_doc = '\n'.join(f'Line {i}' for i in range(1, 15))
    both_repos = {'shared_repo': _shared_repo_stanza()}
    idx_none = write_index_and_distros(sub_none, {'distro_a': both_repos, 'distro_b': both_repos})
    _make_neighbor(
        'distro_a', both_repos,
        config=CacheConfig({
            'release_package_resources': {'README.md': {'enabled': True, 'max_lines': None}},
            'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': None}},
        }),
        release={'shared_pkg': _rel_entry(readme=short_doc, include_docs=False)},
        source={'shared_repo': _bare_src_cache('e' * 40, readme=short_doc, last_update_time=datetime.datetime.now())},
        write_dir=sub_none,
    )
    caches_none, r_none, s_none, _ = _run_caches(
        idx_none, dist_names=['distro_b'], preclean=False,
        config=CacheConfig({
            'release_package_resources': {'README.md': {'enabled': True, 'max_lines': 5}},
            'source_package_resources': {'package.xml': True, 'README.md': {'enabled': True, 'max_lines': 5}},
        }),
    )
    assert r_none == [] and s_none == []
    expected = truncate_doc_with_metadata(short_doc, 5)[0]
    assert caches_none['distro_b'].release_resources['shared_pkg']['README.md'] == expected
    assert caches_none['distro_b'].release_resources['shared_pkg']['_truncation'] == {'README.md': {'kept_lines': 5, 'total_lines': 14}}
    assert caches_none['distro_b'].source_repo_resources['shared_repo'].get_package_resources('shared_pkg')['README.md'] == expected
    assert caches_none['distro_b'].source_repo_resources['shared_repo'].get_resource_truncation('shared_pkg', 'README.md') == {
        'kept_lines': 5, 'total_lines': 14,
    }


# ---------------------------------------------------------------------------
# 4. Git verification, pinned hashes, branches, known_remote_refs, and TTL
# ---------------------------------------------------------------------------

def test_git_neighbor_ls_remote_pinned_branch_known_refs_and_ttl(tmp_path, monkeypatch):
    old_sha, new_sha = 'a' * 40, 'f' * 40
    expired = datetime.datetime.now() - datetime.timedelta(hours=3)

    # 1. Expired git neighbors: unchanged verified via ls-remote & TTL refreshed; moved refetched
    sub1 = tmp_path / 'exp'
    sub1.mkdir()
    monkeypatch.chdir(sub1)
    repos1 = {
        'unchanged_repo': _shared_repo_stanza(pkg_name='pkg_unchanged', source_url='https://github.com/org/unchanged.git'),
        'moved_repo': _shared_repo_stanza(pkg_name='pkg_moved', source_url='https://github.com/org/moved.git'),
    }
    idx1 = write_index_and_distros(sub1, {'distro_a': repos1, 'distro_b': repos1})
    _make_neighbor(
        'distro_a', repos1,
        release={p: _rel_entry(p) for p in ('pkg_unchanged', 'pkg_moved')},
        source={
            'unchanged_repo': _src_cache(old_sha, pkg_name='pkg_unchanged', last_update_time=expired),
            'moved_repo': _src_cache(old_sha, pkg_name='pkg_moved', last_update_time=expired),
        },
        write_dir=sub1,
    )

    def _ls_remote(*args, **kwargs):
        if args == ('ls-remote', 'https://github.com/org/unchanged.git', 'main'):
            return {'returncode': 0, 'output': f'{old_sha}\trefs/heads/main'}
        if args == ('ls-remote', 'https://github.com/org/moved.git', 'main'):
            return {'returncode': 0, 'output': f'{new_sha}\trefs/heads/main'}
        raise AssertionError(f'Unexpected git command: {args}')

    c1, r1, s1, _ = _run_caches(
        idx1, source_map={('git', 'https://github.com/org/moved.git', 'main'): _src_cache(new_sha, pkg_name='pkg_moved', readme='# Updated!')},
        git_side_effect=_ls_remote, dist_names=['distro_b'], preclean=False, config='extended',
    )
    assert r1 == [] and [c[0] for c in s1] == ['moved_repo']
    unch = c1['distro_b'].source_repo_resources['unchanged_repo']
    assert unch.ref() == old_sha
    assert (datetime.datetime.now(datetime.timezone.utc) - unch.last_update_time()).total_seconds() < 60
    assert c1['distro_b'].source_repo_resources['moved_repo'].ref() == new_sha
    assert c1['distro_b'].source_repo_resources['moved_repo'].get_package_resources('pkg_moved')['README.md'] == '# Updated!'

    # 2. Pinned 40-char commit hash copies from expired branch neighbor without network or ls-remote
    sub2 = tmp_path / 'pinned'
    sub2.mkdir()
    monkeypatch.chdir(sub2)
    pinned_sha = '1234567890abcdef' * 2 + '12345678'
    ra2 = {'repo_a': _shared_repo_stanza(source_version='main')}
    rb2 = {'repo_b_renamed': _shared_repo_stanza(source_version=pinned_sha)}
    idx2 = write_index_and_distros(sub2, {'distro_a': ra2, 'distro_b': rb2})
    _make_neighbor(
        'distro_a', ra2,
        release={'shared_pkg': _rel_entry()},
        source={'repo_a': _src_cache(pinned_sha, last_update_time=datetime.datetime.now() - datetime.timedelta(days=30))},
        write_dir=sub2,
    )
    c2, r2, s2, git2 = _run_caches(idx2, dist_names=['distro_b'], preclean=False, config='extended')
    assert r2 == [] and s2 == []
    git2.return_value.command.assert_not_called()
    assert c2['distro_b'].source_repo_resources['repo_b_renamed'].ref() == pinned_sha
    assert c2['distro_b'].distribution_file.source_packages['shared_pkg'].repository_name == 'repo_b_renamed'

    # 3. Different branch not copied unless ls-remote proves commit hash matches
    sub3 = tmp_path / 'branch'
    sub3.mkdir()
    monkeypatch.chdir(sub3)
    sha_a, sha_b = 'a' * 40, 'b' * 40
    ra3 = {'shared_repo': _shared_repo_stanza(source_version='humble')}
    rb3 = {'shared_repo': _shared_repo_stanza(source_version='jazzy')}
    idx3 = write_index_and_distros(sub3, {'distro_a': ra3, 'distro_b': rb3})
    _make_neighbor(
        'distro_a', ra3,
        release={'shared_pkg': _rel_entry()},
        source={'shared_repo': _src_cache(sha_a, readme='# Humble branch', last_update_time=datetime.datetime.now())},
        write_dir=sub3,
    )
    c3a, _, s3a, git3a = _run_caches(
        idx3, source_map={('git', _SRC_URL, 'jazzy'): _src_cache(sha_b, readme='# Jazzy branch')},
        dist_names=['distro_b'], preclean=False, config='extended',
    )
    assert len(s3a) == 1
    git3a.return_value.command.assert_not_called()
    assert c3a['distro_b'].source_repo_resources['shared_repo'].ref() == sha_b

    _make_neighbor(
        'distro_b', rb3,
        release={'shared_pkg': _rel_entry()},
        source={'shared_repo': _src_cache('0' * 40, last_update_time=expired)},
        write_dir=sub3,
    )
    c3b, _, s3b, git3b = _run_caches(
        idx3, git_return={'returncode': 0, 'output': f'{sha_a}\trefs/heads/jazzy'},
        dist_names=['distro_b'], preclean=False, config='extended',
    )
    git3b.return_value.command.assert_called_once_with('ls-remote', _SRC_URL, 'jazzy')
    assert s3b == [] and c3b['distro_b'].source_repo_resources['shared_repo'].ref() == sha_a

    # 4. known_remote_refs blocks copying a stale TTL-fresh neighbor AND avoids duplicate ls-remote across distros
    sub4 = tmp_path / 'known_refs'
    sub4.mkdir()
    monkeypatch.chdir(sub4)
    repos4 = {'shared_repo': _shared_repo_stanza()}
    idx4 = write_index_and_distros(sub4, {'distro_a': repos4, 'distro_b': repos4})
    _make_neighbor(
        'distro_a', repos4,
        release={'shared_pkg': _rel_entry()},
        source={'shared_repo': _src_cache(old_sha, last_update_time=datetime.datetime.now() - datetime.timedelta(minutes=5))},
        write_dir=sub4,
    )
    _make_neighbor(
        'distro_b', repos4,
        release={'shared_pkg': _rel_entry()},
        source={'shared_repo': _src_cache(old_sha, last_update_time=expired)},
        write_dir=sub4,
    )
    c4, _, s4, _ = _run_caches(
        idx4, source_map={('git', _SRC_URL, 'main'): _src_cache(new_sha, readme='# New Commit Content')},
        git_return={'returncode': 0, 'output': f'{new_sha}\trefs/heads/main'},
        dist_names=['distro_b'], preclean=False, config='extended',
    )
    assert len(s4) == 1
    assert c4['distro_b'].source_repo_resources['shared_repo'].ref() == new_sha
    assert c4['distro_b'].source_repo_resources['shared_repo'].get_package_resources('shared_pkg')['README.md'] == '# New Commit Content'

    # Both distros expired -> single ls-remote & single crawl shared across distro_a and distro_b
    for d in ('distro_a', 'distro_b'):
        _make_neighbor(
            d, repos4,
            release={'shared_pkg': _rel_entry()},
            source={'shared_repo': _src_cache(old_sha, last_update_time=expired)},
            write_dir=sub4,
        )
    c4b, _, s4b, git4b = _run_caches(
        idx4, source_map={('git', _SRC_URL, 'main'): _src_cache(new_sha, readme='# New Content')},
        git_return={'returncode': 0, 'output': f'{new_sha}\trefs/heads/main'},
        dist_names=['distro_a', 'distro_b'], preclean=False, config='extended',
    )
    git4b.return_value.command.assert_called_once_with('ls-remote', _SRC_URL, 'main')
    assert len(s4b) == 1
    assert c4b['distro_a'].source_repo_resources['shared_repo'].ref() == new_sha
    assert c4b['distro_b'].source_repo_resources['shared_repo'].ref() == new_sha

    # 5. Prefers fresh neighbor over expired neighbor regardless of order; min_update_delta=0 forces ls-remote
    sub5 = tmp_path / 'ttl_order'
    sub5.mkdir()
    monkeypatch.chdir(sub5)
    idx5 = write_index_and_distros(sub5, {'old_dist': repos4, 'fresh_dist': repos4, 'target_dist': repos4})
    index5 = get_index(path_to_url(idx5))
    old_n = _make_neighbor(
        'old_dist', repos4, release={'shared_pkg': _rel_entry()},
        source={'shared_repo': _src_cache('1' * 40, last_update_time=datetime.datetime.now() - datetime.timedelta(hours=5))},
    )
    fresh_n = _make_neighbor(
        'fresh_dist', repos4, release={'shared_pkg': _rel_entry()},
        source={'shared_repo': _src_cache('2' * 40, last_update_time=datetime.datetime.now() - datetime.timedelta(minutes=5))},
    )
    c5, r5, s5, git5 = _run_single(
        index5, 'target_dist', preclean=False, ignore_local=True, config='extended',
        neighbor_caches={'fresh_dist': fresh_n, 'old_dist': old_n},
    )
    assert r5 == [] and s5 == []
    git5.return_value.command.assert_not_called()
    assert c5.source_repo_resources['shared_repo'].ref() == '2' * 40

    cfg_zero = CacheConfig.extended().to_dict()
    cfg_zero['min_update_delta'] = 0
    c5z, r5z, s5z, git5z = _run_single(
        index5, 'target_dist',
        git_return={'returncode': 0, 'output': '%s\trefs/heads/main' % ('2' * 40)},
        preclean=False, ignore_local=True, config=cfg_zero,
        neighbor_caches={'fresh_dist': fresh_n},
    )
    git5z.return_value.command.assert_called_once_with('ls-remote', _SRC_URL, 'main')
    assert r5z == [] and s5z == [] and c5z.source_repo_resources['shared_repo'].ref() == '2' * 40


# ---------------------------------------------------------------------------
# 5. Source config projection, max_lines, doc fallback, tar, and definitions
# ---------------------------------------------------------------------------

def test_source_config_projection_max_lines_tar_doc_and_definitions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sha = 'c' * 40
    repos = {'shared_repo': _shared_repo_stanza()}
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos, 'distro_b': repos})
    index = get_index(path_to_url(index_path))

    # 1. Superset neighbor projected to subset target; subset & incomplete neighbors rejected by extended target
    ext_n = _make_neighbor(
        'distro_a', repos,
        release={'shared_pkg': _rel_entry(readme='# Release README', changelog='Release Changelog')},
        source={'shared_repo': _src_cache(sha, tags=['ros2'], last_update_time=datetime.datetime.now())},
    )
    subset_cfg = CacheConfig({
        'release_package_resources': {'package.xml': True},
        'source_package_resources': {'package.xml': True, 'README.md': True},
        'source_repo_metadata': {'stars': True},
    })
    cache_sub, r_sub, s_sub, _ = _run_single(
        index, 'distro_b', preclean=False, ignore_local=True, config=subset_cfg, neighbor_caches={'distro_a': ext_n},
    )
    assert r_sub == [] and s_sub == []
    assert set(cache_sub.release_resources['shared_pkg'].keys()) == {'version', 'package.xml'}
    src_b = cache_sub.source_repo_resources['shared_repo']
    assert src_b.get_metadata('stars') == 42 and src_b.get_metadata('description') is None
    for stripped in ('_description', '_tags', '_contributing', '_readme'):
        assert stripped not in src_b._data
    assert set(src_b.get_package_resources('shared_pkg').keys()) == {'package_path', 'package.xml', 'README.md'}

    refetch_src = {('git', _SRC_URL, 'main'): _src_cache(sha, readme='# Re-crawled extended')}
    refetch_rel = {('git', _REL_URL, _REL_TAG, 'README.md'): '# Re-fetched release README'}
    cache_ext, r_ext, s_ext, _ = _run_single(
        index, 'distro_b', refetch_rel, refetch_src,
        preclean=False, ignore_local=True, config='extended', neighbor_caches={'distro_a': cache_sub},
    )
    assert {(c[3], c[4]) for c in r_ext} == {('shared_pkg', 'README.md'), ('shared_pkg', 'CHANGELOG.rst')}
    assert len(s_ext) == 1
    assert cache_ext.source_repo_resources['shared_repo'].get_package_resources('shared_pkg')['README.md'] == '# Re-crawled extended'

    # Incomplete neighbor (missing assets despite claiming extended config) rejected
    incomp_n = _make_neighbor(
        'distro_a', repos,
        release={'shared_pkg': copy.deepcopy(ext_n.release_resources['shared_pkg'])},
        source={'shared_repo': _src_cache(sha, include_assets=False, last_update_time=datetime.datetime.now())},
    )
    _, _, s_inc, _ = _run_single(
        index, 'distro_b', source_map=refetch_src,
        preclean=False, ignore_local=True, config='extended', neighbor_caches={'distro_a': incomp_n},
    )
    assert len(s_inc) == 1

    # 2. Source package README max_lines: upsize (50->100, 100->None) rejected; downsize (100->50) projected
    long_readme = '\n'.join(f'Line {i}' for i in range(1, 121))
    pkg_src_map = {('git', _SRC_URL, 'main'): _bare_src_cache(sha, readme=long_readme)}
    for n_max, t_max, expect_calls in ((50, 100, 1), (100, None, 1), (100, 50, 0)):
        t_text, t_meta = truncate_doc_with_metadata(long_readme, n_max)
        rc = _bare_src_cache(sha, readme=t_text, last_update_time=datetime.datetime.now())
        rc.set_resource_truncation('shared_pkg', 'README.md', t_meta)
        n = _make_neighbor(
            'distro_a', repos,
            config=CacheConfig({'source_package_resources': {'package.xml': True, 'README.md': {'max_lines': n_max}}}),
            release={'shared_pkg': _rel_entry(include_docs=False)},
            source={'shared_repo': rc},
        )
        cb, _, sc, _ = _run_single(
            index, 'distro_b', source_map=pkg_src_map, preclean=False, ignore_local=True,
            config=CacheConfig({'source_package_resources': {'package.xml': True, 'README.md': {'max_lines': t_max}}}),
            neighbor_caches={'distro_a': n},
        )
        assert len(sc) == expect_calls
        got_rc = cb.source_repo_resources['shared_repo']
        assert got_rc.get_package_resources('shared_pkg')['README.md'] == truncate_doc_with_metadata(long_readme, t_max)[0]
        if expect_calls == 0:
            assert got_rc.get_resource_truncation('shared_pkg', 'README.md') == {'kept_lines': 50, 'total_lines': 120}

    # 3. Source metadata max_lines: downsize (100->50) projects preserving total_lines; upsize (100->150/None, 50->100) rejected
    long_root = '\n'.join(f'Readme {i}' for i in range(1, 186))
    long_contrib = '\n'.join(f'Contrib {i}' for i in range(1, 161))
    t_r, m_r = truncate_doc_with_metadata(long_root, 100)
    t_c, m_c = truncate_doc_with_metadata(long_contrib, 100)
    meta_rc = _bare_src_cache(sha, root_readme=t_r, contributing=t_c, last_update_time=datetime.datetime.now())
    meta_rc.set_metadata_truncation('readme', m_r)
    meta_rc.set_metadata_truncation('contributing', m_c)
    meta_n = _make_neighbor(
        'distro_a', repos,
        config=CacheConfig({
            'source_package_resources': {'package.xml': True},
            'source_repo_metadata': {
                'readme': {'enabled': True, 'max_lines': 100},
                'contributing': {'enabled': True, 'max_lines': 100},
            },
        }),
        release={'shared_pkg': _rel_entry(include_docs=False)},
        source={'shared_repo': meta_rc},
    )
    meta_src_map = {('git', _SRC_URL, 'main'): _bare_src_cache(sha, root_readme=long_root, contributing=long_contrib)}
    for t_max, expect_calls in ((50, 0), (150, 1), (None, 1)):
        cb, _, sc, _ = _run_single(
            index, 'distro_b', source_map=meta_src_map, preclean=False, ignore_local=True,
            config={
                'source_package_resources': {'package.xml': True},
                'source_repo_metadata': {
                    'readme': {'enabled': True, 'max_lines': t_max},
                    'contributing': {'enabled': True, 'max_lines': t_max},
                },
            },
            neighbor_caches={'distro_a': meta_n},
        )
        assert len(sc) == expect_calls
        rc_out = cb.source_repo_resources['shared_repo']
        if t_max == 50:
            assert rc_out.get_metadata('readme').splitlines() == [f'Readme {i}' for i in range(1, 51)]
            assert rc_out.get_metadata('contributing').splitlines() == [f'Contrib {i}' for i in range(1, 51)]
            assert rc_out.get_metadata_truncation('readme') == {'kept_lines': 50, 'total_lines': 185}
            assert rc_out.get_metadata_truncation('contributing') == {'kept_lines': 50, 'total_lines': 160}
        else:
            assert len(rc_out.get_metadata('readme').splitlines()) == (150 if t_max else 185)

    # 4. Interface definitions (*_definitions) copy isolation and completeness check
    defs_n = _make_neighbor(
        'distro_a', repos,
        release={'shared_pkg': _rel_entry(readme='# R')},
        source={'shared_repo': _src_cache(
            sha,
            msg_files=['msg/Scan.msg'], msg_definitions={'msg/Scan.msg': '# meters\nfloat32 range_min'},
            srv_files=['srv/Ping.srv'], srv_definitions={'srv/Ping.srv': '---\nbool ok'},
            action_files=['action/Go.action'], action_definitions={'action/Go.action': 'int32 x\n---\nbool ok\n---\nfloat32 pct'},
            last_update_time=datetime.datetime.now(),
        )},
    )
    cb_def, r_def, s_def, _ = _run_single(
        index, 'distro_b', preclean=False, ignore_local=True, config='extended', neighbor_caches={'distro_a': defs_n},
    )
    assert r_def == [] and s_def == []
    got_pkg = cb_def.source_repo_resources['shared_repo'].get_package_resources('shared_pkg')
    assert got_pkg['msg_definitions'] == {'msg/Scan.msg': '# meters\nfloat32 range_min'}
    assert got_pkg['srv_definitions'] == {'srv/Ping.srv': '---\nbool ok'}
    assert got_pkg['action_definitions'] == {'action/Go.action': 'int32 x\n---\nbool ok\n---\nfloat32 pct'}
    got_pkg['msg_definitions']['msg/Mutated.msg'] = 'int32 m'
    assert 'msg/Mutated.msg' not in defs_n.source_repo_resources['shared_repo'].get_package_resources('shared_pkg')['msg_definitions']

    no_defs_n = copy.deepcopy(defs_n)
    no_defs_n.source_repo_resources['shared_repo'] = _src_cache(
        sha, include_assets=True, include_definitions=False, last_update_time=datetime.datetime.now(),
    )
    cb_def2, _, s_def2, _ = _run_single(
        index, 'distro_b',
        source_map={('git', _SRC_URL, 'main'): _src_cache(sha, msg_definitions={'msg/Foo.msg': 'int32 refetched'})},
        preclean=False, ignore_local=True, config='extended', neighbor_caches={'distro_a': no_defs_n},
    )
    assert len(s_def2) == 1
    assert cb_def2.source_repo_resources['shared_repo'].get_package_resources('shared_pkg')['msg_definitions'] == {'msg/Foo.msg': 'int32 refetched'}

    # 5. Doc-only fallback and renamed repo cross-copy
    sub_doc = tmp_path / 'doc_cross'
    sub_doc.mkdir()
    monkeypatch.chdir(sub_doc)
    doc_url = 'https://github.com/org/doc_repo.git'
    idx_doc = write_index_and_distros(sub_doc, {
        'distro_a': {'doc_only_name': {'doc': {'type': 'git', 'url': doc_url, 'version': 'main'}}},
        'distro_b': {'src_renamed': {'source': {'type': 'git', 'url': doc_url, 'version': 'main'}}},
    })
    c_doc, _, s_doc, _ = _run_caches(
        idx_doc, source_map={('git', doc_url, 'main'): _src_cache('e' * 40, pkg_name='doc_pkg')},
        dist_names=['distro_a', 'distro_b'], preclean=False, config='extended',
    )
    assert len(s_doc) == 1
    assert c_doc['distro_b'].source_repo_resources['src_renamed'].ref() == 'e' * 40
    assert c_doc['distro_b'].distribution_file.source_packages['doc_pkg'].repository_name == 'src_renamed'

    # 6. Tar source repo copied when fresh and refetched (without git) when expired
    tar_url = 'https://example.com/archive/my_pkg-1.0.tar.gz'
    tar_repos = {'tar_repo': {'source': {'type': 'tar', 'url': tar_url}}}
    idx_tar = write_index_and_distros(tmp_path / 'tar', {'distro_a': tar_repos, 'distro_b': tar_repos})
    tar_index = get_index(path_to_url(idx_tar))
    tar_cfg = CacheConfig({'source_package_resources': {'package.xml': True}})
    fresh_tar = _make_neighbor(
        'distro_a', tar_repos, config=tar_cfg,
        source={'tar_repo': _bare_src_cache(None, pkg_name='tar_pkg', last_update_time=datetime.datetime.now() - datetime.timedelta(minutes=5))},
    )
    c_tar, _, s_tar, git_tar = _run_single(
        tar_index, 'distro_b', preclean=False, ignore_local=True, config=tar_cfg, neighbor_caches={'distro_a': fresh_tar},
    )
    assert s_tar == [] and 'tar_pkg' in c_tar.source_repo_resources['tar_repo']
    git_tar.return_value.command.assert_not_called()

    exp_tar = copy.deepcopy(fresh_tar)
    exp_tar.source_repo_resources['tar_repo'].set_last_update_time(datetime.datetime.now() - datetime.timedelta(hours=3))
    c_tar2, _, s_tar2, git_tar2 = _run_single(
        tar_index, 'distro_b',
        source_map={('tar', tar_url, None): _bare_src_cache(None, pkg_name='tar_pkg', pkg_version='2.0.0')},
        preclean=False, ignore_local=True, config=tar_cfg, neighbor_caches={'distro_a': exp_tar},
    )
    assert len(s_tar2) == 1
    git_tar2.return_value.command.assert_not_called()
    assert '<version>2.0.0</version>' in c_tar2.source_repo_resources['tar_repo']['tar_pkg'][1]


# ---------------------------------------------------------------------------
# 6. Multi-distro local cache files loaded at most once
# ---------------------------------------------------------------------------

def test_multi_distro_update_loads_each_local_cache_file_at_most_once(tmp_path, monkeypatch):
    from rosdistro import distribution_cache_generator as dcg

    monkeypatch.chdir(tmp_path)
    now = datetime.datetime.now() - datetime.timedelta(minutes=5)
    sha_a, sha_b, sha_c = 'a' * 40, 'b' * 40, 'c' * 40
    repos = {
        f'repo_{ch}': _shared_repo_stanza(
            pkg_name=f'pkg_{ch}',
            release_url=f'https://github.com/org/{ch}-release.git',
            source_url=f'https://github.com/org/{ch}.git',
        )
        for ch in ('a', 'b', 'c')
    }
    index_path = write_index_and_distros(tmp_path, {'distro_a': repos, 'distro_b': repos, 'distro_c': repos})

    for ch, sha in (('a', sha_a), ('b', sha_b), ('c', sha_c)):
        d = f'distro_{ch}'
        _make_neighbor(
            d, repos,
            release={f'pkg_{ch}': _rel_entry(f'pkg_{ch}', readme=f'# pkg_{ch} README')},
            source={f'repo_{ch}': _src_cache(sha, pkg_name=f'pkg_{ch}', tags=[d], last_update_time=now)},
            write_dir=tmp_path,
        )

    loaded_dists = []
    real_loader = dcg._load_local_cache_file

    def tracking_loader(dist_name, path=None):
        loaded_dists.append(dist_name)
        return real_loader(dist_name, path=path)

    with patch.object(dcg, '_load_local_cache_file', side_effect=tracking_loader):
        caches, rel_calls, src_calls, mock_git = _run_caches(
            index_path, dist_names=['distro_a', 'distro_b', 'distro_c'], preclean=False, config='extended',
        )

    assert rel_calls == [] and src_calls == []
    mock_git.return_value.command.assert_not_called()
    for d in ('distro_a', 'distro_b', 'distro_c'):
        assert loaded_dists.count(d) == 1
        assert set(caches[d].release_resources.keys()) == {'pkg_a', 'pkg_b', 'pkg_c'}
        assert caches[d].source_repo_resources['repo_a'].ref() == sha_a
        assert caches[d].source_repo_resources['repo_b'].ref() == sha_b
        assert caches[d].source_repo_resources['repo_c'].ref() == sha_c

    caches['distro_b'].source_repo_resources['repo_b'].get_metadata('tags').append('only_b')
    assert 'only_b' not in caches['distro_a'].source_repo_resources['repo_b'].get_metadata('tags')
    assert 'only_b' not in caches['distro_c'].source_repo_resources['repo_b'].get_metadata('tags')


@pytest.mark.parametrize('transient_res', [
    (None, 'rate limit', {'returncode': 1, 'output': '', 'error': 'rate limit', 'rate_limited': True}),
    (None, 'timed out', {'returncode': 124, 'output': '', 'error': 'timed out', 'timed_out': True}),
])
def test_neighbor_ls_remote_transient_and_permanent_errors_across_distros(tmp_path, monkeypatch, transient_res):
    from rosdistro.rate_limiter import HostRateLimitError

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    sha = 'a' * 40
    expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3)
    url = 'https://example.com/shared.git'
    repos = {'shared_repo': {'source': {'type': 'git', 'url': url, 'version': 'main'}}}
    cfg = CacheConfig({'source_package_resources': {'package.xml': True}})
    idx = write_index_and_distros(tmp_path, {'distro_n': repos, 'distro_a': repos, 'distro_b': repos})
    for d in ('distro_n', 'distro_b'):
        _make_neighbor(d, repos, config=cfg, source={'shared_repo': _bare_src_cache(sha, last_update_time=expired)}, write_dir=tmp_path)

    ls_calls, src_calls = [], []

    def fake_resolve(u, v):
        ls_calls.append((u, v))
        return transient_res if len(ls_calls) == 1 else (sha, None, {'returncode': 0, 'output': f'{sha}\trefs/heads/main\n'})

    def fake_src(repo, **_kw):
        src_calls.append(repo.name)
        raise HostRateLimitError('example.com', 60.0, reason='429')

    with patch('rosdistro.distribution_cache_generator._resolve_git_remote_ref_details', side_effect=fake_resolve), \
            patch('rosdistro.distribution_cache._resolve_git_remote_ref_details', side_effect=fake_resolve), \
            patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
        caches = generate_distribution_caches(idx, dist_names=['distro_a', 'distro_b'], config=cfg, output_dir=str(tmp_path))
    assert len(ls_calls) == 2 and src_calls == ['shared_repo']
    assert caches['distro_b'].source_repo_resources['shared_repo'].ref() == sha
    assert 'shared_repo' not in caches['distro_b'].failed_source_repos

    if transient_res[2].get('rate_limited'):
        sub = tmp_path / 'perm'
        sub.mkdir()
        monkeypatch.chdir(sub)
        idx_p = write_index_and_distros(sub, {'distro_n': repos, 'distro_a': repos, 'distro_b': repos})
        for d in ('distro_n', 'distro_b'):
            _make_neighbor(d, repos, config=cfg, source={'shared_repo': _bare_src_cache(sha, last_update_time=expired)}, write_dir=sub)
        p_ls = []
        perm_res = (None, 'fatal: repository not found', {'returncode': 128, 'output': '', 'error': 'fatal: repository not found'})
        with patch('rosdistro.distribution_cache_generator._resolve_git_remote_ref_details', side_effect=lambda u, v: (p_ls.append((u, v)), perm_res)[1]), \
                patch('rosdistro.distribution_cache._resolve_git_remote_ref_details', side_effect=AssertionError('should reuse known failure')), \
                patch('rosdistro.Distribution.default_source_manifest_providers', [fake_src]):
            caches_p = generate_distribution_caches(idx_p, dist_names=['distro_a', 'distro_b'], config=cfg)
        assert len(p_ls) == 1
        fail_b = caches_p['distro_b'].failed_source_repos['shared_repo']
        assert fail_b['permanent'] is True and 'repository not found' in fail_b['error']


@pytest.mark.parametrize('batched', [False, True])
def test_offline_neighbor_recovers_before_run_failures_and_cached_failures(tmp_path, monkeypatch, batched):
    from rosdistro.manifest_provider import PermanentManifestError
    from rosdistro.manifest_provider.cache import RunFailureRegistry
    from rosdistro.manifest_provider.git import git_manifest_provider

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    rel_url = 'https://example.com/eol-release.git'
    tag_tpl = 'release/shared/{package}/{version}'
    repos_a = {'eol': {'release': {'packages': ['pkg_dead', 'pkg_ok'], 'tags': {'release': tag_tpl}, 'url': rel_url, 'version': '1.0.0-1'}}}
    repos_b = {'eol': {'release': {'packages': ['pkg_ok', 'pkg_missing'], 'tags': {'release': tag_tpl}, 'url': rel_url, 'version': '1.0.0-1'}}}
    cfg = CacheConfig({'release_package_resources': {'package.xml': True, **({'README.md': True} if batched else {})}})
    idx = write_index_and_distros(tmp_path, {'distro_a': repos_a, 'distro_b': repos_b})
    _make_neighbor('distro_a', repos_a, config=cfg, release={'pkg_ok': _rel_entry('pkg_ok', readme='# EOL README' if batched else None, include_docs=False)}, write_dir=tmp_path)
    cb_init = _make_neighbor('distro_b', repos_b, config=cfg)
    cb_init.record_release_package_failure('pkg_ok', rel_url, '1.0.0-1', tag='release/shared/pkg_ok/1.0.0-1', error='old 404', permanent=True)
    (tmp_path / 'distro_b-extended-cache.json').write_text(json.dumps(cb_init.get_data(version=3)), encoding='utf-8')

    rel_calls = []
    if batched:
        def fail_clone(_u, _r):
            rel_calls.append(_r)
            raise PermanentManifestError('fatal: repository not found', repo_level=True)
        ctx = (patch('rosdistro.Distribution.default_manifest_providers', [git_manifest_provider]),
               patch('rosdistro.manifest_provider.git._temp_git_clone', side_effect=fail_clone))
    else:
        def fail_rel(d, _r, p, fp='package.xml'):
            rel_calls.append((d, p, fp))
            raise PermanentManifestError('fatal: repository not found', repo_level=True)
        ctx = (patch('rosdistro.Distribution.default_manifest_providers', [fail_rel]),)

    with ctx[0], (ctx[1] if batched else patch('rosdistro.distribution_cache.Git')):
        caches = generate_distribution_caches(idx, dist_names=['distro_a', 'distro_b'], config=cfg, strict=False, max_workers=1)
    assert len(rel_calls) == 1
    cb = caches['distro_b']
    assert cb.release_resources['pkg_ok']['version'] == '1.0.0-1' and '<name>pkg_ok</name>' in cb.release_resources['pkg_ok']['package.xml']
    assert 'pkg_ok' not in cb.failed_release_packages and 'pkg_missing' in cb.failed_release_packages

    if not batched:
        now = datetime.datetime.now(datetime.timezone.utc)
        fresh, expired = now - datetime.timedelta(minutes=5), now - datetime.timedelta(hours=5)
        pin_sha, fresh_sha = '1' * 40, '2' * 40
        src_repos = {
            'pinned': {'source': {'type': 'git', 'url': 'https://example.com/pin.git', 'version': pin_sha}},
            'fresh': {'source': {'type': 'git', 'url': 'https://example.com/fresh.git', 'version': 'main'}},
            'expired': {'source': {'type': 'git', 'url': 'https://example.com/exp.git', 'version': 'main'}},
        }
        scfg = CacheConfig({'source_package_resources': {'package.xml': True}})
        sidx = write_index_and_distros(tmp_path / 'src', {'dn': src_repos, 'dt': src_repos})
        dn = _make_neighbor('dn', src_repos, config=scfg, source={
            'pinned': _bare_src_cache(pin_sha, pkg_name='p1', last_update_time=expired),
            'fresh': _bare_src_cache(fresh_sha, pkg_name='p2', last_update_time=fresh),
            'expired': _bare_src_cache('3' * 40, pkg_name='p3', last_update_time=expired),
        })
        dt_init = _make_neighbor('dt', src_repos, config=scfg)
        dt_init.record_source_repo_failure('pinned', 'https://example.com/pin.git', pin_sha, error='404', permanent=True)
        (tmp_path / 'src' / 'dt-extended-cache.json').write_text(json.dumps(dt_init.get_data(version=3)), encoding='utf-8')
        reg = RunFailureRegistry()
        reg.record_source_failure('https://example.com/fresh.git', 'main', error='404', permanent=True)
        reg.record_source_failure('https://example.com/exp.git', 'main', error='404', permanent=True)
        with patch('rosdistro.distribution_cache.Git') as mock_git, \
                patch('rosdistro.Distribution.default_source_manifest_providers', [lambda *a, **kw: (_ for _ in ()).throw(AssertionError('no net'))]):
            dt = generate_distribution_cache(
                get_index(path_to_url(sidx)), 'dt', config=scfg, cache_dir=str(tmp_path / 'src'),
                neighbor_caches={'dn': dn}, session_cache={'_run_failures': reg},
            )
        mock_git.return_value.command.assert_not_called()
        assert dt.source_repo_resources['pinned'].ref() == pin_sha and 'pinned' not in dt.failed_source_repos
        assert dt.source_repo_resources['fresh'].ref() == fresh_sha and 'fresh' not in dt.failed_source_repos
        assert 'expired' not in dt.source_repo_resources and 'expired' in dt.failed_source_repos
