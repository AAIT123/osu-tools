"""Upstream metadata is informational; checking must never modify the engine."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

from osu_tools import pp_updates


class PPUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name) / 'cache'
        self.config = Path(self.temp.name) / 'config'
        self.patch1 = patch.object(pp_updates, 'report_path', return_value=self.cache / 'report.json')
        self.patch2 = patch.object(pp_updates, 'config_path', return_value=self.config / 'config.json')
        self.patch1.start()
        self.patch2.start()
        self.addCleanup(self.patch1.stop)
        self.addCleanup(self.patch2.stop)
        self.commits = {m: {'sha': ('a' if m == 'std' else 'b' if m == 'taiko' else 'c' if m == 'catch' else 'd')*40,
                            'url': 'https://github.com/ppy/osu/commit/' + 'a'*40}
                        for m in pp_updates.OFFICIAL_PATHS}

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pp_updates.main_pp_engine(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_offline_status_and_disabled_watch_do_not_use_network(self):
        with patch.object(pp_updates, '_check_sources', side_effect=AssertionError('unexpected network')):
            self.assertIn('No upstream check', self.run_cli('status')[1])
            self.assertIn('off', self.run_cli('watch', 'status')[1])
            self.assertEqual(self.run_cli('check', '--scheduled')[0], 0)

    def test_upstream_sources_and_version_validation(self):
        seen = []
        def fake(url):
            seen.append(url)
            if 'pypi.org' in url:
                return {'info': {'version': '4.0.2'}}
            return [{'sha': 'a'*40}]
        commits, ver = pp_updates._check_sources(fetch=fake)
        self.assertEqual(set(commits), set(pp_updates.OFFICIAL_PATHS))
        self.assertEqual(ver, '4.0.2')
        self.assertEqual(len(seen), 5)
        self.assertIn('osu.Game.Rulesets.Taiko', seen[1])
        self.assertNotIn('authorization', str(seen).lower())
        def invalid(url):
            return [{'sha': 'bad'}]
        with self.assertRaises(ValueError):
            pp_updates._check_sources(fetch=invalid)

    def test_first_check_then_upstream_change_and_package_update(self):
        with (patch.object(pp_updates, '_check_sources', return_value=(self.commits, '4.0.2')),
              patch.object(pp_updates, '_installed', return_value='4.0.2')):
            code, out, _ = self.run_cli('check')
        self.assertEqual(code, 0)
        self.assertIn('Baseline recorded', out)
        first = json.loads(pp_updates.report_path().read_text())
        self.assertTrue(first['first_check'])
        self.assertFalse(first['current_official_formula_verified'])
        new = {k: dict(v) for k, v in self.commits.items()}
        new['taiko']['sha'] = 'f'*40
        with (patch.object(pp_updates, '_check_sources', return_value=(new, '4.0.3')),
              patch.object(pp_updates, '_installed', return_value='4.0.2')):
            code, out, _ = self.run_cli('check')
        self.assertEqual(code, 0)
        self.assertIn('POTENTIAL UPSTREAM CHANGES: taiko', out)
        self.assertIn('newer rosu-pp-py', out)
        self.assertEqual(json.loads(pp_updates.report_path().read_text())['upstream_changes_since_previous_check'], ['taiko'])

    def test_scheduled_no_check_before_due(self):
        self.run_cli('watch', 'enable')
        pp_updates._atomic_json(pp_updates.report_path(), {
            'schema': 1, 'checked_unix': pp_updates.time.time(), 'official_commits': self.commits})
        with patch.object(pp_updates, '_check_sources', side_effect=AssertionError('unexpected fetch')):
            self.assertEqual(self.run_cli('check', '--scheduled', '--quiet')[0], 0)

    def test_scheduled_due_alert_but_no_install(self):
        self.run_cli('watch', 'enable', '--interval-days', '1')
        pp_updates._atomic_json(pp_updates.report_path(), {'schema': 1, 'checked_unix': 1,
                                                           'official_commits': self.commits})
        new = {k: dict(v) for k, v in self.commits.items()}
        new['std']['sha'] = 'f'*40
        with (patch.object(pp_updates, '_check_sources', return_value=(new, '4.0.3')),
              patch.object(pp_updates, '_installed', return_value='4.0.2')):
            code, _, err = self.run_cli('check', '--scheduled', '--quiet')
        self.assertEqual(code, 0)
        self.assertIn('upstream change detected', err)
        self.assertFalse((self.cache / 'site-packages').exists())

    def test_network_failure_does_not_change_previous_report(self):
        old = {'schema': 1, 'checked_unix': 1, 'official_commits': self.commits}
        pp_updates._atomic_json(pp_updates.report_path(), old)
        with patch.object(pp_updates, '_check_sources', side_effect=URLError('offline')):
            self.assertEqual(self.run_cli('check')[0], 1)
        self.assertEqual(json.loads(pp_updates.report_path().read_text()), old)

    def test_invalid_watch_config_and_symlinks(self):
        self.config.mkdir()
        (self.config / 'config.json').write_text('{"schema":1,"enabled":"yes","interval_days":7}')
        with self.assertRaises(ValueError):
            self.run_cli('watch', 'status')
        (self.config / 'config.json').unlink()
        (self.config / 'config.json').symlink_to(self.cache / 'other.json')
        with self.assertRaises(ValueError):
            self.run_cli('watch', 'enable')

    def test_report_is_private_and_json_readable(self):
        with (patch.object(pp_updates, '_check_sources', return_value=(self.commits, '4.0.2')),
              patch.object(pp_updates, '_installed', return_value='4.0.2')):
            self.run_cli('check')
        self.assertEqual(pp_updates.report_path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(pp_updates.report_path().parent.stat().st_mode & 0o777, 0o700)
        obj = json.loads(self.run_cli('status', '--json')[1])
        self.assertFalse(obj['current_official_formula_verified'])

    def test_versions_dont_imply_formula_compatibility(self):
        self.assertFalse(pp_updates._summary({}, self.commits, '5.0.0', '4.0.2')['current_official_formula_verified'])
        self.assertFalse(pp_updates._summary({}, self.commits, '4.0.2', '4.0.2')['newer_python_package_available'])
        self.assertIsNone(pp_updates._triplet('4.1.0rc1'))


if __name__ == '__main__':
    unittest.main()
