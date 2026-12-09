from rosdistro.vcs import Git, _version_gte

import pytest

@pytest.mark.parametrize("version, required_version, expected", [
    ("2.50.0", "2.51.0", False),
    ("2.51.0", "2.51.0", True),
    ("2.52.0", "2.51.0", True),
    ("2.51.0-rc1", "2.51.0", False),
    ("2.51.0-rc1", "2.51.0-rc1", True),
    ("2.51.0-rc1", "2.51.0-rc2", False),
    ("2.51.0-rc1", "2.51.0-rc0", True),
    ("2.51.0-rc1", "2.51.0-rc0+post1", True),
    ("2.51.0-rc1", "2.51.0-rc1+post1", False),
    ("2.51.0.windows.1", "2.50.0", True),
    ("2.51.0.windows.1", "2.51.0", True),
    ("2.51.0.windows.1", "2.52", False),
    ("2.55.0.some.non.standard.suffix", "2.56.0", False),
    ("2.55.0.some.non.standard.suffix", "2.50.0", True),
])
def test_version_gte(version: str, required_version: str, expected: bool):
    assert _version_gte(version, required_version) == expected


@pytest.mark.parametrize('output', [
    'git version 2.54.0',
    'git version 2.54.0 (Apple Git-157)',
    'git version 2.54.0.windows.1',
])
def test_git_version_output(monkeypatch, output):
    monkeypatch.setattr(Git, '_client_version', None)
    monkeypatch.setattr(Git, 'command', lambda self, *args: {'output': output})
    assert Git.version_gte('2.54.0')
    assert not Git.version_gte('2.55.0')
