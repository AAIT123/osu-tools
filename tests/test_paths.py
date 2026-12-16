import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from osu_tools import paths


class PathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        clean = {k: v for k, v in os.environ.items()
                 if k not in ('OSU_SONGS', 'OSU_CURRENT_STATE', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME')}
        env = patch.dict(os.environ, {**clean, 'HOME': str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_defaults_live_under_home(self):
        self.assertEqual(paths.songs_dir(), self.home / '.local/share/osu-wine/osu!/Songs')
        self.assertEqual(paths.osu_root(), self.home / '.local/share/osu-wine/osu!')
        self.assertEqual(paths.cache_dir(), self.home / '.cache/osu-tools')
        self.assertEqual(paths.config_dir(), self.home / '.config/osu-tools')

    def test_environment_overrides_support_a_literal_tilde(self):
        os.environ.update(OSU_SONGS='~/games/osu!/Songs', OSU_CURRENT_STATE='~/state',
                          XDG_CACHE_HOME='~/c', XDG_CONFIG_HOME='~/cfg')
        self.assertEqual(paths.osu_root(), self.home / 'games/osu!')
        self.assertEqual(paths.state_file(), self.home / 'state')
        self.assertEqual(paths.cache_dir(), self.home / 'c/osu-tools')
        self.assertEqual(paths.config_dir(), self.home / 'cfg/osu-tools')

    def test_current_map_returns_the_tracked_file(self):
        beatmap = self.home / 'map.osu'
        beatmap.write_text('x')
        os.environ['OSU_CURRENT_STATE'] = str(self.home / 'state')
        (self.home / 'state').write_text(f'{beatmap}\n')
        self.assertEqual(paths.current_map(), beatmap)

    def test_current_map_explains_a_missing_state_file(self):
        os.environ['OSU_CURRENT_STATE'] = str(self.home / 'absent')
        with self.assertRaisesRegex(FileNotFoundError, 'No tracked beatmap'):
            paths.current_map()

    def test_current_map_explains_a_stale_state_file(self):
        os.environ['OSU_CURRENT_STATE'] = str(self.home / 'state')
        (self.home / 'state').write_text(str(self.home / 'deleted.osu'))
        with self.assertRaisesRegex(FileNotFoundError, 'no longer present'):
            paths.current_map()


if __name__ == '__main__':
    unittest.main()
