import os

import pytest

from rosdistro import get_distribution_cache, get_index
from rosdistro.source_repository_cache import SourceRepositoryCache

from . import path_to_url

FILES_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'files'))


def test_get_release_cache():
    url = path_to_url(os.path.join(FILES_DIR, 'index_v2.yaml'))
    i = get_index(url)
    get_distribution_cache(i, 'foo')


def test_source_repository_cache_add_validation_and_package_path_normalization():
    rc = SourceRepositoryCache.from_ref('deadbeef')
    for pkg_name in ('depthai-ros', 'pkg.v2', 'foo_bar'):
        rc.add(pkg_name, './src/' + pkg_name + '/', '<package><name>%s</name></package>' % pkg_name)
        assert rc[pkg_name]['package_path'] == 'src/' + pkg_name

    for raw_path, expected in (('', ''), ('.', ''), ('./', ''), ('/', ''), (r'core\sub' + '\\', 'core/sub'), ('./src/my_pkg/', 'src/my_pkg')):
        rc.add('norm_pkg', raw_path, '<package><name>norm_pkg</name></package>')
        assert rc['norm_pkg']['package_path'] == expected

    for bad_name in ('', '_meta', 'a/b', '-bad', '.bad', None, 123):
        with pytest.raises(ValueError):
            rc.add(bad_name, '', '<package/>')
    for bad_path in (None, 123):
        with pytest.raises(TypeError):
            rc.add('valid_pkg', bad_path, '<package/>')
