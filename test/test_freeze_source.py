import pytest

from rosdistro.distribution_file import DistributionFile
from rosdistro.freeze_source import freeze_distribution_sources


@pytest.mark.parametrize('version,options,expected', [
    ('1.0.0', {}, 'a' * 40),
    ('main', {'release_version': True}, 'a' * 40),
    ('main', {'release_tag': True}, '1.0.0'),
    ('light', {}, 'b' * 40),
    ('main', {}, 'c' * 40),
    ('unmatched', {}, 'unmatched'),
])
def test_freeze_source_version(monkeypatch, version, options, expected):
    dist = DistributionFile('demo', {
        'type': 'distribution', 'version': 2,
        'repositories': {'pkg': {
            'source': {'url': 'source.git', 'version': version},
            'release': {'url': 'release.git', 'version': '1.0.0-1',
                        'tags': {'release': 'release/demo/{package}/{version}'}},
        }},
    })
    remote_refs = [
        '%s\trefs/heads/main' % ('c' * 40),
        '%s\trefs/tags/1.0.0' % ('d' * 40),
        '%s\trefs/tags/1.0.0^{}' % ('a' * 40),
        '%s\trefs/tags/light' % ('b' * 40),
    ]
    monkeypatch.setattr('rosdistro.freeze_source._get_repo_info', lambda url: remote_refs)

    freeze_distribution_sources(dist, concurrent_ops=1, quiet=True, **options)

    assert dist.repositories['pkg'].source_repository.version == expected
