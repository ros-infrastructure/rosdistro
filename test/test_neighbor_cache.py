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
