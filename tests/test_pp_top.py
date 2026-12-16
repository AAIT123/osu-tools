"""Bounded recent-window pp ranking, deduplication and read-only CLI outputs."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from osu_tools import local_pp
from osu_tools.cli import main_scores
from tests.fixtures import make_osudb, make_scores

A = 'a'*32


def row(date, pp, player='Alice', map_md5=A, mods=0):
    return {'player': player, 'map_md5': map_md5, 'mode': 1,
            'mods_bitmask': mods, 'timestamp_ticks': date,
            'estimated_pp': pp, 'pp_skipped': None, 'map_label': 'Map',
            'mode_name': 'taiko', 'mods': 'NM', 'estimated_stars': 5.0,
            'date_utc': 'test'}


class PPTopTests(unittest.TestCase):
    def test_window_limit_and_correct_pp_dedup(self):
        rows = [row(4, 90), row(3, 110), row(2, 100, player='BOB'),
                row(1, 120, map_md5='b'*32, mods=16)]
        def fake(batch, _maps, **kwargs):
            return list(batch)
        with patch.object(local_pp, 'local_estimates', side_effect=fake) as estimate:
            ranked = local_pp.ranked_recent_estimates(rows, {}, limit=10)
        self.assertEqual([r['estimated_pp'] for r in ranked['scores']], [120, 110, 100])
        self.assertEqual(ranked['evaluated'], 4)
        self.assertEqual(ranked['unique_groups'], 3)
        self.assertEqual(ranked['skipped_count'], 0)
        self.assertEqual(estimate.call_count, 1)
        with patch.object(local_pp, 'local_estimates', side_effect=fake):
            all_plays = local_pp.ranked_recent_estimates(rows, {}, unique=False)
        self.assertEqual([r['estimated_pp'] for r in all_plays['scores']], [120, 110, 100, 90])

    def test_batches_preserve_locator_and_skip_unavailable(self):
        scores = [row(n, n) for n in range(41)]
        scores[0] = dict(scores[0], estimated_pp=None, pp_skipped='missing file')
        batches = []
        def fake(batch, maps, **kw):
            batches.append((len(batch), id(kw['locator'])))
            return batch
        with patch.object(local_pp, 'local_estimates', side_effect=fake):
            report = local_pp.ranked_recent_estimates(scores, {}, limit=5, unique=False)
        self.assertEqual([n for n, _ in batches], [20, 20, 1])
        self.assertEqual(len(set(t for _, t in batches)), 1)
        self.assertEqual(report['skipped_count'], 1)
        self.assertEqual(report['scores'][0]['estimated_pp'], 40)
        with self.assertRaises(ValueError):
            local_pp.ranked_recent_estimates(scores*5, {})

    def test_cli_recent_window_explicit_not_all_time(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root/'Songs').mkdir()
        env = patch.dict(os.environ, {'OSU_SONGS': str(root/'Songs'),
                                     'XDG_DATA_HOME': str(root/'data')})
        env.start(); self.addCleanup(env.stop)
        make_osudb(root/'osu!.db', [(A, 0, 4)])
        make_scores(root/'scores.db', [(A, [(1, 0, 100), (1, 16, 200)])])
        def fake(rows, _maps, **kw):
            return {'evaluated': len(rows), 'estimated': len(rows), 'skipped_count': 0,
                    'unique_groups': len(rows), 'scores': [row(2, 123.0)], 'skipped': []}
        out = io.StringIO()
        with patch.object(local_pp, '_rosu_engine', return_value=object()), \
             patch.object(local_pp, 'ranked_recent_estimates', side_effect=fake), \
             contextlib.redirect_stdout(out):
            self.assertEqual(main_scores(['pp-top', '--window', '1', '--limit', '1',
                                          '--mode', 'taiko', '--json']), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report['matching_count'], 2)
        self.assertEqual(report['window_count'], 1)
        self.assertEqual(report['method'], 'estimated_legacy_pp_recent_window')
        self.assertEqual(report['grouping'], 'player+diff_md5+played_mode+mods_bitmask')

    def test_bad_windows_rejected_and_original_pp_limit_preserved(self):
        for args in (['pp-top', '--window', '201'], ['pp-top', '--window', '0'],
                     ['pp-top', '--limit', '21'], ['recent', '--window', '3']):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    main_scores(args)

if __name__ == '__main__':
    unittest.main()
