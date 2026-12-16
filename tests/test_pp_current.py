"""Current-formula diagnostics / opt-in API comparisons (all offline mock tests)."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from osu_tools.api import Client, ApiError
from osu_tools.database import Beatmap
from osu_tools.local_pp import attach_official, engine_status
from osu_tools.cli import main_scores

MD5 = 'a'*32
MAP = Beatmap(MD5, 'Artist', 'Title', 'Oni', 1, 4, 123, 234, 'folder')


def score(**kwargs):
    result = {'map_md5': MD5, 'online_score_id': 456, 'mode': 1,
              'mods_bitmask': 16, 'player': 'Alice', 'estimated_pp': 111.0,
              'estimated_stars': 7.2, 'score': 23456}
    result.update(kwargs)
    return result


class MockOfficial:
    def __init__(self):
        self.attribute_calls = []
        self.score_calls = []
        self.reply = {'attributes': {'star_rating': 7.8}}
        self.score = {'id': 456, 'beatmap': {'id': 123},
                      'user': {'username': 'Alice'}, 'pp': 190.67}

    def beatmap_attributes(self, beatmap_id, mode, mods):
        self.attribute_calls.append((beatmap_id, mode, mods))
        return self.reply

    def official_score(self, sid, mode):
        self.score_calls.append((sid, mode))
        return self.score


class CurrentFormulaTests(unittest.TestCase):
    def test_old_published_engine_not_described_as_current(self):
        meta = engine_status()
        self.assertFalse(meta['current_online_formula_verified'])
        self.assertIn('July 2026', meta['notice'])

    def test_authoritative_online_is_separate_from_local_estimate(self):
        client = MockOfficial()
        rows = [score(), score(online_score_id=0), score()]
        attach_official(rows, {MD5: MAP}, client=client)
        self.assertEqual(rows[0]['official_pp'], 190.67)
        self.assertEqual(rows[0]['official_stars'], 7.8)
        self.assertEqual(rows[0]['estimated_pp'], 111.0)
        self.assertEqual(client.attribute_calls, [(123, 'taiko', 16)])
        self.assertEqual(client.score_calls, [(456, 'taiko'), (456, 'taiko')])
        self.assertIsNone(rows[1]['official_pp'])
        self.assertIn('not submitted', rows[1]['official_note'])

    def test_mismatching_identity_never_adopts_online_pp(self):
        for key, val in [('id', 999), ('beatmap', {'id': 999}),
                         ('user', {'username': 'Bob'}),
                         ('mode', 'mania'), ('beatmap', {'id': 123, 'checksum': 'b'*32})]:
            client = MockOfficial()
            client.score = dict(client.score, **{key: val})
            row = score()
            attach_official([row], {MD5: MAP}, client=client)
            self.assertIsNone(row['official_pp'])
            self.assertIn('does not match', row['official_note'])

    def test_failures_and_local_only_are_not_guessed(self):
        client = MockOfficial()
        client.score = None
        rows = [score(), score(map_md5='f'*32), score(online_score_id=0)]
        attach_official(rows, {MD5: MAP}, client=client)
        self.assertIn('not found', rows[0]['official_note'])
        self.assertIn('beatmap ID', rows[1]['official_note'])
        self.assertIsNone(rows[2]['official_pp'])

    def test_post_payload_is_auth_scoped_and_only_identifiers(self):
        client = Client(token='test-token')
        seen = []
        def request(r):
            seen.append(r)
            return {'attributes': {'star_rating': 6}}
        with patch.object(client, '_request', side_effect=request):
            response = client.beatmap_attributes(123, 'taiko', 16)
        self.assertEqual(response['attributes']['star_rating'], 6)
        self.assertEqual(seen[0].get_method(), 'POST')
        self.assertEqual(json.loads(seen[0].data), {'ruleset': 'taiko', 'mods': 16})
        self.assertEqual(seen[0].get_header('Authorization'), 'Bearer test-token')
        self.assertNotIn('Alice', seen[0].data.decode())

    def test_no_api_request_without_flag_and_invalid_flag_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (['pp-top', '--official'], ['pp', '--official'],
                         ['recent', '--official']):
                with self.assertRaises(SystemExit):
                    main_scores(args)
        with patch.object(Client, 'post', side_effect=AssertionError('network accessed')):
            self.assertIsInstance(engine_status(), dict)

if __name__ == '__main__':
    unittest.main()
