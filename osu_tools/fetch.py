"""Download missing beatmapsets into a Songs folder: opt-in, rate-limited and resumable.

Two independent questions, answered separately:
  what to get   selectors: ranked/loved sets since a date, a player's most played,
                a collection's missing maps
  where from    sources:   public mirrors, and/or osu!'s own website using your logged-in
                session cookie (the way Collection Manager does it)

Nothing here downloads unless asked to, and failures are never permanent on weak evidence:
a mirror that answers 404 may simply be down or rate limiting.
"""
import argparse
import http.client
import json
import os
import re
import shutil
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import paths
from .api import ApiError
from .binary import FormatError
from .database import load_beatmaps, load_collections

UA = 'osu-tools/0.2 (+https://github.com/AAIT123/osu-tools)'
OFFICIAL_BASE = 'https://osu.ppy.sh'
HOUR = 3600
SOFT_WAIT = 15   # a mirror busier than this many seconds is skipped while another is ready
HARD_WAIT = 600  # if even the soonest mirror is further away than this, stop rather than sleep
MAX_UNPACKED = 4 * 1024 ** 3
MAX_MEMBERS = 10_000
FOLDER_ID = re.compile(r'(\d+)(?: |$)')
OSZ_ID = re.compile(r'(\d+)(?: |\.osz$)', re.IGNORECASE)
LOOPBACK = ('127.0.0.1', 'localhost', '::1')

# From each service's own documentation (December 2026), not tested by us against the live
# services: `osu fetch --probe` checks them, and ~/.config/osu-tools/mirrors.json replaces them.
# "novideo": null means the mirror has no no-video form, so it is skipped for no-video runs.
# "missing": extra HTTP statuses that mean "I do not have this set" (404 and 410 always do).
DEFAULT_MIRRORS = [
    # hinai picks the right source per map (osu.direct for ranked/loved, a video specialist for
    # maps with video) and redirects there, so the file bytes do not pass through its servers.
    {'name': 'hinai', 'video': 'https://mirror.hinamizawa.ai/d/{id}?redirect=true',
     'novideo': 'https://mirror.hinamizawa.ai/d/{id}?redirect=true&no_video=true'},
    {'name': 'osudirect', 'video': 'https://osu.direct/api/d/{id}',
     'novideo': 'https://osu.direct/api/d/{id}?noVideo=1'},
    {'name': 'sayobot', 'video': 'https://txy1.sayobot.cn/beatmaps/download/full/{id}',
     'novideo': 'https://txy1.sayobot.cn/beatmaps/download/novideo/{id}', 'missing': [403]},
    {'name': 'beatconnect', 'video': 'https://beatconnect.io/b/{id}', 'novideo': None},
]


class FetchError(ValueError):
    """A user-correctable problem; printed without a traceback."""


class Failure(Exception):
    """One failed attempt from one source. kind: notfound, ratelimited, unavailable, invalid, auth."""

    def __init__(self, kind, detail, retry_after=None):
        super().__init__(f'{kind}: {detail}')
        self.kind, self.detail, self.retry_after = kind, detail, retry_after


# ------------------------------------------------------------------ small utilities
def _atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(data, indent=1), encoding='utf-8')
    os.replace(temporary, path)


def _load_json(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


class Limiter:
    """Minimum spacing between requests to one host; widened by backoff()."""

    def __init__(self, interval, *, clock=time.monotonic, sleep=time.sleep):
        self.interval, self.clock, self.sleep = interval, clock, sleep
        self.next, self.lock = 0.0, threading.Lock()

    def wait(self):
        with self.lock:
            now = self.clock()
            slot = max(self.next, now)
            self.next = slot + self.interval
        if slot > now:
            self.sleep(slot - now)

    def backoff(self, seconds):
        with self.lock:
            self.next = max(self.next, self.clock() + seconds)

    def available_in(self):
        """Seconds until a request could start now (0 when it can start at once)."""
        with self.lock:
            return max(0.0, self.next - self.clock())


class Throttle:
    """One bandwidth cap shared by every download: paces them together to `rate` bytes/second."""

    def __init__(self, rate, *, clock=time.monotonic, sleep=time.sleep):
        self.rate, self.clock, self.sleep = float(rate), clock, sleep
        self.next, self.lock = 0.0, threading.Lock()

    def consume(self, nbytes):
        with self.lock:
            now = self.clock()
            start = max(self.next, now)
            self.next = start + nbytes / self.rate
        if start > now:
            self.sleep(start - now)


# ---------------------------------------------------------------------------- sources
@dataclass
class Mirror:
    name: str
    video: str
    novideo: str | None
    limiter: Limiter
    missing: tuple = (404, 410)
    fails: int = 0
    disabled_until: float = 0.0

    def supports(self, video):
        return video or self.novideo is not None

    def url(self, set_id, video):
        return (self.video if video else self.novideo).format(id=set_id)

    def usable(self, now):
        return now >= self.disabled_until

    def note_failure(self, now, threshold=3, cooldown=1800):
        self.fails += 1
        if self.fails >= threshold:
            self.disabled_until = now + cooldown
            self.fails = 0

    def note_success(self):
        self.fails = 0


def _check_template(name, template):
    parsed = urllib.parse.urlparse(template)
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in LOOPBACK):
        raise FetchError(f"mirror '{name}': only https URLs are allowed ({template})")
    if '{id}' not in template:
        raise FetchError(f"mirror '{name}': URL needs an {{id}} placeholder ({template})")


def load_mirrors(interval, *, config=None, names=None, clock=time.monotonic, sleep=time.sleep):
    config = config if config is not None else paths.config_dir() / 'mirrors.json'
    entries = DEFAULT_MIRRORS
    if config.is_file():
        entries = _load_json(config, None)
        if not isinstance(entries, list) or not entries:
            raise FetchError(f'{config} must be a non-empty JSON list of '
                             '{"name", "video", "novideo"} objects')
    mirrors, seen = [], set()
    for entry in entries:
        try:
            name, video = str(entry['name']), str(entry['video'])
            novideo = entry.get('novideo')
            extra = tuple(int(code) for code in entry.get('missing', []))
        except (TypeError, KeyError, ValueError, AttributeError) as exc:
            raise FetchError(f'{config}: each mirror needs a name and a video URL '
                             '(optional: novideo, missing: [status codes])') from exc
        if name in seen:
            raise FetchError(f"mirror '{name}' is listed twice")
        seen.add(name)
        _check_template(name, video)
        if novideo is not None:
            novideo = str(novideo)
            _check_template(name, novideo)
        mirrors.append(Mirror(name, video, novideo, Limiter(interval, clock=clock, sleep=sleep),
                              missing=(404, 410) + extra))
    if names:
        unknown = [n for n in names if n not in seen]
        if unknown:
            raise FetchError(f"Unknown mirror(s) {', '.join(unknown)}; available: {', '.join(sorted(seen))}")
        mirrors = [m for m in mirrors if m.name in names]
    return mirrors


def load_session():
    """The osu_session cookie value from $OSU_SESSION or ~/.config/osu-tools/session (chmod 600)."""
    value = os.environ.get('OSU_SESSION')
    if not value:
        filename = paths.config_dir() / 'session'
        if not filename.is_file():
            return None
        if os.name == 'posix' and filename.stat().st_mode & (stat.S_IRGRP | stat.S_IROTH):
            raise FetchError(f'{filename} is readable by other users; chmod 600 it first')
        value = filename.read_text(encoding='utf-8')
    found = re.search(r'osu_session=([^;\s]+)', value)
    token = found.group(1) if found else value.strip()
    if not token or re.search(r'[\s;]', token):
        raise FetchError('The session setting has no usable osu_session value '
                         '(paste just the cookie value, or the Cookie header containing it)')
    return token


class OfficialSource:
    """osu!'s own download endpoint, using your logged-in session.

    Account safety comes first: requests are spaced out and capped per hour, the cap survives
    restarts (an account ban does not reset when a script does), and the cookie is only ever
    sent to `base`, never to the file server the download redirects to.
    """
    name = 'official'

    def __init__(self, session, *, base=OFFICIAL_BASE, interval=21.0, per_hour=150, history=None,
                 clock=time.time, sleep=time.sleep):
        self.session, self.base = session, base.rstrip('/')
        self.interval, self.per_hour = interval, per_hour
        self.history_path = history
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()
        self.next_ok = 0.0
        stamps = _load_json(history, []) if history else []
        self.stamps = sorted(float(x) for x in stamps if isinstance(x, (int, float)))
        self.disabled = None  # reason, once the site refused us
        self._announced = 0.0

    def _prune(self, now):
        self.stamps = [t for t in self.stamps if t > now - HOUR]

    def wait_time(self):
        now = self.clock()
        self._prune(now)
        spacing = max(0.0, self.next_ok - now)
        window = 0.0 if len(self.stamps) < self.per_hour else self.stamps[0] + HOUR - now
        return max(spacing, window)

    def acquire(self, block):
        """Reserve one request. Returns False instead of waiting when block is false."""
        while True:
            with self.lock:
                wait = self.wait_time()
                if wait <= 0:
                    now = self.clock()
                    self.stamps.append(now)
                    self.next_ok = now + self.interval
                    if self.history_path:
                        _atomic_json(self.history_path, self.stamps)
                    return True
            if not block or self.disabled:
                return False
            if wait > 60 and self.clock() - self._announced > 600:
                self._announced = self.clock()
                print(f'official: waiting {wait / 60:.0f} min for the hourly limit '
                      f'({self.per_hour}/hour, kept across runs to protect your account)', flush=True)
            self.sleep(min(wait, 30))

    def download(self, set_id, video, dest, timeout=180, throttle=None):
        page = f'{self.base}/beatmapsets/{set_id}'
        request = urllib.request.Request(page + '/download' + ('' if video else '?noVideo=1'),
                                         headers={'User-Agent': UA, 'Referer': page})
        request.add_unredirected_header('Cookie', f'osu_session={self.session}')
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            response = opener.open(request, timeout=60)
        except urllib.error.HTTPError as exc:
            code, location = exc.code, exc.headers.get('Location')
            retry = _retry_after(exc)
            exc.close()
            if code in (301, 302, 303, 307, 308) and location:
                target = urllib.parse.urljoin(request.full_url, location)
                if urllib.parse.urlparse(target).scheme != urllib.parse.urlparse(self.base).scheme:
                    raise Failure('invalid', 'download redirected to a different scheme') from None
                _stream(urllib.request.Request(target, headers={'User-Agent': UA}), dest, timeout, throttle=throttle)
                return
            raise _http_failure(code, retry) from None
        except (OSError, http.client.HTTPException) as exc:
            raise Failure('unavailable', type(exc).__name__) from exc
        with response:
            if 'html' in response.headers.get('Content-Type', '').lower():
                raise Failure('auth', 'got a web page instead of a download '
                                      '(session expired, or the site refused the request)')
            _copy(response, dest, throttle)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _retry_after(error):
    try:
        return max(1, min(int(error.headers.get('Retry-After', 60)), HOUR))
    except (TypeError, ValueError):
        return 60


def _http_failure(code, retry_after=None, *, missing=(404, 410), blocked_kind='auth'):
    if code in missing:
        return Failure('notfound', f'http {code}')
    if code == 429:
        return Failure('ratelimited', 'http 429', retry_after or 60)
    if code in (401, 403):
        return Failure(blocked_kind, f'http {code}')
    return Failure('unavailable', f'http {code}')


def _copy(response, dest, throttle=None):
    expected = response.headers.get('Content-Length')
    written = 0
    try:
        with open(dest, 'wb') as handle:
            while chunk := response.read(64 * 1024):
                if throttle:
                    throttle.consume(len(chunk))
                handle.write(chunk)
                written += len(chunk)
    except (OSError, http.client.HTTPException) as exc:
        raise Failure('unavailable', type(exc).__name__) from exc
    if expected and expected.isdigit() and written != int(expected):
        raise Failure('unavailable', f'download cut short ({written} of {expected} bytes)')


def _stream(request, dest, timeout, *, missing=(404, 410), blocked_kind='auth', throttle=None):
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            _copy(response, dest, throttle)
    except urllib.error.HTTPError as exc:
        retry = _retry_after(exc)
        exc.close()
        raise _http_failure(exc.code, retry, missing=missing, blocked_kind=blocked_kind) from None
    except (OSError, http.client.HTTPException) as exc:
        raise Failure('unavailable', type(exc).__name__) from exc


def download_via_mirror(mirror, set_id, video, dest, timeout=180, throttle=None):
    mirror.limiter.wait()
    request = urllib.request.Request(mirror.url(set_id, video), headers={'User-Agent': UA})
    try:
        _stream(request, dest, timeout, missing=mirror.missing, blocked_kind='blocked', throttle=throttle)
    except Failure as failure:
        if failure.kind == 'ratelimited':
            mirror.limiter.backoff(failure.retry_after or 60)
        raise
    if not zipfile.is_zipfile(dest):
        raise Failure('invalid', 'not a zip file')


# --------------------------------------------------------------------- what we have
def local_inventory(osu_root, songs):
    """(set ids present, md5->Beatmap from osu!.db, note). Both folder names and osu!.db count,
    and an osu!.db entry only counts while its folder still exists."""
    names, ids = set(), set()
    with os.scandir(songs) as entries:
        for entry in entries:
            if entry.is_dir():
                names.add(entry.name)
                found = FOLDER_ID.match(entry.name)
                if found:
                    ids.add(int(found.group(1)))
            elif entry.name.lower().endswith('.osz'):  # handed over, not imported yet
                found = OSZ_ID.match(entry.name)
                if found:
                    ids.add(int(found.group(1)))
    database = Path(osu_root) / 'osu!.db'
    if not database.is_file():
        return ids, {}, None
    try:
        _, _, beatmaps = load_beatmaps(database)
    except (OSError, FormatError, ValueError) as exc:
        return ids, {}, f'osu!.db unreadable ({exc}); using folder names only'
    ids |= {b.beatmapset_id for b in beatmaps.values() if b.beatmapset_id > 0 and b.folder_name in names}
    return ids, beatmaps, None


# --------------------------------------------------------------------- what to get
def api_get(client, path, params=None, *, sleep=time.sleep, tries=6):
    client.token()  # missing credentials fail at once instead of being retried
    for attempt in range(tries):
        try:
            return client.get(path, params)
        except ApiError as exc:
            retryable = exc.status in (429, 500, 502, 503, 504) or exc.status is None
            if not retryable or attempt == tries - 1:
                raise
            sleep(min(60, 2 * 2 ** attempt))


def _item(data):
    return {'id': int(data['id']), 'artist': data.get('artist') or '', 'title': data.get('title') or ''}


def list_sets(client, status, since, *, delay=1.2, sleep=time.sleep, pacer=None,
              progress=lambda n, total=None: None):
    """Sets with this status, newest first. Stops paging once results are older than `since`
    (YYYY-MM-DD), since the listing is sorted by ranked date. Requests start at least `delay`
    seconds apart (osu! asks API clients to stay under 60 per minute)."""
    pacer = pacer or Limiter(delay, sleep=sleep)
    items, cursor = [], None
    while True:
        pacer.wait()
        params = {'s': status, 'sort': 'ranked_desc', 'nsfw': 'true'}
        if cursor:
            params['cursor_string'] = cursor
        data = api_get(client, 'beatmapsets/search', params, sleep=sleep) or {}
        batch = data.get('beatmapsets') or []
        older = False
        for entry in batch:
            date = (entry.get('ranked_date') or '')[:10]
            if since and date and date < since:
                older = True
                break
            items.append(_item(entry))
        progress(len(items), data.get('total'))
        cursor = data.get('cursor_string')
        if older or not batch or not cursor:
            return items


def played_sets(client, user, *, delay=1.2, sleep=time.sleep, pacer=None):
    pacer = pacer or Limiter(delay, sleep=sleep)
    pacer.wait()
    info = client.user(user)
    if not info:
        raise FetchError(f"No osu! user named '{user}'")
    seen, items, offset = set(), [], 0
    for _ in range(1000):
        pacer.wait()
        batch = api_get(client, f"users/{info['id']}/beatmapsets/most_played",
                        {'limit': 100, 'offset': offset}, sleep=sleep) or []
        if not batch:
            break
        for entry in batch:
            data = entry.get('beatmapset') or entry
            if data.get('id') and data['id'] not in seen:
                seen.add(data['id'])
                items.append(_item(data))
        offset += len(batch)
    return items


def collection_sets(client, collection, beatmaps, lookup_cache, *, delay=1.2, sleep=time.sleep, pacer=None):
    """(sets, unresolved count). Maps osu! already knows resolve offline; the rest are looked up
    by checksum once and remembered in lookup_cache (md5 -> info, or 0 for 'not on osu!')."""
    pacer = pacer or Limiter(delay, sleep=sleep)
    items, seen, unresolved = [], set(), 0
    for raw in collection.hashes:
        md5 = raw.lower()
        known = beatmaps.get(md5)
        info = None
        if known and known.beatmapset_id > 0:
            info = {'id': known.beatmapset_id, 'artist': known.artist, 'title': known.title}
        elif md5 in lookup_cache:
            info = lookup_cache[md5] or None
        else:
            pacer.wait()
            data = api_get(client, 'beatmaps/lookup', {'checksum': md5}, sleep=sleep)
            owner = (data or {}).get('beatmapset') or {}
            set_id = (data or {}).get('beatmapset_id') or owner.get('id')
            if set_id:
                info = {'id': int(set_id), 'artist': owner.get('artist') or '', 'title': owner.get('title') or ''}
            lookup_cache[md5] = info or 0
        if not info:
            unresolved += 1
        elif info['id'] not in seen:
            seen.add(info['id'])
            items.append(info)
    return items, unresolved


# ------------------------------------------------------------------ failure memory
class FailureLog:
    """Why sets failed, and when it is worth trying again.

    transient    rate limits, 5xx, network, bad archives: retry in 30 minutes, growing
    unconfirmed  every mirror said 404: they may be down or lack it, retry daily for a week
    gone         the official site, logged in, said 404: believed permanent
    """

    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        data = _load_json(path, {}) if path else {}
        self.entries = data if isinstance(data, dict) else {}

    def record(self, set_id, kind, detail):
        entry = self.entries.get(str(set_id), {})
        attempts = int(entry.get('attempts', 0)) + 1
        now = self.clock()
        wait = {'transient': 1800 * min(attempts, 8), 'unconfirmed': 86400 * min(attempts, 7)}.get(kind)
        self.entries[str(set_id)] = {'kind': kind, 'detail': detail, 'attempts': attempts,
                                     'next_try': None if wait is None else now + wait}

    def clear(self, set_id):
        self.entries.pop(str(set_id), None)

    def blocked(self, set_id):
        """None if the set may be tried now, else its failure kind."""
        entry = self.entries.get(str(set_id))
        if not entry:
            return None
        retry_at = entry.get('next_try')
        if retry_at is not None and retry_at <= self.clock():
            return None
        return entry.get('kind', 'transient')

    def save(self):
        if self.path:
            _atomic_json(self.path, self.entries)


def classify(failures):
    kinds = {f.kind for _, f in failures}
    if kinds == {'notfound'}:
        return 'gone' if any(name == 'official' for name, _ in failures) else 'unconfirmed'
    return 'transient'


# ------------------------------------------------------------------------- install
def folder_name(item):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', f"{item['id']} {item['artist']} - {item['title']}").strip(' .')
    return name.encode('utf-8')[:200].decode('utf-8', errors='ignore').strip(' .')


def _member_name(info):
    """zipfile decodes names without the UTF-8 flag as cp437; undo that for CJK names."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode('cp437')
    except UnicodeEncodeError:
        return name
    for encoding in ('utf-8', 'cp932', 'gbk'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return name


def check_archive(archive):
    """Raise Failure unless this is a sound beatmap archive. Reads every member, because an .osz
    that osu! cannot import can leave its import screen stuck."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) > MAX_MEMBERS:
                raise Failure('invalid', 'archive has too many files')
            if sum(info.file_size for info in members) > MAX_UNPACKED:
                raise Failure('invalid', 'archive unpacks to an unreasonable size')
            if not any(info.filename.lower().endswith('.osu') for info in members):
                raise Failure('invalid', 'archive has no .osu files')
            broken = bundle.testzip()
            if broken:
                raise Failure('invalid', f'corrupt file in archive: {broken}')
    except zipfile.BadZipFile as exc:
        raise Failure('invalid', f'bad zip: {exc}') from exc
    except (RuntimeError, NotImplementedError) as exc:
        raise Failure('invalid', f'unsupported archive: {exc}') from exc


def install_osz(archive, item, songs, scratch):
    """Hand the verified .osz to osu! by placing it in Songs, where the game imports it on its own."""
    check_archive(archive)
    final = songs / (folder_name(item) + '.osz')
    if final.exists() or (songs / folder_name(item)).exists():
        return 'present'
    staging = songs / f'.{final.name}.part'  # same folder, so the final rename is atomic
    try:
        shutil.move(str(archive), str(staging))
        os.rename(staging, final)
    except OSError as exc:
        staging.unlink(missing_ok=True)
        raise Failure('unavailable', f'could not place it in Songs: {exc}') from exc
    return 'new'


def install(archive, item, songs, scratch):
    """Unpack to a staging folder, then move it into Songs in one rename. Returns 'new'/'present'."""
    stage = scratch / f"stage-{item['id']}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        has_osu, budget = False, MAX_UNPACKED
        try:
            with zipfile.ZipFile(archive) as bundle:
                members = bundle.infolist()
                if len(members) > MAX_MEMBERS:
                    raise Failure('invalid', 'archive has too many files')
                for info in members:
                    if info.is_dir():
                        continue
                    parts = [p for p in _member_name(info).replace('\\', '/').split('/') if p not in ('', '.', '..')]
                    if not parts:
                        continue
                    target = stage.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.open(info) as source, open(target, 'wb') as out:
                        while chunk := source.read(1024 * 1024):
                            budget -= len(chunk)
                            if budget < 0:
                                raise Failure('invalid', 'archive unpacks to an unreasonable size')
                            out.write(chunk)
                    has_osu = has_osu or target.suffix.lower() == '.osu'
        except zipfile.BadZipFile as exc:
            raise Failure('invalid', f'bad zip: {exc}') from exc
        except OSError as exc:
            raise Failure('unavailable', f'unpack failed: {exc}') from exc
        if not has_osu:
            raise Failure('invalid', 'archive has no .osu files')
        final = songs / folder_name(item)
        if final.exists():
            return 'present'
        try:
            os.rename(stage, final)
        except OSError:
            shutil.move(str(stage), str(final))
        return 'new'
    finally:
        shutil.rmtree(stage, ignore_errors=True)


class RunLock:
    """One fetch at a time per install; a lock left by a dead process is taken over."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    pid = int(self.path.read_text())
                    os.kill(pid, 0)
                except (ValueError, ProcessLookupError, OSError) as exc:
                    if isinstance(exc, PermissionError):
                        raise FetchError(f'Another osu fetch is running (pid {pid})') from None
                    self.path.unlink(missing_ok=True)
                    continue
                raise FetchError(f'Another osu fetch is running (pid {pid})') from None
            with os.fdopen(descriptor, 'w') as handle:
                handle.write(str(os.getpid()))
            return self
        raise FetchError(f'Could not take the lock at {self.path}')

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


# ----------------------------------------------------------------------- execution
@dataclass
class Options:
    songs: Path
    scratch: Path
    sources: str = 'mirrors'          # mirrors | official | official-first
    video: bool = False
    workers: int = 3
    min_free_gb: float = 30.0
    max_gb: float = 0.0
    max_sets: int = 0
    mirrors: list = field(default_factory=list)
    official: object = None
    clock: object = time.monotonic
    install_as: str = 'osz'            # osz: hand the archive to osu!; folder: unpack it ourselves
    throttle: object = None
    game_check: object = None          # callable: is osu! now running from this install?


@dataclass
class Outcome:
    item: dict
    status: str                        # ok | failed | skipped
    source: str = ''
    size: int = 0
    kind: str = ''
    detail: str = ''


class Run:
    def __init__(self, options, log, out=print):
        self.o, self.log, self.out = options, log, out
        self.stop = threading.Event()
        self.note_lock = threading.Lock()
        self.stop_reason = ''

    def say(self, text):
        with self.note_lock:
            self.out(text)

    def order(self, item):
        mirrors = self.o.mirrors
        k = item['id'] % len(mirrors) if mirrors else 0
        rotated = mirrors[k:] + mirrors[:k]
        if self.o.sources == 'official':
            return [self.o.official]
        return ([self.o.official] if self.o.sources == 'official-first' else []) + rotated

    def ready_mirrors(self, item):
        """Mirrors to try for this set, in rotation order. One that is backing off (after a 429) is
        skipped while another is ready, instead of making a worker sleep out its Retry-After. If all
        are busy, the soonest is used, unless even that is further off than HARD_WAIT."""
        now = self.o.clock()
        usable = [m for m in self.order(item)
                  if m is not self.o.official and m.usable(now) and m.supports(self.o.video)]
        waits = {id(m): m.limiter.available_in() for m in usable}
        ready = [m for m in usable if waits[id(m)] <= SOFT_WAIT]
        if not ready and usable:
            soonest = min(usable, key=lambda m: waits[id(m)])
            ready = [soonest] if waits[id(soonest)] <= HARD_WAIT else []
        return ready

    def fetch(self, item):
        failures, tried = [], False
        archive = self.o.scratch / f"{item['id']}.osz"
        ready = self.ready_mirrors(item)
        try:
            for source in self.order(item):
                if source is self.o.official:
                    if source.disabled or not source.acquire(block=self.o.sources == 'official'):
                        continue
                    call = lambda s=source: s.download(item['id'], self.o.video, archive, throttle=self.o.throttle)  # noqa: E731
                elif any(source is r for r in ready):
                    call = lambda s=source: download_via_mirror(s, item['id'], self.o.video, archive, throttle=self.o.throttle)  # noqa: E731
                else:
                    continue
                tried = True
                try:
                    call()
                    size = archive.stat().st_size
                    (install_osz if self.o.install_as == 'osz' else install)(archive, item, self.o.songs, self.o.scratch)
                except Failure as failure:
                    failures.append((source.name, failure))
                    self.handle_failure(source, failure)
                    continue
                finally:
                    archive.unlink(missing_ok=True)
                if source is not self.o.official:
                    source.note_success()
                return Outcome(item, 'ok', source.name, size)
        finally:
            archive.unlink(missing_ok=True)
        if not tried:
            if not self.stop.is_set():
                self.stop_reason = 'every download source is unavailable or cooling down'
                self.stop.set()
            return Outcome(item, 'skipped')
        detail = '; '.join(f'{name}: {f.detail}' for name, f in failures)
        return Outcome(item, 'failed', kind=classify(failures), detail=detail)

    def handle_failure(self, source, failure):
        now = self.o.clock()
        if source is self.o.official:
            if failure.kind in ('auth', 'ratelimited'):
                source.disabled = failure.detail
                self.say(f'official: stopped for this run ({failure.detail}); '
                         + ('the session may have expired' if failure.kind == 'auth'
                            else 'the site is limiting this account, so no more requests today'))
            return
        if failure.kind in ('ratelimited', 'unavailable', 'blocked'):
            source.note_failure(now)

    def go(self, items):
        total = len(items)
        done = ok = fresh_bytes = 0
        chunk = max(self.o.workers * 10, 10)
        started = time.monotonic()
        for start in range(0, total, chunk):
            if self.stop.is_set():
                break
            free = shutil.disk_usage(self.o.songs).free / 1e9
            if free < self.o.min_free_gb:
                self.stop_reason = f'only {free:.1f} GB free (limit {self.o.min_free_gb:g})'
                break
            if self.o.game_check and self.o.game_check():
                self.stop_reason = 'osu! was started from this install; stopping so Songs is not changed under it'
                break
            if self.o.max_gb and fresh_bytes / 1e9 >= self.o.max_gb:
                self.stop_reason = f'reached the {self.o.max_gb:g} GB budget'
                break
            batch = items[start:start + chunk]
            workers = 1 if self.o.sources == 'official' else self.o.workers
            with ThreadPoolExecutor(workers) as pool:
                for outcome in pool.map(self.fetch, batch):
                    if outcome.status == 'skipped':
                        continue
                    done += 1
                    item = outcome.item
                    label = f"{item['id']} {item['artist']} - {item['title']}"
                    if outcome.status == 'ok':
                        ok += 1
                        fresh_bytes += outcome.size
                        self.log.clear(item['id'])
                        self.say(f'[{done}/{total}] ok   {label} ({outcome.source}, {outcome.size / 1e6:.1f} MB)')
                    else:
                        self.log.record(item['id'], outcome.kind, outcome.detail)
                        self.say(f'[{done}/{total}] FAIL {label} ({outcome.kind}: {outcome.detail})')
            self.log.save()
            if ok and start == 0 and total > chunk:
                average = fresh_bytes / ok
                self.say(f'  about {average / 1e6:.1f} MB per set so far; the remaining {total - done} '
                         f'would be roughly {average * (total - done) / 1e9:.0f} GB')
        self.log.save()
        return {'ok': ok, 'attempted': done, 'bytes': fresh_bytes,
                'seconds': time.monotonic() - started, 'stopped': self.stop_reason}


def _probe_one(mirror, set_id, video):
    """('ok'|'missing'|'error', text) for one plain GET, reading only the first bytes."""
    request = urllib.request.Request(mirror.url(set_id, video), headers={'User-Agent': UA})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            magic = response.read(4)
            host = urllib.parse.urlparse(response.geturl()).hostname
            if magic == b'PK\x03\x04':
                return 'ok', f'http {response.status} from {host}: zip'
            return 'error', f'http {response.status} from {host}: NOT a zip (starts {magic!r})'
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(160).decode('utf-8', 'replace')
        except OSError:
            body = ''
        server = exc.headers.get('Server', '')
        code = exc.code
        exc.close()
        note = ' '.join(body.split())[:90]
        text = f'http {code}' + (f' [{server}]' if server else '') + (f' "{note}"' if note else '')
        return ('missing' if code in mirror.missing else 'error'), text
    except (OSError, http.client.HTTPException) as exc:
        return 'error', f'unreachable ({type(exc).__name__})'


def probe(mirrors, official, set_ids, video, out=print):
    """Ask each source for a few sets (first bytes only): checks the URLs, shows the reason for any
    refusal, and tells 'this mirror lacks these sets' apart from 'this URL or service is dead'."""
    for mirror in mirrors:
        if not mirror.supports(video):
            out(f'{mirror.name:12} skipped: no no-video URL configured')
            continue
        results = []
        for set_id in set_ids:
            kind, text = _probe_one(mirror, set_id, video)
            results.append(kind)
            out(f'{mirror.name:12} set {set_id}: {text}')
        good, missing = results.count('ok'), results.count('missing')
        if good == len(results):
            verdict = 'works'
        elif good:
            verdict = f'works for {good} of {len(results)}; the rest are missing there or failed'
        elif missing == len(results):
            verdict = ("says 'not found' for every sample: the URL or the service is probably dead "
                       '(or it lacks these sets)')
        else:
            verdict = 'no sample worked; see the responses above'
        out(f'{"":12} -> {verdict}')
    if official:
        official.acquire(block=True)
        set_id = set_ids[0]
        page = f'{official.base}/beatmapsets/{set_id}'
        request = urllib.request.Request(page + '/download?noVideo=1', headers={'User-Agent': UA, 'Referer': page})
        request.add_unredirected_header('Cookie', f'osu_session={official.session}')
        try:
            with urllib.request.build_opener(_NoRedirect).open(request, timeout=30) as response:
                out(f'official     http {response.status}: no redirect, so the session was probably not accepted')
        except urllib.error.HTTPError as exc:
            location = exc.headers.get('Location')
            exc.close()
            if exc.code in (301, 302, 303, 307, 308) and location:
                host = urllib.parse.urlparse(urllib.parse.urljoin(request.full_url, location)).hostname
                out(f'official     logged in: set {set_id} redirects to {host}')
            else:
                out(f'official     http {exc.code}: session not accepted')
        except (OSError, http.client.HTTPException) as exc:
            out(f'official     unreachable ({type(exc).__name__})')


# --------------------------------------------------------------------------- the CLI
def _parser():
    parser = argparse.ArgumentParser(
        prog='osu fetch', formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Download beatmapsets you are missing. Nothing is downloaded unless you pick what\n'
                    'to get, and --dry-run shows the plan first.',
        epilog='examples:\n'
               '  osu fetch --ranked --year 2026 --dry-run      what ranked-this-year maps am I missing?\n'
               '  osu fetch --ranked --since 2026-06-01 --max-gb 20\n'
               '  osu fetch --played                            maps from your most-played list\n'
               '  osu fetch --collection "Farm maps"            missing maps of a collection\n'
               '  osu fetch --collection X --source official    from osu! itself (needs your session)\n'
               '  osu fetch --probe                             check mirror URLs / session first')
    pick = parser.add_argument_group('what to get (combine freely)')
    pick.add_argument('--ranked', action='store_true')
    pick.add_argument('--loved', action='store_true')
    pick.add_argument('--since', metavar='YYYY-MM-DD', help='only sets ranked/loved on or after this date')
    pick.add_argument('--year', type=int, help='shorthand for --since YEAR-01-01')
    pick.add_argument('--all-time', action='store_true', help='allow --ranked/--loved without a date range (huge)')
    pick.add_argument('--played', action='store_true', help="the user's most-played maps (from the osu! API)")
    pick.add_argument('--user', help='player for --played; default: the name in osu!.db')
    pick.add_argument('--collection', action='append', default=[], metavar='NAME')
    how = parser.add_argument_group('where from and how fast')
    how.add_argument('--source', choices=['mirrors', 'official', 'official-first'], default='mirrors',
                     help='official needs your osu_session cookie ($OSU_SESSION or ~/.config/osu-tools/session)')
    how.add_argument('--video', action='store_true', help='with video (much larger)')
    how.add_argument('--mirrors', help='comma-separated mirror names to use (see mirrors.json / --probe)')
    how.add_argument('--workers', type=int, default=3, help='parallel downloads (default 3)')
    how.add_argument('--max-mbps', type=float, default=0, metavar='N',
                     help='cap total download speed at N megabits/s so there is room left to play (default: no cap)')
    how.add_argument('--install-as', choices=['osz', 'folder'], default='osz',
                     help='osz: put the .osz in Songs and let osu! import it (default); folder: unpack it ourselves')
    how.add_argument('--delay', type=float, default=1.5, help='seconds between requests to one mirror')
    how.add_argument('--api-delay', type=float, default=1.2, metavar='S',
                     help='minimum seconds between osu! API requests while listing (osu! asks for under 60 a minute)')
    how.add_argument('--official-per-hour', type=int, default=150)
    how.add_argument('--official-interval', type=float, default=21.0, help='seconds between official requests')
    limits = parser.add_argument_group('limits and safety')
    limits.add_argument('--dry-run', action='store_true')
    limits.add_argument('--limit', type=int, default=0, help='only this many sets')
    limits.add_argument('--max-gb', type=float, default=0, help='stop after downloading about this much')
    limits.add_argument('--min-free-gb', type=float, default=30)
    limits.add_argument('--retry-failed', action='store_true', help='ignore retry timers and permanent failures')
    limits.add_argument('--refresh', action='store_true', help='re-query listings instead of using the cache')
    limits.add_argument('--force', action='store_true', help='run even though osu! appears to be running')
    limits.add_argument('--songs', help='Songs folder (default: the active install)')
    parser.add_argument('--probe', action='store_true', help='test each source with one set and exit')
    parser.add_argument('--status', action='store_true', help='show remembered failures and exit')
    return parser


def _cached(path, refresh, build, ttl=12 * HOUR):
    blob = _load_json(path, None)
    if not refresh and isinstance(blob, dict) and time.time() - blob.get('at', 0) < ttl:
        return blob['items']
    items = build()
    _atomic_json(path, {'at': time.time(), 'items': items})
    return items


def main_fetch(argv=None, *, client=None, official_base=OFFICIAL_BASE, out=print):
    from .safety import SafetyError, game_is_running
    parser = _parser()
    args = parser.parse_args(argv)
    selected = args.ranked or args.loved or args.played or args.collection
    if args.status:
        return _show_status(out)
    if 0 <= args.api_delay < 1.0:
        out(f'warning: osu! asks API clients to stay under 60 requests a minute; --api-delay {args.api_delay:g} '
            'is faster than that and risks your API token being revoked')
    pacer = Limiter(args.api_delay)
    if not (selected or args.probe):
        parser.error('choose what to get: --ranked/--loved (with --year/--since), --played or --collection')
    if (args.ranked or args.loved) and not (args.since or args.year or args.all_time):
        parser.error('--ranked/--loved need --year or --since (or --all-time, which is a very large download)')
    since = args.since or (f'{args.year}-01-01' if args.year else None)
    if since and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', since):
        parser.error('--since must look like 2026-06-01')

    songs = Path(args.songs).expanduser() if args.songs else paths.songs_dir()
    if not songs.is_dir():
        raise FetchError(f'Songs folder not found: {songs}')
    osu_root = songs.parent
    session = load_session() if args.source != 'mirrors' or args.probe else None
    if args.source != 'mirrors' and not session:
        raise FetchError('--source official needs your osu_session cookie: set $OSU_SESSION or put it in '
                         f'{paths.config_dir() / "session"} (chmod 600). Copy it from your browser while logged in.')
    chosen = [n.strip() for n in args.mirrors.split(',') if n.strip()] if args.mirrors else None
    mirrors = load_mirrors(args.delay, names=chosen)
    official = OfficialSource(session, base=official_base, interval=args.official_interval,
                              per_hour=args.official_per_hour,
                              history=paths.cache_dir() / 'fetch-official.json') if session else None

    if args.probe:
        local = sorted(local_inventory(osu_root, songs)[0])
        samples = sorted({local[0], local[len(local) // 2], local[-1]}) if local else [39804, 320118]
        out(f'Probing with sets {", ".join(map(str, samples))} (first bytes only; nothing is installed)...')
        probe(mirrors, official if args.source != 'mirrors' else None, samples, args.video, out)
        return 0

    ids, beatmaps, note = local_inventory(osu_root, songs)
    if note:
        out(f'note: {note}')
    out(f'Target: {songs}' + (f' (install: {name})' if (name := _install_name(osu_root)) else ''))
    if client is None and (args.ranked or args.loved or args.played or args.collection):
        from .api import Client
        client = Client()
    cache = paths.cache_dir()
    wanted, unresolved = [], 0
    for status in [s for s, on in (('ranked', args.ranked), ('loved', args.loved)) if on]:
        key = f'fetch-list-{status}-{since or "all"}.json'
        listed = []

        def build(status=status, listed=listed):
            listed.append(True)

            def progress(n, total=None):
                text = f'\r{status}: {n} sets listed'
                if total and not since and n < total:
                    minutes = -(-(total - n) // 50) * args.api_delay / 60  # pages of 50, one request each
                    text += f' of {total} (about {minutes:.0f} min left)'
                print(text + '   ', end='', flush=True)
            return list_sets(client, status, since, pacer=pacer, progress=progress)
        wanted += _cached(cache / key, args.refresh, build)
        if listed:
            print()
    if args.played:
        user = args.user
        if not user:
            from .database import player_from_header
            database = osu_root / 'osu!.db'
            user = player_from_header(database) if database.is_file() else None
        if not user:
            parser.error('--played needs --user (osu!.db has no player name)')
        wanted += played_sets(client, user, pacer=pacer)
    if args.collection:
        collections = load_collections(osu_root / 'collection.db')
        lookups_path = cache / 'fetch-lookups.json'
        lookups = _load_json(lookups_path, {})
        try:
            for name in args.collection:
                found = collections.find(name)
                if not found:
                    known = ', '.join(c.name for c in collections.collections) or 'none'
                    raise FetchError(f"No collection named '{name}' (found: {known})")
                items, missed = collection_sets(client, found, beatmaps, lookups, pacer=pacer)
                wanted += items
                unresolved += missed
        finally:
            _atomic_json(lookups_path, lookups)

    seen, unique = set(), []
    for item in wanted:
        if item['id'] not in seen:
            seen.add(item['id'])
            unique.append(item)
    log = FailureLog(cache / 'fetch-failures.json')
    missing, waiting = [], 0
    for item in unique:
        if item['id'] in ids:
            continue
        if not args.retry_failed and log.blocked(item['id']):
            waiting += 1
            continue
        missing.append(item)
    if args.limit:
        missing = missing[:args.limit]
    out(f'wanted: {len(unique)} | already have: {sum(1 for i in unique if i["id"] in ids)} | '
        f'to download: {len(missing)} | waiting for retry/unavailable: {waiting}'
        + (f' | not on osu! anymore: {unresolved}' if unresolved else ''))
    if args.dry_run or not missing:
        for item in missing[:10]:
            out(f"  e.g. {item['id']} {item['artist']} - {item['title']}")
        return 0

    try:
        if not args.force and game_is_running(install=osu_root):
            raise FetchError('osu! appears to be running from this install; close it first (or pass --force). '
                             'An osu! running from a different install is fine.')
    except SafetyError as exc:
        raise FetchError(str(exc)) from exc

    def game_check():
        try:
            return game_is_running(install=osu_root)
        except SafetyError:
            return True
    scratch = songs.parent / '.osu-tools-fetch'
    with RunLock(scratch / 'lock'):
        for stale in scratch.glob('stage-*'):
            shutil.rmtree(stale, ignore_errors=True)
        for stale in scratch.glob('*.osz'):
            stale.unlink(missing_ok=True)
        for stale in songs.glob('.*.osz.part'):
            stale.unlink(missing_ok=True)
        options = Options(songs=songs, scratch=scratch, sources=args.source, video=args.video,
                          workers=max(1, args.workers), min_free_gb=args.min_free_gb, max_gb=args.max_gb,
                          mirrors=mirrors, official=official, install_as=args.install_as,
                          throttle=Throttle(args.max_mbps * 125_000) if args.max_mbps > 0 else None,
                          game_check=None if args.force else game_check)
        cap = f'{args.max_mbps:g} Mbit/s' if args.max_mbps > 0 else 'no cap (--max-mbps N leaves room to play)'
        out(f'Downloading {len(missing)} sets as {args.install_as} files | {options.workers} parallel | speed: {cap}')
        runner = Run(options, log, out)
        try:
            summary = runner.go(missing)
        except KeyboardInterrupt:
            log.save()
            out('\nInterrupted. Run again to continue; finished sets are skipped.')
            return 130
    out(f"\nDownloaded {summary['ok']}/{summary['attempted']} sets, {summary['bytes'] / 1e9:.2f} GB. "
        + _next_step(songs, args.install_as))
    if summary['stopped']:
        out(f"Stopped early: {summary['stopped']}. Nothing was marked failed for that; run again later.")
        return 2
    return 0


def _next_step(songs, install_as):
    if install_as != 'osz':
        return 'Open osu! to import them.'
    waiting = sum(1 for entry in songs.glob('*.osz') if entry.is_file())
    return (f'{waiting} .osz file(s) are waiting in Songs as downloaded; osu! imports them when it starts '
            'and removes them. Nothing was unpacked and no osu! database was touched.')


def _install_name(osu_root):
    from . import installs
    try:
        return next((n for n, f in installs.load().items() if installs.same(f, osu_root)), None)
    except installs.InstallError:
        return None


def _show_status(out):
    log = FailureLog(paths.cache_dir() / 'fetch-failures.json')
    if not log.entries:
        out('No failures remembered.')
        return 0
    counts = {}
    for entry in log.entries.values():
        counts[entry.get('kind', '?')] = counts.get(entry.get('kind', '?'), 0) + 1
    for kind, number in sorted(counts.items()):
        out(f'{kind}: {number}')
    out(f'details: {log.path}')
    return 0
