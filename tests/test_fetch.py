"""osu fetch, tested against real local HTTP servers that imitate mirrors, osu!'s website and API.

Nothing here talks to the internet. What these tests cannot establish is whether the real
services behave the way the fakes (and the documentation they are based on) say.
"""
import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from osu_tools import fetch
from osu_tools.api import ApiError, Client
from osu_tools.fetch import (FailureLog, FetchError, Limiter, Mirror, OfficialSource, Options, Run,
                             collection_sets, list_sets, load_mirrors, load_session, local_inventory,
                             main_fetch, played_sets)
from tests.fixtures import make_collections, make_osudb

SECRET = 'S3CRET-session-VALUE'


class Site:
    """A throwaway HTTP server. respond(path, headers) -> (status, headers, body)."""

    def __init__(self, respond):
        self.log, self.respond = [], respond
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'

            def handle_any(self):
                length = int(self.headers.get('Content-Length') or 0)
                if length:
                    self.rfile.read(length)
                seen = {k.lower(): v for k, v in self.headers.items()}
                outer.log.append({'path': self.path, 'headers': seen, 't': time.monotonic()})
                status, headers, body = outer.respond(self.path, seen)
                headers = dict(headers)
                headers.setdefault('Content-Length', str(len(body)))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_any

            def version_string(self):
                return 'fake-server/1'

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def paths(self, prefix=''):
        return [entry['path'] for entry in self.log if entry['path'].startswith(prefix)]


def osz(files=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as bundle:
        for name, data in (files or {'map.osu': b'osu file format v14', 'audio.mp3': b'x' * 64}).items():
            bundle.writestr(name, data)
    return buffer.getvalue()


def mirror_responder(behaviors, default='ok'):
    def respond(path, headers):
        match = re.fullmatch(r'/d/(\d+)(n?)', path)
        if not match:
            return 404, {}, b''
        action = behaviors.get(int(match.group(1)), default)
        if action == 'ok':
            return 200, {'Content-Type': 'application/octet-stream'}, osz()
        if action == '404':
            return 404, {}, b'not here'
        if action == '429':
            return 429, {'Retry-After': '120'}, b''
        if action == '500':
            return 500, {}, b'oops'
        if action == 'html':
            return 200, {'Content-Type': 'text/html'}, b'<html>maintenance</html>'
        if action == 'notzip':
            return 200, {}, b'hello there'
        if action == 'noosu':
            return 200, {}, osz({'audio.mp3': b'x'})
        if action == 'truncated':
            return 200, {'Content-Length': '99999'}, osz()[:40]
        raise AssertionError(action)
    return respond


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / 'osu!'
        self.songs = self.root / 'Songs'
        self.songs.mkdir(parents=True)
        self.scratch = self.root / '.osu-tools-fetch'
        self.scratch.mkdir()
        self.cache = self.home / 'cache'
        env = {k: v for k, v in os.environ.items()
               if not k.startswith('OSU_') and k not in ('XDG_CACHE_HOME', 'XDG_CONFIG_HOME')}
        env.update(HOME=str(self.home), XDG_CACHE_HOME=str(self.cache), XDG_CONFIG_HOME=str(self.home / 'config'))
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lines = []
        self.now = [1_000_000.0]

    def site(self, respond):
        site = Site(respond)
        self.addCleanup(site.close)
        return site

    def mirror(self, site, name='m', interval=0):
        return Mirror(name, site.base + '/d/{id}', site.base + '/d/{id}n', Limiter(interval))

    def clock(self):
        return self.now[0]

    def item(self, set_id=200, artist='Artist', title='Song'):
        return {'id': set_id, 'artist': artist, 'title': title}

    def run_items(self, items, *, mirrors=(), official=None, sources='mirrors', video=False,
                  install_as='folder', **extra):
        options = Options(songs=self.songs, scratch=self.scratch, sources=sources, video=video, workers=1,
                          min_free_gb=0, mirrors=list(mirrors), official=official, clock=self.clock,
                          install_as=install_as, **extra)
        log = FailureLog(self.cache / 'failures.json', clock=self.clock)
        runner = Run(options, log, self.lines.append)
        return runner, log, runner.go(items)


# ---------------------------------------------------------------------------- inventory
class InventoryTests(Base):
    def test_osu_db_and_folder_names_both_count_but_only_while_the_folder_exists(self):
        make_osudb(self.root / 'osu!.db', [('a' * 32, 0, 4), ('b' * 32, 0, 4), ('c' * 32, 0, 4)])
        for name in ('folder 0', 'folder 1', '999 Some - Thing', 'not a set', '12345'):
            (self.songs / name).mkdir()
        ids, beatmaps, note = local_inventory(self.root, self.songs)
        self.assertEqual(ids, {200, 201, 999, 12345})  # 202's folder is gone, so it is missing
        self.assertEqual(len(beatmaps), 3)
        self.assertIsNone(note)

    def test_an_unreadable_database_falls_back_to_folder_names(self):
        (self.root / 'osu!.db').write_bytes(b'garbage')
        (self.songs / '77 A - B').mkdir()
        ids, beatmaps, note = local_inventory(self.root, self.songs)
        self.assertEqual((ids, beatmaps), ({77}, {}))
        self.assertIn('folder names only', note)


# ---------------------------------------------------------------------------- mirrors
class MirrorTests(Base):
    def test_a_download_is_installed_atomically_and_leaves_no_scratch_files(self):
        mirror = self.mirror(self.site(mirror_responder({})))
        _, log, summary = self.run_items([self.item()], mirrors=[mirror])
        self.assertEqual(summary['ok'], 1)
        self.assertTrue((self.songs / '200 Artist - Song' / 'map.osu').is_file())
        self.assertEqual(sorted(p.name for p in self.scratch.iterdir()), [])
        self.assertEqual(log.entries, {})

    def test_it_falls_through_to_the_next_mirror(self):
        bad = self.mirror(self.site(mirror_responder({}, default='404')), 'bad')
        good = self.mirror(self.site(mirror_responder({})), 'good')
        _, _, summary = self.run_items([self.item(200)], mirrors=[bad, good])
        self.assertEqual(summary['ok'], 1)
        self.assertTrue(any('good' in line for line in self.lines))

    def test_a_429_backs_that_mirror_off_by_its_retry_after(self):
        limited = self.mirror(self.site(mirror_responder({}, default='429')), 'limited')
        good = self.mirror(self.site(mirror_responder({})), 'good')
        self.run_items([self.item(200)], mirrors=[limited, good])
        self.assertGreater(limited.limiter.next - limited.limiter.clock(), 100)

    def test_all_mirrors_saying_404_is_unconfirmed_not_gone(self):
        mirror = self.mirror(self.site(mirror_responder({}, default='404')))
        _, log, summary = self.run_items([self.item()], mirrors=[mirror])
        self.assertEqual(summary['ok'], 0)
        self.assertEqual(log.entries['200']['kind'], 'unconfirmed')
        self.assertEqual(log.blocked(200), 'unconfirmed')
        self.now[0] += 86400 + 1  # a day later it is worth another try
        self.assertIsNone(log.blocked(200))

    def test_broken_responses_are_transient_and_install_nothing(self):
        for action in ('500', 'html', 'notzip', 'noosu', 'truncated'):
            with self.subTest(action=action):
                mirror = self.mirror(self.site(mirror_responder({}, default=action)))
                _, log, summary = self.run_items([self.item()], mirrors=[mirror])
                self.assertEqual(summary['ok'], 0)
                self.assertEqual(log.entries['200']['kind'], 'transient')
                self.assertEqual(list(self.songs.iterdir()), [])
                self.assertEqual(list(self.scratch.iterdir()), [])

    def test_transient_failures_are_retried_later_with_growing_waits(self):
        log = FailureLog(None, clock=self.clock)
        log.record(1, 'transient', 'x')
        self.assertEqual(log.blocked(1), 'transient')
        self.now[0] += 1801
        self.assertIsNone(log.blocked(1))
        log.record(1, 'transient', 'x')
        self.now[0] += 1801
        self.assertEqual(log.blocked(1), 'transient')  # second failure waits an hour

    def test_a_mirror_that_keeps_failing_is_benched_and_a_run_with_no_source_stops_cleanly(self):
        broken = self.mirror(self.site(mirror_responder({}, default='500')))
        runner, log, summary = self.run_items([self.item(i) for i in range(200, 208)], mirrors=[broken])
        self.assertEqual(summary['attempted'], 3)  # three strikes, then it is benched
        self.assertIn('unavailable or cooling down', summary['stopped'])
        self.assertEqual(sorted(log.entries), ['200', '201', '202'])  # the rest were never blamed

    def test_a_status_the_mirror_uses_for_missing_sets_counts_as_not_found(self):
        def forbidden(path, headers):
            return 403, {}, b'forbidden'
        mirror = self.mirror(self.site(forbidden))
        mirror.missing = (404, 410, 403)  # as Sayobot does for sets it lacks
        _, log, _ = self.run_items([self.item(i) for i in range(200, 206)], mirrors=[mirror])
        self.assertEqual({e['kind'] for e in log.entries.values()}, {'unconfirmed'})
        self.assertTrue(mirror.usable(self.clock()))  # not benched: it is answering, just without these

    def test_a_mirror_that_refuses_everything_with_403_is_benched_not_blamed_on_the_sets(self):
        mirror = self.mirror(self.site(lambda path, headers: (403, {}, b'blocked')))
        _, log, summary = self.run_items([self.item(i) for i in range(200, 206)], mirrors=[mirror])
        self.assertEqual(summary['attempted'], 3)
        self.assertEqual({e['kind'] for e in log.entries.values()}, {'transient'})
        self.assertIn('unavailable or cooling down', summary['stopped'])

    def test_no_video_runs_skip_mirrors_that_cannot_do_no_video(self):
        site = self.site(mirror_responder({}))
        only_video = self.mirror(site)
        only_video.novideo = None
        _, _, summary = self.run_items([self.item(200)], mirrors=[only_video], video=False)
        self.assertEqual((summary['attempted'], site.log), (0, []))
        self.assertIn('unavailable or cooling down', summary['stopped'])
        _, _, summary = self.run_items([self.item(200)], mirrors=[only_video], video=True)
        self.assertEqual(summary['ok'], 1)

    def test_requests_identify_the_tool(self):
        site = self.site(mirror_responder({}))
        self.run_items([self.item(200)], mirrors=[self.mirror(site)])
        self.assertEqual(site.log[0]['headers']['user-agent'], fetch.UA)

    def test_sets_are_spread_across_the_mirrors_by_id(self):
        sites = [self.site(mirror_responder({})) for _ in range(3)]
        mirrors = [self.mirror(site, f'm{i}') for i, site in enumerate(sites)]
        self.run_items([self.item(i) for i in range(300, 312)], mirrors=mirrors)
        self.assertEqual([len(site.log) for site in sites], [4, 4, 4])

    def test_a_failing_first_choice_falls_through_in_rotation_order(self):
        sites = [self.site(mirror_responder({}, default=d)) for d in ('ok', '404', 'ok')]
        mirrors = [self.mirror(site, f'm{i}') for i, site in enumerate(sites)]
        self.run_items([self.item(301)], mirrors=mirrors)  # 301 % 3 == 1: m1 first, then m2, then m0
        self.assertEqual([len(site.log) for site in sites], [0, 1, 1])

    def limited_pair(self, retry_after=120):
        """Mirror A rate-limits everything; B works. Sleeps are recorded, never performed."""
        sleeps = []
        limited = self.site(lambda path, headers: (429, {'Retry-After': str(retry_after)}, b''))
        good = self.site(mirror_responder({}))
        a = Mirror('a', limited.base + '/d/{id}', limited.base + '/d/{id}n', Limiter(0, sleep=sleeps.append))
        b = Mirror('b', good.base + '/d/{id}', good.base + '/d/{id}n', Limiter(0, sleep=sleeps.append))
        return a, b, limited, good, sleeps

    def test_a_mirror_that_is_backing_off_is_skipped_not_waited_for(self):
        a, b, limited, good, sleeps = self.limited_pair()
        # even ids try mirror A first (id % 2 == 0), so all three would have waited on A's Retry-After
        _, _, summary = self.run_items([self.item(200), self.item(202), self.item(204)], mirrors=[a, b])
        self.assertEqual(summary['ok'], 3)
        self.assertEqual(len(limited.log), 1)  # asked once, then left alone while it backs off
        self.assertEqual(len(good.log), 3)
        self.assertEqual([s for s in sleeps if s > 15], [])

    def test_with_only_one_mirror_a_short_backoff_is_waited_out(self):
        sleeps, calls = [], [0]

        def respond(path, headers):
            calls[0] += 1
            if calls[0] == 1:
                return 429, {'Retry-After': '30'}, b''
            return 200, {}, osz()
        site = self.site(respond)
        only = Mirror('only', site.base + '/d/{id}', site.base + '/d/{id}n', Limiter(0, sleep=sleeps.append))
        _, log, summary = self.run_items([self.item(200), self.item(201)], mirrors=[only])
        self.assertEqual(summary['ok'], 1)  # the first was rate limited, the second waited its turn
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 30, delta=1)

    def test_when_every_mirror_is_backing_off_for_long_the_run_stops_without_blaming_sets(self):
        a, b, limited, good, sleeps = self.limited_pair(retry_after=3000)
        b.video = b.novideo = limited.base + '/d/{id}'  # both mirrors now rate limit
        _, log, summary = self.run_items([self.item(200), self.item(201), self.item(202), self.item(203)], mirrors=[a, b])
        self.assertIn('unavailable or cooling down', summary['stopped'])
        self.assertEqual(sorted(log.entries), ['200'])  # only the set that discovered the limit; the rest were not blamed
        self.assertEqual([s for s in sleeps if s > 600], [])

    def test_a_benched_mirror_is_usable_again_after_its_cooldown(self):
        mirror = self.mirror(self.site(mirror_responder({})))
        for _ in range(3):
            mirror.note_failure(self.clock())
        self.assertFalse(mirror.usable(self.clock()))
        self.now[0] += 1801
        self.assertTrue(mirror.usable(self.clock()))

    def test_unsafe_archive_paths_cannot_escape_the_set_folder(self):
        evil = osz({'map.osu': b'x', '../escaped.txt': b'no', '/abs/escaped.txt': b'no',
                    'sub\\..\\..\\escaped2.txt': b'no'})
        site = self.site(lambda path, headers: (200, {}, evil))
        self.run_items([self.item()], mirrors=[self.mirror(site)])
        self.assertEqual(sorted(p.name for p in self.songs.iterdir()), ['200 Artist - Song'])
        folder = self.songs / '200 Artist - Song'
        outside = [str(p) for p in self.home.rglob('escaped*') if folder not in p.parents]
        self.assertEqual(outside, [])  # sanitised copies may exist inside the set folder, nothing outside it
        self.assertEqual(list(self.scratch.iterdir()), [])
        inside = sorted(str(p.relative_to(self.songs)) for p in self.songs.rglob('*') if p.is_file())
        self.assertTrue(all(name.startswith('200 Artist - Song') for name in inside), inside)

    def test_an_existing_folder_is_never_overwritten(self):
        existing = self.songs / '200 Artist - Song'
        existing.mkdir()
        (existing / 'mine.txt').write_text('keep')
        self.run_items([self.item()], mirrors=[self.mirror(self.site(mirror_responder({})))])
        self.assertEqual((existing / 'mine.txt').read_text(), 'keep')
        self.assertFalse((existing / 'map.osu').exists())

    def test_video_flag_picks_the_url_with_video(self):
        site = self.site(mirror_responder({}))
        self.run_items([self.item(200)], mirrors=[self.mirror(site)], video=True)
        self.run_items([self.item(201)], mirrors=[self.mirror(site)], video=False)
        self.assertEqual(site.paths(), ['/d/200', '/d/201n'])

    def test_budgets_and_disk_floor_stop_between_batches(self):
        site = self.site(mirror_responder({}))
        items = [self.item(i) for i in range(300, 315)]
        _, _, summary = self.run_items(items, mirrors=[self.mirror(site)], max_gb=1e-9)
        self.assertEqual(summary['attempted'], 10)  # one batch, then the budget is spent
        self.assertIn('GB budget', summary['stopped'])
        options = Options(songs=self.songs, scratch=self.scratch, min_free_gb=10 ** 9,
                          mirrors=[self.mirror(site)], workers=1)
        summary = Run(options, FailureLog(None), self.lines.append).go(items)
        self.assertEqual(summary['attempted'], 0)
        self.assertIn('GB free', summary['stopped'])


class OszHandOverTests(Base):
    """The default: the verified .osz goes into Songs and osu! imports it itself."""

    def corrupt_osz(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_STORED) as bundle:
            bundle.writestr('map.osu', b'osu file format v14')
            bundle.writestr('audio.mp3', b'A' * 200)
        return buffer.getvalue().replace(b'A' * 200, b'B' * 100 + b'C' * 100)  # same length, wrong CRC

    def test_the_archive_is_placed_in_songs_untouched(self):
        mirror = self.mirror(self.site(mirror_responder({})))
        _, _, summary = self.run_items([self.item()], mirrors=[mirror], install_as='osz')
        self.assertEqual(summary['ok'], 1)
        self.assertEqual([p.name for p in self.songs.iterdir()], ['200 Artist - Song.osz'])
        self.assertEqual((self.songs / '200 Artist - Song.osz').read_bytes(), osz())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_archives_osu_could_not_import_are_rejected_before_they_reach_songs(self):
        cases = {'not a zip': mirror_responder({}, default='notzip'),
                 'no .osu inside': mirror_responder({}, default='noosu'),
                 'corrupt member': lambda path, headers: (200, {}, self.corrupt_osz())}
        for label, responder in cases.items():
            with self.subTest(label):
                _, log, summary = self.run_items([self.item()], mirrors=[self.mirror(self.site(responder))],
                                                 install_as='osz')
                self.assertEqual(summary['ok'], 0)
                self.assertEqual(log.entries['200']['kind'], 'transient')
                self.assertEqual(list(self.songs.iterdir()), [])
        self.assertIn('corrupt file in archive', log.entries['200']['detail'])

    def test_an_existing_archive_or_unpacked_folder_is_left_alone(self):
        mirror = self.mirror(self.site(mirror_responder({})))
        (self.songs / '200 Artist - Song.osz').write_bytes(b'already here')
        (self.songs / '201 Artist - Song').mkdir()
        self.run_items([self.item(200), self.item(201)], mirrors=[mirror], install_as='osz')
        self.assertEqual((self.songs / '200 Artist - Song.osz').read_bytes(), b'already here')
        self.assertEqual(sorted(p.name for p in self.songs.iterdir()), ['200 Artist - Song.osz', '201 Artist - Song'])

    def test_a_download_cut_short_is_detected_by_its_length(self):
        mirror = self.mirror(self.site(mirror_responder({}, default='truncated')))
        _, log, _ = self.run_items([self.item()], mirrors=[mirror], install_as='osz')
        self.assertIn('cut short', log.entries['200']['detail'])

    def test_pending_archives_count_as_already_wanted(self):
        for name in ('123 Artist - Title.osz', '456.osz', 'junk.osz', '789 Not Ours.txt'):
            (self.songs / name).write_bytes(b'x')
        ids, _, _ = local_inventory(self.root, self.songs)
        self.assertEqual(ids, {123, 456})


class ThrottleTests(Base):
    def test_a_shared_cap_spaces_out_chunks(self):
        clock, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
        throttle = fetch.Throttle(1000, clock=lambda: clock[0], sleep=sleep)
        for _ in range(4):
            throttle.consume(1000)  # 1000 bytes at 1000 B/s: one second each
        self.assertEqual(sleeps, [1.0, 1.0, 1.0])  # the first chunk is free, then one second apiece

    def test_idle_time_is_not_banked_into_a_burst(self):
        clock, sleeps = [0.0], []
        throttle = fetch.Throttle(1000, clock=lambda: clock[0], sleep=sleeps.append)
        throttle.consume(1000)
        clock[0] = 100.0  # a long pause
        throttle.consume(1000)
        throttle.consume(1000)
        self.assertEqual(sleeps, [1.0])  # only the second chunk after the pause waits

    def test_real_downloads_are_slowed_to_the_cap(self):
        body = osz({'map.osu': b'x', 'audio.mp3': b'A' * 200_000})
        site = self.site(lambda path, headers: (200, {}, body))
        started = time.monotonic()
        _, _, summary = self.run_items([self.item()], mirrors=[self.mirror(site)], install_as='osz',
                                       throttle=fetch.Throttle(300_000))
        self.assertEqual(summary['ok'], 1)
        self.assertGreater(time.monotonic() - started, (len(body) - 64 * 1024) / 300_000 * 0.8)


# ---------------------------------------------------------------------------- official
class OfficialTests(Base):
    def setUp(self):
        super().setUp()
        self.files = self.site(lambda path, headers: (200, {}, osz()))

        def website(path, headers):
            match = re.fullmatch(r'/beatmapsets/(\d+)/download(\?noVideo=1)?', path)
            if not match:
                return 404, {}, b''
            set_id = match.group(1)
            if headers.get('cookie') != f'osu_session={SECRET}':
                return 401, {}, b'log in'
            if headers.get('referer') != f'{self.web.base}/beatmapsets/{set_id}':
                return 200, {'Content-Type': 'text/html'}, b'<html>no referer</html>'
            if self.web_mode == '404':
                return 404, {}, b''
            if self.web_mode == '429':
                return 429, {}, b''
            return 302, {'Location': f'{self.files.base}/files/{set_id}.osz'}, b''
        self.web_mode = 'ok'
        self.web = self.site(website)

    def official(self, session=SECRET, **kwargs):
        kwargs.setdefault('interval', 0)
        return OfficialSource(session, base=self.web.base, **kwargs)

    def test_the_cookie_and_referer_go_to_the_website_and_never_to_the_file_server(self):
        _, _, summary = self.run_items([self.item()], official=self.official(), sources='official')
        self.assertEqual(summary['ok'], 1)
        website_request = self.web.log[0]
        self.assertEqual(website_request['headers']['cookie'], f'osu_session={SECRET}')
        self.assertEqual(website_request['path'], '/beatmapsets/200/download?noVideo=1')
        self.assertEqual(len(self.files.log), 1)
        for name, value in self.files.log[0]['headers'].items():
            self.assertNotIn(SECRET, value, name)
        self.assertNotIn('cookie', self.files.log[0]['headers'])
        self.assertNotIn('referer', self.files.log[0]['headers'])

    def test_with_video_omits_the_novideo_flag(self):
        self.run_items([self.item()], official=self.official(), sources='official', video=True)
        self.assertEqual(self.web.log[0]['path'], '/beatmapsets/200/download')

    def test_a_rejected_session_disables_official_and_the_run_falls_back_to_mirrors(self):
        mirror = self.mirror(self.site(mirror_responder({})))
        official = self.official(session='wrong')
        _, _, summary = self.run_items([self.item(200), self.item(201)], official=official,
                                       mirrors=[mirror], sources='official-first')
        self.assertEqual(summary['ok'], 2)
        self.assertEqual(len(self.web.log), 1)  # asked once, then left alone
        self.assertTrue(official.disabled)
        self.assertTrue(any('session may have expired' in line for line in self.lines))

    def test_a_web_page_instead_of_a_download_is_an_auth_failure(self):
        site = self.site(lambda path, headers: (200, {'Content-Type': 'text/html'}, b'<html>login</html>'))
        official = OfficialSource(SECRET, base=site.base, interval=0)
        with self.assertRaises(fetch.Failure) as caught:
            official.download(200, False, self.scratch / 'x.osz')
        self.assertEqual(caught.exception.kind, 'auth')

    def test_404_from_the_logged_in_site_means_gone_but_from_mirrors_alone_it_does_not(self):
        self.web_mode = '404'
        _, log, _ = self.run_items([self.item()], official=self.official(), sources='official')
        self.assertEqual(log.entries['200']['kind'], 'gone')
        self.assertEqual(log.blocked(200), 'gone')
        self.now[0] += 10 ** 7
        self.assertEqual(log.blocked(200), 'gone')  # permanent until --retry-failed

    def test_a_429_stops_official_for_the_run_and_mirrors_take_over(self):
        self.web_mode = '429'
        mirror = self.mirror(self.site(mirror_responder({})))
        official = self.official()
        _, _, summary = self.run_items([self.item(200), self.item(201)], official=official,
                                       mirrors=[mirror], sources='official-first')
        self.assertEqual(summary['ok'], 2)
        self.assertEqual(len(self.web.log), 1)
        self.assertTrue(any('limiting this account' in line for line in self.lines))

    def test_official_only_with_a_dead_session_stops_instead_of_marking_everything_failed(self):
        _, log, summary = self.run_items([self.item(i) for i in range(200, 205)],
                                         official=self.official(session='wrong'), sources='official')
        self.assertEqual(len(log.entries), 1)  # the one that discovered the problem
        self.assertIn('unavailable', summary['stopped'])

    def test_a_redirect_to_another_scheme_is_refused(self):
        site = self.site(lambda path, headers: (302, {'Location': 'https://files.invalid/x.osz'}, b''))
        with self.assertRaises(fetch.Failure) as caught:
            OfficialSource(SECRET, base=site.base, interval=0).download(1, False, self.scratch / 'x.osz')
        self.assertEqual(caught.exception.kind, 'invalid')

    def test_the_session_value_never_appears_in_any_output(self):
        self.run_items([self.item()], official=self.official(), sources='official')
        self.run_items([self.item(201)], official=self.official(session='wrong'), sources='official')
        self.assertFalse([line for line in self.lines if SECRET in line])

    def test_the_hourly_cap_and_spacing_survive_restarts(self):
        history = self.cache / 'official.json'
        now = [5000.0]

        def source():
            return OfficialSource(SECRET, base=self.web.base, interval=10, per_hour=2, history=history,
                                  clock=lambda: now[0], sleep=lambda s: None)
        first = source()
        self.assertTrue(first.acquire(block=False))
        self.assertFalse(first.acquire(block=False))  # spaced out
        now[0] += 10
        self.assertTrue(first.acquire(block=False))
        now[0] += 10
        self.assertFalse(source().acquire(block=False))  # a fresh process still knows: 2 this hour
        now[0] += 3600
        self.assertTrue(source().acquire(block=False))

    def test_session_loading(self):
        self.assertIsNone(load_session())
        for text in (SECRET, f'osu_session={SECRET}', f'a=1; osu_session={SECRET}; b=2', f'  {SECRET}\n'):
            with self.subTest(text=text), patch.dict(os.environ, {'OSU_SESSION': text}):
                self.assertEqual(load_session(), SECRET)
        with patch.dict(os.environ, {'OSU_SESSION': 'two words here'}):
            with self.assertRaises(FetchError) as caught:
                load_session()
            self.assertNotIn('two words', str(caught.exception))
        path = self.home / 'config' / 'osu-tools' / 'session'
        path.parent.mkdir(parents=True)
        path.write_text(SECRET)
        path.chmod(0o644)
        with self.assertRaisesRegex(FetchError, 'chmod 600'):
            load_session()
        path.chmod(0o600)
        self.assertEqual(load_session(), SECRET)


# ------------------------------------------------------------------------------ selectors
class ApiBase(Base):
    def setUp(self):
        super().setUp()
        os.environ.update(OSU_API_CLIENT_ID='1', OSU_API_CLIENT_SECRET='s')
        self.search_pages = {
            None: ([('2026-06-10', 1), ('2026-05-01', 2)], 'c2'),
            'c2': ([('2026-02-01', 3), ('2025-12-30', 4)], 'c3'),
            'c3': ([('2025-01-01', 5)], None),
        }
        self.flaky = [0]
        self.api = self.site(self.respond)
        self.client = Client(base=self.api.base)

    def respond(self, path, headers):
        url = urllib.parse.urlparse(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == '/oauth/token':
            return 200, {}, json.dumps({'access_token': 't', 'expires_in': 3600}).encode()
        if url.path == '/api/v2/beatmapsets/search':
            if self.flaky[0] > 0:
                self.flaky[0] -= 1
                return 429, {}, b''
            sets, cursor = self.search_pages[query.get('cursor_string')]
            body = {'beatmapsets': [{'id': i, 'artist': f'A{i}', 'title': f'T{i}', 'ranked_date': f'{d}T00:00:00Z'}
                                    for d, i in sets], 'cursor_string': cursor, 'total': 5}
            return 200, {}, json.dumps(body).encode()
        if url.path == '/api/v2/users/someone/osu':
            return 200, {}, json.dumps({'id': 7, 'username': 'someone'}).encode()
        if url.path == '/api/v2/users/7/beatmapsets/most_played':
            pages = {0: [301, 301, 302]}
            ids = pages.get(int(query['offset']), [])
            return 200, {}, json.dumps([{'count': 5, 'beatmapset': {'id': i, 'artist': 'P', 'title': f'p{i}'}}
                                        for i in ids]).encode()
        if url.path == '/api/v2/beatmaps/lookup':
            if query['checksum'] == 'f' * 32:
                return 200, {}, json.dumps({'beatmapset_id': 401, 'beatmapset':
                                            {'id': 401, 'artist': 'L', 'title': 'looked up'}}).encode()
            return 404, {}, b'{}'
        return 404, {}, b'{}'


class SelectorTests(ApiBase):
    def test_listing_follows_the_cursor_through_every_page(self):
        items = list_sets(self.client, 'ranked', None, delay=0, sleep=lambda s: None)
        self.assertEqual([i['id'] for i in items], [1, 2, 3, 4, 5])
        self.assertEqual(len(self.api.paths('/api/v2/beatmapsets/search')), 3)

    def test_listing_stops_paging_once_older_than_the_cutoff(self):
        items = list_sets(self.client, 'ranked', '2026-01-01', delay=0, sleep=lambda s: None)
        self.assertEqual([i['id'] for i in items], [1, 2, 3])
        self.assertEqual(len(self.api.paths('/api/v2/beatmapsets/search')), 2)  # page 3 never requested

    def test_requests_start_at_least_the_delay_apart_whatever_the_latency(self):
        clock, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
        pacer = Limiter(1.2, clock=lambda: clock[0], sleep=sleep)
        list_sets(self.client, 'ranked', None, pacer=pacer)
        self.assertEqual(len(sleeps), 2)  # three pages: the first is free, the others each wait a full delay
        played_sets(self.client, 'someone', pacer=pacer)
        self.assertEqual(len(sleeps), 5)  # then the user lookup and two pages, still one delay apart
        for waited in sleeps:
            self.assertAlmostEqual(waited, 1.2)

    def test_a_pacer_is_shared_by_listings_and_lookups_in_one_run(self):
        clock, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
        pacer = Limiter(2.0, clock=lambda: clock[0], sleep=sleep)
        collection = SimpleNamespace(hashes=['f' * 32, 'e' * 32])
        collection_sets(self.client, collection, {}, {}, pacer=pacer)
        list_sets(self.client, 'ranked', '2026-01-01', pacer=pacer)
        self.assertEqual(len(sleeps), 3)  # 2 lookups + 2 pages is 4 requests, 3 gaps, all a full delay
        for waited in sleeps:
            self.assertAlmostEqual(waited, 2.0)

    def test_progress_reports_the_total_so_an_eta_can_be_shown(self):
        seen = []
        list_sets(self.client, 'ranked', None, delay=0, sleep=lambda s: None,
                  progress=lambda n, total=None: seen.append((n, total)))
        self.assertEqual(seen[0], (2, 5))
        self.assertEqual(seen[-1], (5, 5))

    def test_rate_limited_pages_are_retried(self):
        self.flaky[0] = 2
        waits = []
        items = list_sets(self.client, 'ranked', None, delay=0, sleep=waits.append)
        self.assertEqual(len(items), 5)
        self.assertEqual(waits[:2], [2, 4])

    def test_missing_credentials_fail_at_once_without_retrying(self):
        for name in ('OSU_API_CLIENT_ID', 'OSU_API_CLIENT_SECRET'):
            os.environ.pop(name)
        waits = []
        with self.assertRaises(ApiError):
            list_sets(Client(base=self.api.base), 'ranked', None, sleep=waits.append)
        self.assertEqual(waits, [])

    def test_played_sets_are_deduplicated_and_paging_ends_on_an_empty_batch(self):
        items = played_sets(self.client, 'someone', delay=0, sleep=lambda s: None)
        self.assertEqual([i['id'] for i in items], [301, 302])

    def test_collection_resolves_known_maps_offline_and_looks_up_the_rest_once(self):
        known = SimpleNamespace(beatmapset_id=900, artist='K', title='known')
        beatmaps = {'a' * 32: known, 'b' * 32: SimpleNamespace(beatmapset_id=0, artist='', title='')}
        collection = SimpleNamespace(hashes=['A' * 32, 'f' * 32, 'e' * 32, 'b' * 32])
        cache = {}
        items, unresolved = collection_sets(self.client, collection, beatmaps, cache, delay=0, sleep=lambda s: None)
        self.assertEqual([i['id'] for i in items], [900, 401])
        self.assertEqual(unresolved, 2)  # 'e..' and the entry osu! itself has no set for
        lookups = len(self.api.paths('/api/v2/beatmaps/lookup'))
        self.assertEqual(lookups, 3)  # 'f', 'e' and 'b' (b has no set id, so it asks)
        collection_sets(self.client, collection, beatmaps, cache, delay=0, sleep=lambda s: None)
        self.assertEqual(len(self.api.paths('/api/v2/beatmaps/lookup')), lookups)  # all remembered


# ---------------------------------------------------------------------------------- mirrors config
class MirrorConfigTests(Base):
    def test_defaults_are_valid_https_templates(self):
        mirrors = load_mirrors(1.5)
        self.assertEqual([m.name for m in mirrors], ['hinai', 'osudirect', 'sayobot', 'beatconnect'])
        self.assertTrue(all(m.url(123, True).startswith('https://') for m in mirrors))
        by_name = {m.name: m for m in mirrors}
        self.assertEqual(by_name['hinai'].url(123, False),
                         'https://mirror.hinamizawa.ai/d/123?redirect=true&no_video=true')
        self.assertEqual(by_name['osudirect'].url(123, False), 'https://osu.direct/api/d/123?noVideo=1')
        self.assertIn(403, by_name['sayobot'].missing)
        self.assertFalse(by_name['beatconnect'].supports(False))  # no known no-video form: skipped, not guessed
        self.assertTrue(by_name['beatconnect'].supports(True))

    def test_the_user_agent_names_the_tool_and_where_to_find_it(self):
        self.assertRegex(fetch.UA, r'^osu-tools/[\d.]+ \(\+https://github\.com/')

    def test_mirrors_can_be_chosen_by_name(self):
        self.assertEqual([m.name for m in load_mirrors(0, names=['sayobot', 'hinai'])], ['hinai', 'sayobot'])
        with self.assertRaisesRegex(FetchError, 'Unknown mirror.*nerinyan.*available: beatconnect, hinai'):
            load_mirrors(0, names=['nerinyan'])

    def test_a_config_file_replaces_the_defaults_and_is_validated(self):
        config = self.home / 'mirrors.json'
        good = [{'name': 'mine', 'video': 'https://m.example/d/{id}', 'novideo': 'https://m.example/d/{id}n'}]
        config.write_text(json.dumps(good))
        self.assertEqual([m.name for m in load_mirrors(0, config=config)], ['mine'])
        bad_cases = {
            'plain http': [{**good[0], 'video': 'http://m.example/d/{id}'}],
            'no placeholder': [{**good[0], 'novideo': 'https://m.example/d/'}],
            'missing video url': [{'name': 'x'}],
            'bad missing list': [{**good[0], 'missing': ['abc']}],
            'duplicate name': good + good,
            'empty list': [],
        }
        for label, entries in bad_cases.items():
            with self.subTest(label), self.assertRaises(FetchError):
                config.write_text(json.dumps(entries))
                load_mirrors(0, config=config)

    def test_optional_fields_in_a_config_file(self):
        config = self.home / 'mirrors.json'
        config.write_text(json.dumps([{'name': 'm', 'video': 'https://m.example/{id}', 'novideo': None,
                                       'missing': [403]}]))
        (mirror,) = load_mirrors(0, config=config)
        self.assertEqual((mirror.novideo, mirror.missing), (None, (404, 410, 403)))

    def test_loopback_http_is_allowed_for_local_testing_only(self):
        config = self.home / 'mirrors.json'
        config.write_text(json.dumps([{'name': 'l', 'video': 'http://127.0.0.1:9/d/{id}',
                                       'novideo': 'http://localhost:9/d/{id}n'}]))
        self.assertEqual(len(load_mirrors(0, config=config)), 1)


# ---------------------------------------------------------------------------------------- the CLI
class CommandTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.mirror_site = self.site(mirror_responder({}))
        config = self.home / 'config' / 'osu-tools'
        config.mkdir(parents=True)
        (config / 'mirrors.json').write_text(json.dumps([{
            'name': 'fake', 'video': self.mirror_site.base + '/d/{id}',
            'novideo': self.mirror_site.base + '/d/{id}n'}]))
        patcher = patch('osu_tools.safety.game_is_running', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, *argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main_fetch(['--songs', str(self.songs), '--delay', '0', '--api-delay', '0', '--min-free-gb', '0', *argv],
                              client=self.client, out=self.lines.append)
        return code, '\n'.join(self.lines)

    def parser_error(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            main_fetch(['--songs', str(self.songs), *argv], client=self.client)
        return err.getvalue()

    def test_it_will_not_guess_what_you_want(self):
        self.assertIn('choose what to get', self.parser_error())
        self.assertIn('--year or --since', self.parser_error('--ranked'))
        self.assertIn('2026-06-01', self.parser_error('--ranked', '--since', 'June'))

    def test_the_dry_run_listing_is_paced_by_api_delay(self):
        main_fetch(['--songs', str(self.songs), '--ranked', '--all-time', '--dry-run', '--api-delay', '0.25'],
                   client=self.client, out=self.lines.append)
        starts = [entry['t'] for entry in self.api.log if entry['path'].startswith('/api/v2/beatmapsets/search')]
        self.assertEqual(len(starts), 3)
        gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
        self.assertTrue(all(gap >= 0.22 for gap in gaps), gaps)

    def test_combined_selectors_share_one_request_budget(self):
        make_collections(self.root / 'collection.db', [('Farm', ['f' * 32])])
        main_fetch(['--songs', str(self.songs), '--ranked', '--all-time', '--collection', 'Farm', '--dry-run',
                    '--api-delay', '0.25'], client=self.client, out=self.lines.append)
        api = [e for e in self.api.log if e['path'].startswith(('/api/v2/beatmapsets/search', '/api/v2/beatmaps/lookup'))]
        self.assertEqual([e['path'].split('?')[0] for e in api[-2:]],
                         ['/api/v2/beatmapsets/search', '/api/v2/beatmaps/lookup'])
        gaps = [b['t'] - a['t'] for a, b in zip(api, api[1:], strict=False)]
        self.assertTrue(all(gap >= 0.22 for gap in gaps), gaps)  # including the gap between the two selectors

    def test_a_delay_faster_than_osu_asks_for_is_warned_about(self):
        _, text = self.fetch('--ranked', '--all-time', '--dry-run', '--api-delay', '0.5')
        self.assertIn('stay under 60 requests a minute', text)
        self.lines.clear()  # the listing is cached now, so a run at the default delay makes no API calls
        main_fetch(['--songs', str(self.songs), '--ranked', '--all-time', '--dry-run'],
                   client=self.client, out=self.lines.append)
        self.assertNotIn('stay under 60', '\n'.join(self.lines))

    def test_the_default_api_delay_is_within_the_documented_limit(self):
        self.assertGreaterEqual(fetch._parser().parse_args(['--probe']).api_delay, 1.0)

    def test_dry_run_reports_and_downloads_nothing(self):
        (self.songs / '1 A1 - T1').mkdir()
        code, text = self.fetch('--ranked', '--year', '2026', '--dry-run')
        self.assertEqual(code, 0)
        self.assertIn('wanted: 3 | already have: 1 | to download: 2', text)
        self.assertEqual(self.mirror_site.log, [])
        self.assertEqual(sorted(p.name for p in self.songs.iterdir()), ['1 A1 - T1'])

    def test_the_listing_is_cached_between_runs(self):
        self.fetch('--ranked', '--year', '2026', '--dry-run')
        searches = len(self.api.paths('/api/v2/beatmapsets/search'))
        self.fetch('--ranked', '--year', '2026', '--dry-run')
        self.assertEqual(len(self.api.paths('/api/v2/beatmapsets/search')), searches)
        self.fetch('--ranked', '--year', '2026', '--dry-run', '--refresh')
        self.assertGreater(len(self.api.paths('/api/v2/beatmapsets/search')), searches)

    def test_end_to_end_download_then_nothing_left_to_do(self):
        code, _ = self.fetch('--ranked', '--year', '2026', '--install-as', 'folder')
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in self.songs.iterdir()),
                         ['1 A1 - T1', '2 A2 - T2', '3 A3 - T3'])
        self.assertTrue((self.songs / '1 A1 - T1' / 'map.osu').is_file())
        requests = len(self.mirror_site.log)
        self.lines.clear()
        code, text = self.fetch('--ranked', '--year', '2026', '--install-as', 'folder')
        self.assertIn('to download: 0', text)
        self.assertEqual(len(self.mirror_site.log), requests)

    def test_limit_caps_the_number_of_sets(self):
        self.fetch('--ranked', '--year', '2026', '--limit', '1')
        self.assertEqual(len(list(self.songs.iterdir())), 1)

    def test_it_refuses_while_osu_is_running_unless_forced(self):
        with patch('osu_tools.safety.game_is_running', return_value=True):
            with self.assertRaisesRegex(FetchError, 'appears to be running'):
                self.fetch('--ranked', '--year', '2026')
            self.assertEqual(self.mirror_site.log, [])
            code, _ = self.fetch('--ranked', '--year', '2026', '--force')
        self.assertEqual(code, 0)

    def test_dry_run_is_allowed_while_osu_is_running(self):
        with patch('osu_tools.safety.game_is_running', return_value=True):
            self.assertEqual(self.fetch('--ranked', '--year', '2026', '--dry-run')[0], 0)

    def test_official_source_without_a_session_explains_how_to_set_one_up(self):
        with self.assertRaisesRegex(FetchError, 'OSU_SESSION'):
            self.fetch('--ranked', '--year', '2026', '--source', 'official')

    def test_a_collection_downloads_only_what_is_missing(self):
        make_osudb(self.root / 'osu!.db', [('a' * 32, 0, 4)])
        (self.songs / 'folder 0').mkdir()  # set 200 is present
        make_collections(self.root / 'collection.db', [('Farm', ['a' * 32, 'f' * 32, 'e' * 32])])
        code, text = self.fetch('--collection', 'Farm', '--install-as', 'folder')
        self.assertEqual(code, 0)
        self.assertIn('wanted: 2 | already have: 1 | to download: 1', text)
        self.assertIn('not on osu! anymore: 1', text)
        self.assertTrue((self.songs / '401 L - looked up').is_dir())
        with self.assertRaisesRegex(FetchError, "No collection named 'Nope' \\(found: Farm\\)"):
            self.fetch('--collection', 'Nope')

    def test_failures_are_remembered_and_not_retried_straight_away(self):
        self.mirror_site.respond = mirror_responder({}, default='404')
        self.fetch('--ranked', '--year', '2026')
        first = len(self.mirror_site.log)
        self.assertGreater(first, 0)
        self.lines.clear()
        _, text = self.fetch('--ranked', '--year', '2026')
        self.assertIn('to download: 0', text)
        self.assertIn('waiting for retry/unavailable: 3', text)
        self.assertEqual(len(self.mirror_site.log), first)
        self.lines.clear()
        self.fetch('--ranked', '--year', '2026', '--retry-failed')
        self.assertGreater(len(self.mirror_site.log), first)

    def test_status_summarises_remembered_failures(self):
        self.mirror_site.respond = mirror_responder({}, default='404')
        self.fetch('--ranked', '--year', '2026')
        self.lines.clear()
        self.assertEqual(main_fetch(['--status'], out=self.lines.append), 0)
        self.assertIn('unconfirmed: 3', self.lines)

    def test_two_runs_cannot_overlap_but_a_dead_ones_lock_is_taken_over(self):
        lock = self.scratch / 'lock'
        lock.write_text(str(os.getpid()))
        with self.assertRaisesRegex(FetchError, 'Another osu fetch is running'):
            self.fetch('--ranked', '--year', '2026')
        dead = subprocess.Popen(['true'])
        dead.wait()
        lock.write_text(str(dead.pid))
        self.assertEqual(self.fetch('--ranked', '--year', '2026')[0], 0)
        self.assertFalse(lock.exists())  # released afterwards

    def test_default_run_hands_osz_files_to_osu_and_a_rerun_sees_them_as_pending(self):
        code, text = self.fetch('--ranked', '--year', '2026')
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in self.songs.iterdir()),
                         ['1 A1 - T1.osz', '2 A2 - T2.osz', '3 A3 - T3.osz'])
        self.assertNotIn('F5', text)
        self.assertIn('3 .osz file(s) are waiting in Songs as downloaded', text)
        self.assertIn('no osu! database was touched', text)
        self.assertIn('as osz files | 3 parallel | speed: no cap', text)
        requests = len(self.mirror_site.log)
        self.lines.clear()
        _, text = self.fetch('--ranked', '--year', '2026')
        self.assertIn('already have: 3 | to download: 0', text)
        self.assertEqual(len(self.mirror_site.log), requests)

    def test_the_target_install_and_the_speed_cap_are_announced(self):
        from osu_tools import installs
        installs.add('big', self.root)
        _, text = self.fetch('--ranked', '--year', '2026', '--max-mbps', '8', '--workers', '2')
        self.assertIn(f'Target: {self.songs} (install: big)', text)
        self.assertIn('2 parallel | speed: 8 Mbit/s', text)

    def test_leftover_partial_files_from_a_killed_run_are_cleaned_up(self):
        (self.songs / '.9 Old - Run.osz.part').write_bytes(b'half')
        self.fetch('--ranked', '--year', '2026', '--limit', '1')
        self.assertFalse((self.songs / '.9 Old - Run.osz.part').exists())

    def test_the_game_check_is_install_aware_at_start_and_repeated_during_the_run(self):
        seen = []

        def running(install=None):
            seen.append(install)
            return False
        with patch('osu_tools.safety.game_is_running', side_effect=running):
            self.fetch('--ranked', '--year', '2026')
        self.assertGreaterEqual(len(seen), 2)  # once to start, then before each batch
        self.assertTrue(all(Path(i) == self.root for i in seen))

    def test_the_run_stops_when_osu_is_started_from_this_install_mid_run(self):
        calls = [0]

        def running(install=None):
            calls[0] += 1
            return calls[0] >= 3  # fine at the start and for the first batch, then osu! opens
        self.search_pages = {None: ([('2026-06-10', i) for i in range(1, 16)], None)}
        with patch('osu_tools.safety.game_is_running', side_effect=running):
            code, text = self.fetch('--ranked', '--year', '2026', '--workers', '1', '--install-as', 'folder')
        self.assertEqual(code, 2)
        self.assertIn('osu! was started from this install', text)
        self.assertEqual(len(list(self.songs.iterdir())), 10)  # one batch of ten, then it stopped

    def test_probe_reports_each_source_without_installing_anything(self):
        code, text = self.fetch('--probe')
        self.assertEqual(code, 0)
        self.assertRegex(text, r'fake\s+set 39804: http 200 from 127\.0\.0\.1: zip')
        self.assertIn('-> works', text)
        self.assertEqual(list(self.songs.iterdir()), [])

    def test_probe_samples_the_local_library_and_sends_plain_requests(self):
        for name in ('50 A - B', '60 A - B', '70 A - B'):
            (self.songs / name).mkdir()
        self.fetch('--probe')
        self.assertEqual(self.mirror_site.paths(), ['/d/50n', '/d/60n', '/d/70n'])
        self.assertTrue(all('range' not in entry['headers'] for entry in self.mirror_site.log))


class ProbeDiagnosisTests(Base):
    def probe(self, mirror, video=False):
        from osu_tools.fetch import probe
        lines = []
        probe([mirror], None, [1, 2, 3], video, lines.append)
        return '\n'.join(lines)

    def test_a_working_mirror(self):
        text = self.probe(self.mirror(self.site(mirror_responder({}))))
        self.assertIn('-> works', text)
        self.assertNotIn('for 1 of', text)

    def test_every_sample_missing_points_at_a_dead_url_or_service(self):
        text = self.probe(self.mirror(self.site(mirror_responder({}, default='404'))))
        self.assertIn("says 'not found' for every sample", text)

    def test_partial_success_is_reported_as_such(self):
        text = self.probe(self.mirror(self.site(mirror_responder({2: '404', 3: '500'}))))
        self.assertIn('works for 1 of 3', text)

    def test_a_refusal_shows_the_status_server_and_message(self):
        site = self.site(lambda path, headers: (403, {}, b'<html>Just a moment...</html>'))
        text = self.probe(self.mirror(site))
        self.assertIn('http 403 [fake-server/1] "<html>Just a moment...</html>"', text)
        self.assertIn('no sample worked', text)

    def test_a_mirror_whose_missing_status_is_403_is_diagnosed_as_missing_not_blocked(self):
        mirror = self.mirror(self.site(lambda path, headers: (403, {}, b'')))
        mirror.missing = (404, 410, 403)
        self.assertIn("says 'not found' for every sample", self.probe(mirror))

    def test_a_non_zip_answer_is_called_out(self):
        text = self.probe(self.mirror(self.site(mirror_responder({}, default='notzip'))))
        self.assertIn('NOT a zip', text)

    def test_a_mirror_without_a_no_video_form_is_skipped(self):
        mirror = self.mirror(self.site(mirror_responder({})))
        mirror.novideo = None
        self.assertIn('skipped: no no-video URL', self.probe(mirror, video=False))


if __name__ == '__main__':
    unittest.main()
