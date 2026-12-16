"""Tests for the standalone scripts (osu-backup, osu-fix-video, osu-current, osu-recent...).

They have no .py extension, so they are loaded by path. Module-level path constants read the
environment at import time, so each load gets a fresh module under a patched environment.
"""
import importlib.machinery
import importlib.util
import itertools
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
_counter = itertools.count()


def load_script(name, **env):
    with patch.dict(os.environ, env):
        loader = importlib.machinery.SourceFileLoader(f"script_{next(_counter)}", str(REPO / name))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
    return module


class Sandbox(unittest.TestCase):
    """A fake HOME containing an osu!/ folder, plus a dedicated backup directory."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.osu = self.home / 'osu!'
        (self.osu / 'Songs').mkdir(parents=True)
        self.backups = self.home / 'backups'
        self.env = {'HOME': str(self.home), 'OSU_SONGS': str(self.osu / 'Songs'),
                    'OSU_BACKUP_DIR': str(self.backups)}

    def backup_script(self, **extra):
        return load_script('osu-backup', **{**self.env, **extra})

    def fake_clock(self, module, stamp):
        real = module.time.strftime
        return patch.object(module.time, 'strftime',
                            side_effect=lambda fmt, *a: stamp if fmt == '%Y%m%d-%H%M%S' else real(fmt, *a))


class BackupPathTests(Sandbox):
    def test_tilde_in_environment_paths_is_expanded_like_paths_py(self):
        tilde = {'OSU_SONGS': '~/games/osu!/Songs', 'OSU_BACKUP_DIR': '~/bk', 'HOME': str(self.home)}
        module = load_script('osu-backup', **tilde)
        self.assertEqual(module.OSU_ROOT, str(self.home / 'games' / 'osu!'))
        self.assertEqual(module.BACKUP_DIR, str(self.home / 'bk'))
        recent = load_script('osu-recent', **tilde)
        self.assertEqual(recent.OSU_ROOT, str(self.home / 'games' / 'osu!'))


class BackupTests(Sandbox):
    def test_prune_never_deletes_the_backup_just_made_when_the_clock_steps_back(self):
        script = self.backup_script()
        (self.osu / 'collection.db').write_bytes(b'OLD-STATE')
        with self.fake_clock(script, '20261101-014500'), patch('builtins.print'):
            script.make_backup(False)
        (self.osu / 'collection.db').write_bytes(b'NEW-STATE')
        with self.fake_clock(script, '20261101-013000'), patch('builtins.print'):  # DST fall-back
            newest = script.make_backup(False)
        with patch('builtins.print'):
            script.prune(1, just_made=newest)
        survivors = script.list_backups()
        self.assertEqual(survivors, ['20261101-013000'])
        self.assertEqual((self.backups / survivors[0] / 'collection.db').read_bytes(), b'NEW-STATE')

    def test_prune_keeps_the_newest_n_in_normal_operation(self):
        script = self.backup_script()
        self.backups.mkdir()
        for stamp in ('20260101-000000', '20260102-000000', '20260103-000000', '20260104-000000'):
            (self.backups / stamp).mkdir()
        with patch('builtins.print'):
            script.prune(2, just_made=str(self.backups / '20260104-000000'))
        self.assertEqual(script.list_backups(), ['20260103-000000', '20260104-000000'])

    def test_database_backups_are_verified_and_recorded_in_the_manifest(self):
        script = self.backup_script()
        (self.osu / 'collection.db').write_bytes(b'collections')
        with patch('builtins.print'):
            final = Path(script.make_backup(False))
        self.assertEqual((final / 'collection.db').read_bytes(), b'collections')
        manifest = (final / 'MANIFEST.txt').read_text()
        self.assertIn(f"collection.db: 11 bytes sha256 {script.sha256(str(final / 'collection.db'))}", manifest)
        self.assertEqual([p.name for p in self.backups.iterdir() if p.name.endswith('.partial')], [])

    def test_failed_verification_removes_the_partial_backup(self):
        script = self.backup_script()
        (self.osu / 'collection.db').write_bytes(b'collections')
        calls = itertools.count()
        with patch.object(script, 'sha256', side_effect=lambda p: f"hash{next(calls)}"):
            with patch('builtins.print'), self.assertRaises(script.BackupError):
                script.make_backup(False)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_unchanged_replays_are_hardlinked_and_new_ones_copied(self):
        script = self.backup_script()
        replays = self.osu / 'Data' / 'r'
        replays.mkdir(parents=True)
        (replays / 'a.osr').write_bytes(b'replay-a')
        (replays / 'notes.osg').write_bytes(b'spectator file, skipped')
        with self.fake_clock(script, '20260101-000000'), patch('builtins.print'):
            first = Path(script.make_backup(False))
        (replays / 'b.osr').write_bytes(b'replay-b')
        with self.fake_clock(script, '20260102-000000'), patch('builtins.print'):
            second = Path(script.make_backup(False))
        self.assertEqual(sorted(p.name for p in (second / 'Data' / 'r').iterdir()), ['a.osr', 'b.osr'])
        self.assertEqual((first / 'Data' / 'r' / 'a.osr').stat().st_ino,
                         (second / 'Data' / 'r' / 'a.osr').stat().st_ino)
        self.assertNotIn('notes.osg', os.listdir(second / 'Data' / 'r'))

    def test_cli_end_to_end_keeps_the_newest_and_lists_it(self):
        (self.osu / 'collection.db').write_bytes(b'collections')
        env = {**os.environ, **self.env}
        for _ in range(2):
            run = subprocess.run([sys.executable, str(REPO / 'osu-backup'), '--keep', '1'],
                                 env=env, capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)  # same-second backups get a -2 suffix
        listing = subprocess.run([sys.executable, str(REPO / 'osu-backup'), '--list'],
                                 env=env, capture_output=True, text=True, check=False)
        self.assertIn('1 backup(s)', listing.stdout)
        self.assertIn('collection.db', listing.stdout)


class ScoresDbTests(Sandbox):
    @staticmethod
    def string(value):
        raw = value.encode()
        return b'\x0b' + bytes([len(raw)]) + raw  # all test strings are < 128 bytes

    def score(self, mods=0):
        s = self.string
        blob = struct.pack('<Bi', 0, 20240101) + s('md5') + s('player') + s('replaymd5')
        blob += struct.pack('<6h', 1, 0, 0, 0, 0, 0) + struct.pack('<ihBi', 1000, 10, 1, mods) + s('')
        blob += struct.pack('<qiq', 0, -1, 0)
        return blob + (struct.pack('<d', 1.0) if mods & 8388608 else b'')

    def database(self, *scores):
        return struct.pack('<ii', 20240101, 1) + self.string('md5') + struct.pack('<i', len(scores)) + b''.join(scores)

    def count(self, data):
        script = self.backup_script()
        path = self.home / 'scores.db'
        path.write_bytes(data)
        return script.count_scores(str(path)), script

    def test_counts_scores_including_the_target_practice_extra_field(self):
        total, _ = self.count(self.database(self.score(), self.score(mods=8388608)))
        self.assertEqual(total, 2)

    def test_trailing_garbage_and_truncation_are_rejected_not_miscounted(self):
        data = self.database(self.score())
        _, script = self.count(data)
        for bad, error in ((data + b'\0\0', ValueError), (data[:-3], EOFError)):
            (self.home / 'scores.db').write_bytes(bad)
            with self.subTest(error=error.__name__), self.assertRaises(error):
                script.count_scores(str(self.home / 'scores.db'))

    def test_rebuild_refuses_without_replays_and_leaves_scores_db_alone(self):
        script = self.backup_script()
        (self.osu / 'scores.db').write_bytes(self.database(self.score()))
        with patch('builtins.print'):
            self.assertFalse(script.rebuild_scores(str(self.backups), assume_yes=True))
        self.assertTrue((self.osu / 'scores.db').exists())

    def test_rebuild_without_a_terminal_or_yes_flag_changes_nothing(self):
        script = self.backup_script()
        replays = self.osu / 'Data' / 'r'
        replays.mkdir(parents=True)
        (replays / 'a.osr').write_bytes(b'r')
        (self.osu / 'scores.db').write_bytes(self.database(self.score()))
        with patch('builtins.print'), patch.object(script.sys.stdin, 'isatty', return_value=False):
            self.assertFalse(script.rebuild_scores(str(self.backups), assume_yes=False))
        self.assertTrue((self.osu / 'scores.db').exists())


@unittest.skipUnless(shutil.which('bash'), 'bash required')
class BashScriptEnvironmentTests(Sandbox):
    def run_script(self, name, *args, **env):
        stubs = self.home / 'bin'
        stubs.mkdir(exist_ok=True)
        for tool in ('ffmpeg', 'ffprobe', 'inotifywait'):
            (stubs / tool).write_text('#!/bin/sh\nexit 0\n')
            (stubs / tool).chmod(0o755)
        full = {**os.environ, 'HOME': str(self.home), 'PATH': f"{stubs}:{os.environ['PATH']}", **env}
        return subprocess.run([str(REPO / name), *args], env=full, capture_output=True, text=True, check=False)

    def test_fix_video_honours_osu_songs(self):
        custom = self.home / 'elsewhere' / 'osu!' / 'Songs'
        (custom / '1 Artist - Title').mkdir(parents=True)
        run = self.run_script('osu-fix-video', '-a', '--force', OSU_SONGS=str(custom))
        self.assertNotIn('Songs folder not found', run.stdout + run.stderr)

    def test_fix_video_reports_the_configured_path_when_it_is_missing(self):
        run = self.run_script('osu-fix-video', '-a', '--force', OSU_SONGS='~/nowhere/Songs')
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"{self.home}/nowhere/Songs", run.stdout + run.stderr)
        self.assertNotIn('Edit the OSU_SONGS variable', run.stdout + run.stderr)

    def test_osu_current_expands_a_literal_tilde(self):
        run = self.run_script('osu-current', 'watch', OSU_SONGS='~/nowhere/Songs')
        self.assertIn(f"{self.home}/nowhere/Songs", run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()
