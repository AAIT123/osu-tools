"""Failure paths of the verified database writer: nothing misleading may be left behind."""
import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from osu_tools import safety
from osu_tools.safety import SafetyError, sha256, write_verified


class WriteFailureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.path = self.dir / 'collection.db'
        self.path.write_bytes(b'A' * 4096)
        self.hash = sha256(self.path)
        patcher = patch('osu_tools.safety.game_is_running', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def names(self, marker):
        return sorted(p.name for p in self.dir.iterdir() if marker in p.name)

    def test_failed_backup_copy_leaves_no_truncated_backup(self):
        def disk_full(src, dst, length=0):
            dst.write(b'A' * 100)
            raise OSError(errno.ENOSPC, 'No space left on device')
        with patch('osu_tools.safety.shutil.copyfileobj', side_effect=disk_full):
            with self.assertRaises(OSError):
                write_verified(self.path, b'new', self.hash)
        self.assertEqual(self.names('.bak.'), [])
        self.assertEqual(self.path.read_bytes(), b'A' * 4096)

    def test_failed_copy_never_removes_an_existing_backup(self):
        with patch('osu_tools.safety.time.strftime', return_value='20260101-000000'):
            existing = self.dir / 'collection.db.bak.20260101-000000.000'
            existing.write_bytes(b'precious')
            with patch('osu_tools.safety.shutil.copyfileobj', side_effect=OSError(errno.EIO, 'io')):
                with self.assertRaises(OSError):
                    write_verified(self.path, b'new', self.hash)
        self.assertEqual(existing.read_bytes(), b'precious')
        self.assertEqual(self.names('.bak.'), [existing.name])

    def test_backup_that_fails_verification_is_removed_and_original_kept(self):
        real = safety.sha256

        def corrupt_backup_hash(p):
            return 'f' * 64 if '.bak.' in Path(p).name else real(p)
        with patch('osu_tools.safety.sha256', side_effect=corrupt_backup_hash):
            with self.assertRaisesRegex(SafetyError, 'verification failed'):
                write_verified(self.path, b'new', self.hash)
        self.assertEqual(self.names('.bak.'), [])
        self.assertEqual(self.path.read_bytes(), b'A' * 4096)

    def test_database_modified_while_preparing_is_not_overwritten(self):
        real_chmod = os.chmod

        def chmod_then_modify(p, mode):
            real_chmod(p, mode)
            if str(p).endswith('.tmp'):
                self.path.write_bytes(b'edited by the game')
        with patch('osu_tools.safety.os.chmod', side_effect=chmod_then_modify):
            with self.assertRaisesRegex(SafetyError, 'changed while writing'):
                write_verified(self.path, b'new', self.hash)
        self.assertEqual(self.path.read_bytes(), b'edited by the game')
        self.assertEqual(self.names('.tmp'), [])

    def test_game_started_during_preparation_aborts_without_writing(self):
        with patch('osu_tools.safety.game_is_running', side_effect=[False, True]):
            with self.assertRaisesRegex(SafetyError, 'started during write'):
                write_verified(self.path, b'new', self.hash)
        self.assertEqual(self.path.read_bytes(), b'A' * 4096)
        self.assertEqual(self.names('.tmp'), [])

    def test_refuses_symlinks_and_missing_files(self):
        link = self.dir / 'link.db'
        link.symlink_to(self.path)
        for target in (link, self.dir / 'missing.db'):
            with self.subTest(target=target.name):
                with self.assertRaisesRegex(SafetyError, 'Not a regular database file'):
                    write_verified(target, b'new', self.hash)


class GameDetectionTests(unittest.TestCase):
    """game_is_running() against a fake /proc (it is otherwise only ever mocked)."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.proc = self.base / 'proc'  # the fake /proc; installs live beside it, inside the temp dir
        self.proc.mkdir()

    def add(self, pid, comm=b'bash\n', cmdline=b'bash\0', maps=None):
        entry = self.proc / pid
        entry.mkdir()
        (entry / 'comm').write_bytes(comm)
        (entry / 'cmdline').write_bytes(cmdline)
        if maps is not None:
            (entry / 'maps').write_bytes(maps)

    def running(self, proc=None, install=None):
        real = Path
        fake = proc or self.proc
        with patch('osu_tools.safety.Path', side_effect=lambda p, *a: fake if str(p) == '/proc' else real(p, *a)):
            return safety.game_is_running(install=install)

    def test_detects_by_command_name(self):
        self.add('100', comm=b'osu!.exe\n')
        self.assertTrue(self.running())

    def test_detects_by_wine_command_line_case_insensitively(self):
        self.add('200', comm=b'wine64-preloader\n', cmdline=b'Z:\\home\\me\\osu!\\OSU!.EXE\0')
        self.assertTrue(self.running())

    def test_unrelated_processes_and_non_pid_entries_are_ignored(self):
        self.add('300')
        (self.proc / 'self').mkdir()
        (self.proc / 'self' / 'comm').write_bytes(b'osu!.exe\n')  # not a pid: must be skipped
        self.assertFalse(self.running())

    def test_unreadable_process_entries_are_skipped(self):
        (self.proc / '400').mkdir()  # no comm/cmdline files at all
        self.assertFalse(self.running())

    @staticmethod
    def image(folder):
        return (b'7f00-7f10 r--p 00000000 fd:01 99                 ' + str(folder).encode() + b'/osu!.exe\n'
                b'7f20-7f30 r-xp 00001000 fd:01 99                 ' + str(folder).encode() + b'/osu!.exe\n')

    def test_a_game_running_from_a_different_install_is_not_in_the_way(self):
        mine, other = self.base / 'big', self.base / 'lite'
        mine.mkdir(exist_ok=True)
        other.mkdir(exist_ok=True)
        self.add('100', comm=b'osu!.exe\n', maps=self.image(other))
        self.assertFalse(self.running(install=mine))
        self.assertTrue(self.running(install=other))
        self.assertTrue(self.running())  # asked about no install in particular: any osu! counts

    def test_a_symlinked_path_to_the_same_install_still_matches(self):
        real = self.base / 'games'
        real.mkdir(exist_ok=True)
        alias = self.base / 'link'
        alias.symlink_to(real)
        self.add('100', comm=b'osu!.exe\n', maps=self.image(real))
        self.assertTrue(self.running(install=alias))

    def test_a_game_that_cannot_be_identified_counts_as_in_the_way(self):
        mine = self.base / 'big'
        mine.mkdir(exist_ok=True)
        self.add('100', comm=b'osu!.exe\n')  # no maps file readable
        self.add('101', comm=b'osu!.exe\n', maps=b'7f00-7f10 r--p 0 fd:01 1  /usr/lib/libc.so\n')  # no osu!.exe image
        self.assertTrue(self.running(install=mine))

    def test_one_unidentifiable_process_is_enough_even_beside_a_known_other_install(self):
        mine, other = self.base / 'big', self.base / 'lite'
        mine.mkdir(exist_ok=True)
        other.mkdir(exist_ok=True)
        self.add('100', comm=b'osu!.exe\n', maps=self.image(other))
        self.add('101', comm=b'osu!.exe\n')
        self.assertTrue(self.running(install=mine))

    def test_missing_proc_fails_closed(self):
        with self.assertRaisesRegex(SafetyError, 'Cannot check /proc'):
            self.running(proc=self.proc / 'does-not-exist')


if __name__ == '__main__':
    unittest.main()
