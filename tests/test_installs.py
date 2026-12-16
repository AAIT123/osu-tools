"""Named installs, the osupath switch, and tools following the active install."""
import io
import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from osu_tools import installs, paths
from osu_tools.cli import main_doctor, main_switch, run
from osu_tools.installs import InstallError

REPO = Path(__file__).resolve().parent.parent


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.config_dir = self.home / '.local/share/osuconfig'
        self.config_dir.mkdir(parents=True)
        self.pointer = self.config_dir / 'osupath'
        self.big = self.make_install('games/osu-wine/osu!')
        self.lite = self.make_install('osu-lite/osu!')
        self.pointer.write_text(f'{self.big}\n')
        env = {k: v for k, v in os.environ.items()
               if k not in ('OSU_SONGS', 'OSU_PATH_FILE', 'OSU_TOOLS_DIR', 'XDG_CONFIG_HOME')}
        env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / '.config'))
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, value in (('osu_tools.cli._game_running', False), ('osu_tools.installs.running_watchers', [])):
            mocked = patch(target, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def make_install(self, relative):
        folder = self.home / relative
        (folder / 'Songs').mkdir(parents=True)
        (folder / 'osu!.exe').write_bytes(b'MZ')
        return folder

    def switch(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run(lambda: main_switch(list(argv)))
        return code, out.getvalue(), err.getvalue()


class RegistryTests(Base):
    def test_add_and_list_round_trip(self):
        installs.add('big', self.big)
        installs.add('lite', self.lite)
        self.assertEqual(installs.load(), {'big': str(self.big), 'lite': str(self.lite)})

    def test_names_are_validated(self):
        for bad in ('', 'a b', '../x', '-x', 'x' * 65, 'list', 'use', 'add', 'help'):
            with self.subTest(name=bad), self.assertRaises(InstallError):
                installs.add(bad, self.big)
        self.assertEqual(installs.load(), {})

    def test_duplicates_are_refused_by_name_and_by_real_path(self):
        installs.add('big', self.big)
        alias = self.home / 'alias'
        alias.symlink_to(self.big)
        with self.assertRaisesRegex(InstallError, 'already exists'):
            installs.add('big', self.lite)
        with self.assertRaisesRegex(InstallError, "already registered as 'big'"):
            installs.add('same', alias)

    def test_add_requires_an_existing_folder_and_forgives_an_exe_path(self):
        with self.assertRaisesRegex(InstallError, 'not a directory'):
            installs.add('gone', self.home / 'nowhere')
        installs.add('big', self.big / 'osu!.exe')
        self.assertEqual(installs.load()['big'], str(self.big))

    def test_add_notes_a_folder_without_the_game(self):
        empty = self.home / 'empty'
        empty.mkdir()
        self.assertEqual(installs.add('empty', empty), ['no osu!.exe in this folder'])

    def test_remove_forgets_the_name_and_touches_no_files(self):
        installs.add('big', self.big)
        installs.remove('big')
        self.assertEqual(installs.load(), {})
        self.assertTrue(self.big.is_dir())
        self.assertEqual(self.pointer.read_text(), f'{self.big}\n')
        with self.assertRaises(InstallError):
            installs.remove('big')

    def test_a_corrupt_config_is_a_clean_error(self):
        installs.config_file().parent.mkdir(parents=True)
        for junk in ('{not json', '[]', '{"installs": {"a": 1}}', ''):
            installs.config_file().write_text(junk)
            with self.subTest(junk=junk), self.assertRaises(InstallError):
                installs.load()


class ActivationTests(Base):
    def setUp(self):
        super().setUp()
        installs.add('big', self.big)
        installs.add('lite', self.lite)

    def test_activate_points_osupath_at_the_folder(self):
        result = installs.activate('lite')
        self.assertTrue(result.changed)
        self.assertEqual(self.pointer.read_text(), f'{self.lite}\n')
        self.assertEqual(paths.songs_dir(), self.lite / 'Songs')

    def test_the_files_format_is_preserved(self):
        self.pointer.write_text(str(self.big))  # no trailing newline
        installs.activate('lite')
        self.assertEqual(self.pointer.read_text(), str(self.lite))
        self.pointer.write_text(f'{self.big}/osu!.exe\n')  # points at the exe
        installs.activate('big')
        self.assertEqual(self.pointer.read_text(), f'{self.big}/osu!.exe\n')

    def test_a_symlinked_pointer_is_written_through_not_replaced(self):
        real = self.home / 'dotfiles' / 'osupath'
        real.parent.mkdir()
        real.write_text(f'{self.big}\n')
        self.pointer.unlink()
        self.pointer.symlink_to(real)
        installs.activate('lite')
        self.assertTrue(self.pointer.is_symlink())
        self.assertEqual(real.read_text(), f'{self.lite}\n')

    def test_permissions_are_kept_and_no_temp_files_remain(self):
        self.pointer.chmod(0o600)
        installs.activate('lite')
        self.assertEqual(stat.S_IMODE(self.pointer.stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.config_dir.iterdir()), ['osupath'])

    def test_already_active_does_not_rewrite_the_file(self):
        before = self.pointer.stat().st_mtime_ns
        time.sleep(0.01)
        result = installs.activate('big')
        self.assertFalse(result.changed)
        self.assertEqual(self.pointer.stat().st_mtime_ns, before)

    def test_an_unmounted_drive_is_refused_and_nothing_changes(self):
        offline = self.home / 'games-drive' / 'osu!'
        installs.add('offline', offline, check_exists=False)
        with self.assertRaisesRegex(InstallError, 'drive mounted'):
            installs.activate('offline')
        self.assertEqual(self.pointer.read_text(), f'{self.big}\n')

    def test_unknown_name_lists_the_known_ones(self):
        with self.assertRaisesRegex(InstallError, 'known: big, lite'):
            installs.activate('tourney')

    def test_missing_osuconfig_dir_is_refused_without_creating_it(self):
        gone = self.home / 'elsewhere' / 'osupath'
        with patch.dict(os.environ, {'OSU_PATH_FILE': str(gone)}):
            with self.assertRaisesRegex(InstallError, 'OSU_PATH_FILE'):
                installs.activate('lite')
        self.assertFalse(gone.parent.exists())

    def test_a_manual_switch_is_recognised(self):
        self.assertEqual(installs.active(), (self.big, 'big'))
        self.pointer.write_text(f'{self.lite}\n')  # what `cp osupath.lite osupath` does
        self.assertEqual(installs.active(), (self.lite, 'lite'))

    def test_a_symlink_alias_of_the_active_folder_is_recognised(self):
        alias = self.home / 'osu-wine-link'
        alias.symlink_to(self.big.parent)
        self.pointer.write_text(f'{alias}/osu!\n')
        self.assertEqual(installs.active()[1], 'big')

    def test_an_unregistered_active_folder_is_reported_as_such(self):
        other = self.make_install('other/osu!')
        self.pointer.write_text(f'{other}\n')
        self.assertEqual(installs.active(), (other, None))


class ImportTests(Base):
    def test_adopts_osupath_siblings_and_reports_the_rest(self):
        (self.config_dir / 'osupath.big').write_text(f'{self.big}\n')
        (self.config_dir / 'osupath.lite').write_text(f'{self.lite}\n')
        (self.config_dir / 'osupath.empty').write_text('\n')
        (self.config_dir / 'osupath.zdup').write_text(f'{self.big}\n')  # sorts after 'big'
        (self.config_dir / 'osupath.offline').write_text(f'{self.home}/unmounted/osu!\n')
        adopted, skipped = installs.import_siblings()
        self.assertEqual(sorted(adopted), ['big', 'lite', 'offline'])
        self.assertEqual(len(skipped), 2)
        self.assertTrue(any('no path' in line for line in skipped))
        self.assertTrue(any("already registered as 'big'" in line for line in skipped))
        self.assertEqual(self.pointer.read_text(), f'{self.big}\n')  # import never switches


class ResolutionTests(Base):
    def test_precedence_is_explicit_env_then_osupath_then_default(self):
        self.assertEqual((paths.songs_dir(), paths.install_source()), (self.big / 'Songs', 'osupath'))
        with patch.dict(os.environ, {'OSU_SONGS': str(self.lite / 'Songs')}):
            self.assertEqual((paths.songs_dir(), paths.install_source()), (self.lite / 'Songs', 'OSU_SONGS'))
        self.pointer.unlink()
        self.assertEqual((paths.songs_dir(), paths.install_source()),
                         (self.home / '.local/share/osu-wine/osu!/Songs', 'default'))

    def test_a_value_the_launcher_derived_is_not_an_override(self):
        stale = str(self.lite / 'Songs')
        with patch.dict(os.environ, {'OSU_SONGS': stale, 'OSU_SONGS_DERIVED': stale}):
            self.assertEqual((paths.songs_dir(), paths.install_source()), (self.big / 'Songs', 'osupath'))
            self.assertIsNone(installs.override_conflict())
        with patch.dict(os.environ, {'OSU_SONGS': stale, 'OSU_SONGS_DERIVED': str(self.big / 'Songs')}):
            self.assertEqual(paths.install_source(), 'OSU_SONGS')  # user set it to something else

    def test_empty_osu_songs_counts_as_unset(self):
        with patch.dict(os.environ, {'OSU_SONGS': ''}):
            self.assertEqual(paths.songs_dir(), self.big / 'Songs')

    def test_every_root_based_path_follows_the_active_install(self):
        installs.add('lite', self.lite)
        installs.activate('lite')
        self.assertEqual(paths.osu_root(), self.lite)
        self.assertEqual(paths.osu_root() / 'collection.db', self.lite / 'collection.db')

    def test_override_conflict_is_reported_only_when_it_disagrees(self):
        self.assertIsNone(installs.override_conflict())
        with patch.dict(os.environ, {'OSU_SONGS': str(self.big / 'Songs')}):
            self.assertIsNone(installs.override_conflict())
        with patch.dict(os.environ, {'OSU_SONGS': str(self.lite / 'Songs')}):
            self.assertIn('ignore the active install', installs.override_conflict())


class SwitchCommandTests(Base):
    def setUp(self):
        super().setUp()
        installs.add('big', self.big)
        installs.add('lite', self.lite)

    def test_list_marks_the_active_install(self):
        code, out, _ = self.switch()
        self.assertEqual(code, 0)
        self.assertIn(f'* big   {self.big}', out)
        self.assertIn(f'  lite  {self.lite}', out)

    def test_a_bare_name_switches_and_says_so(self):
        code, out, _ = self.switch('lite')
        self.assertEqual(code, 0)
        self.assertIn("Switched to 'lite'", out)
        self.assertEqual(self.switch('current')[1], f'lite: {self.lite}\n')
        self.assertIn('already the active install', self.switch('lite')[1])

    def test_unknown_names_fail_cleanly(self):
        code, _, err = self.switch('tourney')
        self.assertEqual(code, 1)
        self.assertIn("No install named 'tourney'", err)

    def test_a_missing_drive_fails_cleanly_and_keeps_the_old_install(self):
        installs.add('offline', self.home / 'unmounted', check_exists=False)
        code, _, err = self.switch('offline')
        self.assertEqual(code, 1)
        self.assertIn('drive mounted', err)
        self.assertEqual(self.pointer.read_text(), f'{self.big}\n')

    def test_an_unregistered_active_folder_is_flagged_in_the_list(self):
        other = self.make_install('other/osu!')
        self.pointer.write_text(f'{other}\n')
        self.assertIn('(active, not registered', self.switch()[1])

    def test_override_by_osu_songs_is_called_out(self):
        with patch.dict(os.environ, {'OSU_SONGS': str(self.big / 'Songs')}):
            self.assertIn('Warning: $OSU_SONGS', self.switch('lite')[1])

    def test_switching_while_the_game_runs_warns_and_leaves_the_watcher_alone(self):
        with patch('osu_tools.cli._game_running', return_value=True), \
                patch('osu_tools.installs.running_watchers', return_value=[123]), \
                patch('subprocess.run') as stop:
            out = self.switch('lite')[1]
        self.assertIn('keeps its current install until you restart', out)
        stop.assert_not_called()

    def test_a_stale_map_watcher_is_stopped_after_a_switch(self):
        tools = self.home / 'tools'
        tools.mkdir()
        watcher = tools / 'osu-current'
        watcher.write_text('#!/bin/sh\n')
        watcher.chmod(0o755)
        with patch.dict(os.environ, {'OSU_TOOLS_DIR': str(tools)}), \
                patch('osu_tools.installs.running_watchers', return_value=[123]), \
                patch('subprocess.run') as stop:
            out = self.switch('lite')[1]
        stop.assert_called_once_with([str(watcher), 'stop'], check=False)
        self.assertIn('stopped the map watcher', out)

    def test_without_the_helper_installed_the_user_gets_the_command_to_run(self):
        with patch.dict(os.environ, {'OSU_TOOLS_DIR': str(self.home / 'no-tools')}), \
                patch('osu_tools.installs.running_watchers', return_value=[123]):
            self.assertIn('osu current stop', self.switch('lite')[1])

    def test_import_add_remove_commands(self):
        (self.config_dir / 'osupath.tourney').write_text(f'{self.home}/t/osu!\n')
        self.assertIn("Adopted 'tourney'", self.switch('import')[1])
        self.assertIn("Forgot 'tourney'", self.switch('remove', 'tourney')[1])
        self.assertEqual(self.switch('add', 'x', str(self.big))[0], 1)  # same folder as 'big'

    def test_doctor_names_the_active_install(self):
        out = io.StringIO()
        with redirect_stdout(out):
            main_doctor([])
        self.assertIn(f'Game folder: {self.big} (from osupath; active install: big)', out.getvalue())


class DispatcherTests(Base):
    """The bash `osu` launcher hands the active install to tools and the map watcher."""

    def setUp(self):
        super().setUp()
        self.tools = self.home / 'tools'
        self.tools.mkdir()
        self.script(self.tools / 'osu-printenv', 'printf "%s" "${OSU_SONGS-unset}"')

    @staticmethod
    def script(path, body):
        path.write_text(f'#!/bin/sh\n{body}\n')
        path.chmod(0o755)

    def osu(self, *args, **env):
        full = {**os.environ, 'OSU_TOOLS_DIR': str(self.tools), 'XDG_CACHE_HOME': str(self.home / 'cache'), **env}
        return subprocess.run(['bash', str(REPO / 'osu'), *args], env=full, capture_output=True,
                              text=True, check=False)

    def test_tools_follow_the_active_install(self):
        self.assertEqual(self.osu('printenv').stdout, f'{self.big}/Songs')
        self.pointer.write_text(f'{self.lite}\n')
        self.assertEqual(self.osu('printenv').stdout, f'{self.lite}/Songs')

    def test_an_explicit_osu_songs_wins(self):
        self.assertEqual(self.osu('printenv', OSU_SONGS='/custom/Songs').stdout, '/custom/Songs')

    def test_without_an_osupath_file_nothing_is_set(self):
        self.pointer.unlink()
        self.assertEqual(self.osu('printenv').stdout, 'unset')

    def test_the_launch_path_feeds_the_watcher_but_not_the_game(self):
        out = self.home / 'out'
        out.mkdir()
        self.script(self.tools / 'osu-current', f'printf "%s" "${{OSU_SONGS-unset}}" > {out}/watcher.tmp && mv {out}/watcher.tmp {out}/watcher\nsleep 2')
        self.script(self.home / 'fake-osu-wine', f'printf "%s" "${{OSU_SONGS-unset}}" > {out}/game.tmp && mv {out}/game.tmp {out}/game')  # atomic: "exists" means "complete"
        result = self.osu(OSU_LAUNCH_CMD=str(self.home / 'fake-osu-wine'))
        self.assertEqual(result.returncode, 0, result.stderr)
        deadline = time.time() + 5
        while time.time() < deadline and not ((out / 'watcher').exists() and (out / 'game').exists()):
            time.sleep(0.05)
        self.assertEqual((out / 'watcher').read_text(), f'{self.big}/Songs')
        self.assertEqual((out / 'game').read_text(), 'unset')

    def real_tools(self, *args, **env):
        """Run the real scripts, but with a stub osu-current.

        `osu switch` stops running map watchers, so the real osu-current must never be reachable
        from a test: it could stop a watcher belonging to whoever is running the suite.
        """
        sandbox = self.home / 'real-tools'
        if not sandbox.exists():
            sandbox.mkdir()
            for tool in REPO.glob('osu-*'):
                if tool.name != 'osu-current':
                    (sandbox / tool.name).symlink_to(tool)  # python resolves symlinks to find osu_tools
            self.script(sandbox / 'osu-current', 'echo "$1" >> "${STOP_LOG:-/dev/null}"')
        return self.osu(*args, OSU_TOOLS_DIR=str(sandbox), **env)

    def test_switching_stops_a_running_map_watcher_through_the_launcher(self):
        installs.add('big', self.big)
        installs.add('lite', self.lite)
        fake = self.home / 'watching' / 'osu-current'
        fake.parent.mkdir()
        self.script(fake, 'sleep 30')
        # Own session, no inherited pipes: killing just the shell would orphan its `sleep`, which
        # would hold the test runner's stdout open (hanging `| tee` or CI) for 30 seconds.
        watcher = subprocess.Popen([str(fake), 'watch'], start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(watcher.wait)
        self.addCleanup(lambda: os.killpg(watcher.pid, signal.SIGKILL))
        log = self.home / 'stops.log'
        out = self.real_tools('switch', 'lite', STOP_LOG=str(log)).stdout
        self.assertIn('stopped the map watcher', out)
        self.assertEqual(log.read_text().strip(), 'stop')

    def test_switching_through_the_launcher_does_not_blame_the_user_for_osu_songs(self):
        installs.add('big', self.big)
        installs.add('lite', self.lite)
        result = self.real_tools('switch', 'lite')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Switched to 'lite'", result.stdout)
        self.assertNotIn('Warning', result.stdout)
        self.assertEqual(self.pointer.read_text(), f'{self.lite}\n')

    def test_doctor_through_the_launcher_reports_osupath_not_osu_songs(self):
        out = self.real_tools('doctor').stdout
        self.assertIn(f'Game folder: {self.big} (from osupath', out)

    def test_a_real_override_is_still_detected_through_the_launcher(self):
        installs.add('lite', self.lite)
        out = self.real_tools('switch', 'lite', OSU_SONGS='/custom/Songs').stdout
        self.assertIn('Warning: $OSU_SONGS is set to /custom/Songs', out)

    def test_bash_and_python_parse_the_pointer_file_identically(self):
        cases = ['/g/osu!\n', '/g/osu!', '  /g/osu!  \n', '"/g/osu!"\n', "'/g/osu!'\n", '" /g/osu! "\n',
                 '/g/osu!/\n', '/g/osu!//\n', '/g/osu!/osu!.exe\n', '/g/osu!/OSU!.EXE\n', '/g/osu!/osu!.exe/\n',
                 '~/osu!\n', '~\n', '\n\n/g/osu!\nsecond line ignored\n', '/g/osu!\r\n', '', '   \n', '""\n', '"\n']
        pointer = self.home / 'pointer'
        for text in cases:
            with self.subTest(text=text):
                pointer.write_bytes(text.encode())
                expected = paths.parse_install_path(text)
                got = self.osu('printenv', OSU_PATH_FILE=str(pointer)).stdout
                self.assertEqual(got, 'unset' if expected is None else f'{expected}/Songs')


if __name__ == '__main__':
    unittest.main()
