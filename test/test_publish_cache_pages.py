from email.parser import Parser
from email.utils import parsedate_to_datetime
import gzip
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

try:
    from debian import deb822 as _deb822
except ImportError:
    _deb822 = None

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
WORKFLOW_PATH = os.path.join(REPO_ROOT, '.github', 'workflows', 'publish_cache_pages.yaml')
BUILD_WORKFLOW_PATH = os.path.join(REPO_ROOT, '.github', 'workflows', 'build_cache.yaml')


def _load_workflow_step(path, job_name, step_name):
    with open(path, 'r', encoding='utf-8') as fh:
        workflow = yaml.safe_load(fh)
    steps = workflow['jobs'][job_name]['steps']
    return workflow, next(s for s in steps if s.get('name') == step_name)


def _extract_python_heredoc(run_block, label):
    match = re.search(r"python3 - <<'PY'\n(.*?)\nPY(?:\n|$)", run_block, re.DOTALL)
    assert match is not None, 'Could not find inline Python block in %s' % label
    return match.group(1)


def _extract_index_generator_script():
    _, step = _load_workflow_step(WORKFLOW_PATH, 'package', 'Generate directory index and manifest')
    return _extract_python_heredoc(step['run'], 'publish_cache_pages.yaml')


def _run_generator(work_dir, base_path='', repo_name='', server_url=''):
    script = _extract_index_generator_script()
    env = os.environ.copy()
    env['BASE_PATH'] = base_path
    env['REPO_NAME'] = repo_name
    env['SERVER_URL'] = server_url
    proc = subprocess.run(
        [sys.executable, '-c', script],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, 'Generator failed:\nstdout:\n%s\nstderr:\n%s' % (
        proc.stdout,
        proc.stderr,
    )
    return proc.stdout


def _parse_release(path):
    with open(path, 'r', encoding='utf-8') as fh:
        text = fh.read()

    msg = Parser().parsestr(text)
    raw_sha256 = msg['SHA256']
    assert raw_sha256 is not None, 'Missing SHA256 field in %s' % path

    entries = {}
    for line in raw_sha256.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        sha256, size_str, rel_path = stripped.split(None, 2)
        entries[rel_path] = {'sha256': sha256, 'size': int(size_str)}

    if _deb822 is not None:
        deb_rel = _deb822.Release(text)
        deb_entries = {
            item['name']: {'sha256': item['sha256'], 'size': int(item['size'])}
            for item in (deb_rel.get('SHA256') or [])
        }
        assert deb_entries == entries, 'python-debian Release parse mismatch: %r != %r' % (
            deb_entries,
            entries,
        )

    return text, msg, entries


class TestPublishCachePagesIndexAndRelease(unittest.TestCase):

    def test_generates_index_and_release_for_root_and_subdirs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            site = os.path.join(tmpdir, '_site')
            sub = os.path.join(site, 'sub')
            hidden_dir = os.path.join(site, '.hidden')
            os.makedirs(sub)
            os.makedirs(hidden_dir)

            index_bytes = b'type: index\nversion: 4\ndistributions: {}\n'
            legacy_bytes = gzip.compress(b'type: cache\nversion: 2\n', mtime=0)
            ext_bytes = gzip.compress(
                b'{"type":"cache","version":3,"name":"rolling"}', mtime=0
            )
            sub_bytes = gzip.compress(
                b'{"type":"cache","version":3,"name":"humble"}', mtime=0
            )

            files_to_create = {
                os.path.join(site, 'index-v4.yaml'): index_bytes,
                os.path.join(site, 'rolling-cache.yaml.gz'): legacy_bytes,
                os.path.join(site, 'rolling-extended-cache.json.gz'): ext_bytes,
                os.path.join(site, '.dotfile'): b'secret',
                os.path.join(hidden_dir, 'ignored.txt'): b'ignored',
                os.path.join(sub, 'humble-extended-cache.json.gz'): sub_bytes,
            }
            for path, data in files_to_create.items():
                with open(path, 'wb') as fh:
                    fh.write(data)

            _run_generator(
                tmpdir,
                base_path='/rosdistro-cache',
                repo_name='ros-infrastructure/rosdistro-cache',
                server_url='https://github.com',
            )

            root_release_path = os.path.join(site, 'Release')
            root_index_path = os.path.join(site, 'index.html')
            self.assertTrue(os.path.isfile(root_release_path))
            self.assertTrue(os.path.isfile(root_index_path))

            raw_text, msg, entries = _parse_release(root_release_path)
            self.assertEqual(msg['Origin'], 'ros-infrastructure/rosdistro-cache')
            self.assertEqual(msg['Description'], 'Index of /rosdistro-cache/')
            self.assertTrue(msg['Date'].endswith(' UTC'))
            parsed_date = parsedate_to_datetime(msg['Date'])
            self.assertIsNotNone(parsed_date.tzinfo)

            self.assertEqual(
                list(entries.keys()),
                [
                    'index-v4.yaml',
                    'rolling-cache.yaml.gz',
                    'rolling-extended-cache.json.gz',
                    'sub/humble-extended-cache.json.gz',
                ],
            )
            self.assertEqual(
                entries['index-v4.yaml'],
                {
                    'size': len(index_bytes),
                    'sha256': hashlib.sha256(index_bytes).hexdigest(),
                },
            )
            self.assertEqual(
                entries['rolling-cache.yaml.gz'],
                {
                    'size': len(legacy_bytes),
                    'sha256': hashlib.sha256(legacy_bytes).hexdigest(),
                },
            )
            self.assertEqual(
                entries['rolling-extended-cache.json.gz'],
                {
                    'size': len(ext_bytes),
                    'sha256': hashlib.sha256(ext_bytes).hexdigest(),
                },
            )
            self.assertEqual(
                entries['sub/humble-extended-cache.json.gz'],
                {
                    'size': len(sub_bytes),
                    'sha256': hashlib.sha256(sub_bytes).hexdigest(),
                },
            )
            # Verify apt-ftparchive 16-char right-aligned size format.
            expected_line = ' %s %16d index-v4.yaml' % (
                hashlib.sha256(index_bytes).hexdigest(),
                len(index_bytes),
            )
            self.assertIn(expected_line, raw_text.splitlines())

            with open(root_index_path, 'r', encoding='utf-8') as fh:
                root_html = fh.read()
            self.assertIn('href="sub/"', root_html)
            self.assertIn('href="index-v4.yaml"', root_html)
            self.assertIn('href="rolling-extended-cache.json.gz"', root_html)
            self.assertIn('href="Release"', root_html)
            self.assertIn('Manifest: <a href="Release">Release</a>', root_html)
            self.assertNotIn('.dotfile', root_html)
            self.assertNotIn('.hidden', root_html)

            sub_release_path = os.path.join(sub, 'Release')
            sub_index_path = os.path.join(sub, 'index.html')
            self.assertTrue(os.path.isfile(sub_release_path))
            self.assertTrue(os.path.isfile(sub_index_path))

            _, sub_msg, sub_entries = _parse_release(sub_release_path)
            self.assertEqual(sub_msg['Description'], 'Index of /rosdistro-cache/sub/')
            self.assertEqual(
                sub_entries,
                {
                    'humble-extended-cache.json.gz': {
                        'size': len(sub_bytes),
                        'sha256': hashlib.sha256(sub_bytes).hexdigest(),
                    }
                },
            )

            self.assertFalse(os.path.exists(os.path.join(hidden_dir, 'index.html')))
            self.assertFalse(os.path.exists(os.path.join(hidden_dir, 'Release')))

    def test_detects_changed_and_unchanged_cache_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            site = os.path.join(tmpdir, '_site')
            os.makedirs(site)

            humble_path = os.path.join(site, 'humble-extended-cache.json.gz')
            rolling_path = os.path.join(site, 'rolling-extended-cache.json.gz')
            humble_v1 = gzip.compress(b'{"name":"humble","version":3,"pkgs":1}', mtime=0)
            rolling_v1 = gzip.compress(b'{"name":"rolling","version":3,"pkgs":1}', mtime=0)

            with open(humble_path, 'wb') as fh:
                fh.write(humble_v1)
            with open(rolling_path, 'wb') as fh:
                fh.write(rolling_v1)
            os.utime(humble_path, (1733946000, 1733946000))
            os.utime(rolling_path, (1733946000, 1733946000))

            _run_generator(tmpdir)
            _, _, entries_v1 = _parse_release(os.path.join(site, 'Release'))

            # Simulate a subsequent publish where only rolling changed,
            # while humble was re-staged with a newer mtime but identical bytes.
            os.remove(os.path.join(site, 'index.html'))
            os.remove(os.path.join(site, 'Release'))
            rolling_v2 = gzip.compress(b'{"name":"rolling","version":3,"pkgs":2}', mtime=0)
            with open(rolling_path, 'wb') as fh:
                fh.write(rolling_v2)
            os.utime(humble_path, (1733949600, 1733949600))
            os.utime(rolling_path, (1733949600, 1733949600))

            _run_generator(tmpdir)
            _, _, entries_v2 = _parse_release(os.path.join(site, 'Release'))

            self.assertEqual(
                entries_v1['humble-extended-cache.json.gz'],
                entries_v2['humble-extended-cache.json.gz'],
            )
            self.assertNotEqual(
                entries_v1['rolling-extended-cache.json.gz']['sha256'],
                entries_v2['rolling-extended-cache.json.gz']['sha256'],
            )

    def test_preserves_existing_index_html_and_release(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            site = os.path.join(tmpdir, '_site')
            custom_index_dir = os.path.join(site, 'custom_index')
            nested_child_dir = os.path.join(custom_index_dir, 'child')
            custom_release_dir = os.path.join(site, 'custom_release')
            os.makedirs(nested_child_dir)
            os.makedirs(custom_release_dir)

            with open(os.path.join(custom_index_dir, 'index.html'), 'w', encoding='utf-8') as fh:
                fh.write('<html>custom index</html>\n')
            with open(os.path.join(nested_child_dir, 'data.yaml'), 'wb') as fh:
                fh.write(b'key: value\n')
            with open(
                os.path.join(custom_release_dir, 'Release'), 'w', encoding='utf-8'
            ) as fh:
                fh.write('Origin: custom\nSHA256:\n')
            with open(os.path.join(custom_release_dir, 'cache.yaml.gz'), 'wb') as fh:
                fh.write(b'payload')

            _run_generator(tmpdir)

            # Directory with existing index.html is left untouched.
            with open(os.path.join(custom_index_dir, 'index.html'), 'r', encoding='utf-8') as fh:
                self.assertEqual(fh.read(), '<html>custom index</html>\n')
            self.assertFalse(os.path.exists(os.path.join(custom_index_dir, 'Release')))

            # Child directory without index.html still gets both generated files.
            self.assertTrue(os.path.isfile(os.path.join(nested_child_dir, 'index.html')))
            self.assertTrue(os.path.isfile(os.path.join(nested_child_dir, 'Release')))

            # Directory with pre-existing Release preserves it while generating index.html.
            with open(
                os.path.join(custom_release_dir, 'Release'), 'r', encoding='utf-8'
            ) as fh:
                self.assertEqual(fh.read(), 'Origin: custom\nSHA256:\n')
            with open(
                os.path.join(custom_release_dir, 'index.html'), 'r', encoding='utf-8'
            ) as fh:
                cr_html = fh.read()
            self.assertIn('href="cache.yaml.gz"', cr_html)
            self.assertIn('href="Release"', cr_html)
            self.assertIn('Manifest: <a href="Release">Release</a>', cr_html)

    def test_empty_env_empty_dir_and_special_filename(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            site = os.path.join(tmpdir, '_site')
            empty_sub = os.path.join(site, 'empty')
            os.makedirs(empty_sub)

            special_name = 'a b&c.yaml'
            special_bytes = b'hello: world\n'
            with open(os.path.join(site, special_name), 'wb') as fh:
                fh.write(special_bytes)

            _run_generator(tmpdir, base_path='', repo_name='', server_url='')

            _, msg, entries = _parse_release(os.path.join(site, 'Release'))
            self.assertIsNone(msg['Origin'])
            self.assertEqual(msg['Description'], 'Index of /')
            self.assertEqual(
                entries[special_name],
                {
                    'size': len(special_bytes),
                    'sha256': hashlib.sha256(special_bytes).hexdigest(),
                },
            )

            _, empty_msg, empty_entries = _parse_release(os.path.join(empty_sub, 'Release'))
            self.assertEqual(empty_msg['Description'], 'Index of /empty/')
            self.assertEqual(empty_entries, {})

            with open(os.path.join(site, 'index.html'), 'r', encoding='utf-8') as fh:
                page = fh.read()
            self.assertIn('href="a%20b%26c.yaml"', page)
            self.assertIn('>a b&amp;c.yaml</a>', page)

    def _assert_yaml_conventions(self, path):
        name = os.path.basename(path)
        with open(path, 'r', encoding='utf-8') as fh:
            raw = fh.read()
        self.assertTrue(raw.startswith('---\n'))
        self.assertTrue(raw.endswith('\n'))
        for lineno, line in enumerate(raw.splitlines(), start=1):
            self.assertLessEqual(
                len(line),
                80,
                '%s line %d exceeds 80 chars (%d): %r' % (name, lineno, len(line), line),
            )
            self.assertEqual(
                line,
                line.rstrip(' \t'),
                '%s line %d has trailing whitespace' % (name, lineno),
            )
        return yaml.safe_load(raw)

    def test_workflow_yaml_conventions(self):
        workflow = self._assert_yaml_conventions(WORKFLOW_PATH)
        inputs = workflow[True]['workflow_call']['inputs']
        self.assertTrue(inputs['generate-index']['default'])
        build_wf = self._assert_yaml_conventions(BUILD_WORKFLOW_PATH)
        self.assertFalse(build_wf[True]['workflow_call']['inputs']['strict']['default'])

    def test_build_cache_stage_filters_distros_and_requires_legacy(self):
        _, step = _load_workflow_step(BUILD_WORKFLOW_PATH, 'build', 'Stage publishable cache files')
        self.assertEqual(step['env']['DISTROS'], '${{ inputs.distros }}')
        script = _extract_python_heredoc(step['run'], 'build_cache.yaml')
        src_dir = os.path.join(REPO_ROOT, 'src')
        cases = [
            ('rolling', 'true', 'true', 0, ['index-v4.yaml', 'rolling-cache.yaml.gz', 'rolling-extended-cache.json.gz']),
            ('', 'true', 'true', 1, 'Missing legacy *-cache.yaml.gz for: humble'),
            ('humble', 'true', 'true', 1, 'Missing legacy *-cache.yaml.gz for: humble'),
            ('humble', 'false', 'false', 0, ['humble-extended-cache.json.gz']),
            ('unknown', 'true', 'true', 1, 'unknown'),
            ('jazzy', 'true', 'true', 1, 'No cache files'),
        ]
        for distros, include_legacy, include_index, expected_rc, expected in cases:
            with self.subTest(distros=distros, legacy=include_legacy), tempfile.TemporaryDirectory() as tmpdir:
                index_path = os.path.join(tmpdir, 'index-v4.yaml')
                cache_dir = os.path.join(tmpdir, '_cache')
                os.makedirs(cache_dir)
                with open(index_path, 'w', encoding='utf-8') as fh:
                    fh.write('type: index\nversion: 4\ndistributions:\n  humble: {}\n  jazzy: {}\n  rolling: {}\n')
                for fname in (
                    'humble-extended-cache.json.gz',
                    'rolling-extended-cache.json.gz',
                    'rolling-cache.yaml.gz',
                ):
                    with open(os.path.join(cache_dir, fname), 'wb') as fh:
                        fh.write(b'x')
                env = os.environ.copy()
                env.update({
                    'PYTHONPATH': src_dir,
                    'INDEX': index_path,
                    'DISTROS': distros,
                    'INCLUDE_LEGACY': include_legacy,
                    'INCLUDE_UNCOMPRESSED': 'false',
                    'INCLUDE_INDEX': include_index,
                })
                proc = subprocess.run(
                    [sys.executable, '-c', script], cwd=tmpdir, env=env,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                if expected_rc == 0:
                    self.assertEqual(sorted(os.listdir(os.path.join(tmpdir, '_publish'))), expected)
                else:
                    self.assertIn(expected, proc.stderr)

    def test_build_cache_save_condition_and_strict_flag(self):
        _, save_step = _load_workflow_step(BUILD_WORKFLOW_PATH, 'build', 'Save rosdistro extended cache')
        expr = save_step['if']
        self.assertIn('always()', expr)
        py_expr = expr.replace('steps.check-cache.outputs.has_files', 'has_files')
        py_expr = py_expr.replace('inputs.', '').replace('always()', 'True')
        py_expr = re.sub(r'!(?!=)', 'not ', py_expr).replace('&&', 'and').replace('||', 'or')
        for has_files, limit, preclean, distros, expected in (
            ('false', '', False, '', False),
            ('true', '', False, '', True),
            ('true', '', True, '', True),
            ('true', '', False, 'rolling', True),
            ('true', '', True, 'rolling', False),
            ('true', '10', False, '', False),
            ('true', '10', False, 'rolling', False),
            ('true', '10', True, 'rolling', False),
        ):
            ns = {'has_files': has_files, 'limit': limit, 'preclean': preclean, 'distros': distros}
            self.assertEqual(bool(eval(py_expr, {'__builtins__': {}}, ns)), expected, (expr, ns))

        _, build_step = _load_workflow_step(BUILD_WORKFLOW_PATH, 'build', 'Build rosdistro caches')
        self.assertIn('--no-strict', build_step['run'])
        self.assertIn('--strict', build_step['run'])
        if os.name == 'nt':
            return
        empty_vars = (
            'CONFIG', 'ROSDEP_BASE_URL', 'MIN_UPDATE_DELTA', 'FAILURE_RETRY_DELTA',
            'PERMANENT_FAILURE_RETRY_DELTA', 'JOBS', 'LIMIT',
        )
        for strict_val, expected_flag in (('false', '--no-strict'), ('true', '--strict')):
            with self.subTest(strict=strict_val), tempfile.TemporaryDirectory() as tmpdir:
                bin_dir = os.path.join(tmpdir, 'bin')
                os.makedirs(bin_dir)
                stub = os.path.join(bin_dir, 'rosdistro_build_cache')
                args_out = os.path.join(tmpdir, 'args.txt')
                index_path = os.path.join(tmpdir, 'index-v4.yaml')
                with open(index_path, 'w', encoding='utf-8') as fh:
                    fh.write('type: index\nversion: 4\ndistributions: {}\n')
                with open(stub, 'w', encoding='utf-8') as fh:
                    fh.write('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_OUT"\n')
                os.chmod(stub, 0o755)
                env = dict.fromkeys(empty_vars, '')
                env.update({
                    'PATH': bin_dir + os.pathsep + os.environ.get('PATH', ''),
                    'ARGS_OUT': args_out,
                    'INDEX': index_path,
                    'DISTROS': 'rolling',
                    'PRECLEAN': 'false',
                    'IGNORE_REMOTE': 'false',
                    'STRICT': strict_val,
                    'DEBUG': 'false',
                    'PROFILE': 'false',
                })
                proc = subprocess.run(
                    ['bash', '-c', build_step['run']], cwd=tmpdir, env=env,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                with open(args_out, 'r', encoding='utf-8') as fh:
                    self.assertIn(expected_flag, fh.read().splitlines())


if __name__ == '__main__':
    unittest.main()
