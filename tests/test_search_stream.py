"""Streaming search on verified human-readable index, no additional cache format."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from osu_tools import cache
from osu_tools.cli import main_search
from osu_tools.database import Beatmap
from osu_tools.search import search_beatmaps
from tests.fixtures import make_osudb, make_collections

A, B = 'a'*32, 'b'*32

class StreamingSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'Songs').mkdir()
        env = patch.dict(os.environ, {'OSU_SONGS': str(root / 'Songs'),
                                     'XDG_DATA_HOME': str(root / 'data')})
        env.start()
        self.addCleanup(env.stop)
        make_osudb(root/'osu!.db', [(A, 0, 7), (B, 3, 4)])
        make_collections(root/'collection.db', [('mania converts', [A, 'f'*32])])
        self.root = root

    def call(self, args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main_search(args + ['--json']), 0)
        return json.loads(out.getvalue())

    def test_streamed_cache_avoids_full_table_and_handles_manual_converts(self):
        first = self.call(['--collection', 'mania converts'])
        self.assertEqual(first['matching_count'], 1)
        self.assertEqual(first['collection_unresolved'], 1)
        self.assertEqual(first['beatmaps'][0]['native_mode_name'], 'std')
        # A warm search consumes JSONL directly and never builds the full
        # mapping or asks the source reader for maps.
        with patch.object(cache, 'cached_beatmaps', side_effect=AssertionError('loaded full mapping')):
            second = self.call(['--collection', 'mania converts', '--mode', 'std'])
        self.assertEqual(second['beatmaps'], first['beatmaps'])

    def test_bad_digest_is_rebuilt_before_results_returned(self):
        self.call(['Song'])
        meta = cache._manifest(cache.index_dir())['beatmaps']
        p = cache.index_dir() / meta['file']
        with p.open('ab') as f:
            f.write(b' \n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self.call(['Song'])
        self.assertEqual(result['matching_count'], 2)
        self.assertIn('rebuilding', err.getvalue())
        self.assertEqual(self.call(['Song'])['matching_count'], 2)

    def test_source_change_rebuilds_and_revalidates(self):
        self.call(['Song'])
        make_osudb(self.root/'osu!.db', [(A, 0, 7)])
        self.assertEqual(self.call(['Song'])['matching_count'], 1)

    def test_dict_generator_same_order_as_existing_mapping(self):
        maps = {
            A: Beatmap(A, 'Other', 'Foo', 'Easy', 0, 7, 100, 200, 'a'),
            B: Beatmap(B, 'Other', 'Foo', 'Hard', 3, 4, 101, 200, 'b'),
        }
        rows = (bm.__dict__ for bm in maps.values())
        self.assertEqual(search_beatmaps(maps, 'Foo'),
                         search_beatmaps(rows, 'Foo'))

if __name__ == '__main__':
    unittest.main()
