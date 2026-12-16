"""On-demand estimated legacy pp for verified, locally saved osu!stable scores.

No network access and no global Songs scan. Each candidate .osu file is checked
against the score checksum. No user database or readable-index modifications.
"""
import hashlib
import os
from pathlib import Path
from . import paths

# Deliberately conservative: native non-std difficulties do not convert.
MODS_NO_ESTIMATE = 128 | 2048 | 8192 | 8388608  # RX, AT, AP, TP
MAX_MAP_BYTES = 16 * 1024 * 1024
MAX_FILES_PER_FOLDER = 300


class MapLocator:
    """Lookup installed .osu files only in their osu!.db-reported folder."""

    def __init__(self, songs=None):
        self.songs = Path(songs or paths.songs_dir()).resolve()
        self.folders = {}

    def find(self, beatmap):
        md5 = beatmap.md5.lower()
        folder_name = Path(beatmap.folder_name)
        if (not beatmap.folder_name or folder_name.is_absolute()
                or '..' in folder_name.parts):
            return None
        candidate = self.songs / folder_name
        try:
            folder = candidate.resolve(strict=True)
            if not folder.is_relative_to(self.songs) or not folder.is_dir():
                return None
        except (OSError, RuntimeError):
            return None
        if folder not in self.folders:
            checksums = {}
            try:
                with os.scandir(folder) as directory:
                    names = sorted((item for item in directory
                                    if item.name.lower().endswith('.osu') and
                                    item.is_file(follow_symlinks=False)),
                                   key=lambda item: item.name)
                if len(names) > MAX_FILES_PER_FOLDER:
                    self.folders[folder] = {}
                    return None
                for entry in names:
                    file = Path(entry.path)
                    if file.stat().st_size > MAX_MAP_BYTES:
                        continue
                    with file.open('rb') as stream:
                        digest = hashlib.file_digest(stream, 'md5').hexdigest()
                    checksums.setdefault(digest, file)
            except OSError:
                return None
            self.folders[folder] = checksums
        return self.folders[folder].get(md5)


def _rosu_engine():
    try:
        import rosu_pp_py as rosu
    except ImportError as exc:
        raise ValueError('rosu_pp_py is required for local pp: install rosu-pp-py') from exc
    return rosu


def estimate(row, map_path, native_mode, rosu=None):
    """Calculate estimated pp using local hit counts (never leaderboard pp)."""
    played_mode = row['mode']
    if played_mode not in (0, 1, 2, 3):
        raise ValueError('Unknown played ruleset')
    if played_mode != native_mode and native_mode != 0:
        raise ValueError('Only native standard difficulties can be converted')
    mods = int(row['mods_bitmask'])
    if mods & MODS_NO_ESTIMATE:
        raise ValueError('Unsupported assist/practice mod for pp estimation')
    if not sum(row[name] for name in ('n300', 'n100', 'n50', 'ngeki', 'nkatu', 'nmiss')):
        raise ValueError('No hit counts recorded for this saved score')
    rosu = rosu or _rosu_engine()
    beatmap = rosu.Beatmap(path=str(map_path))
    if hasattr(beatmap, 'is_suspicious') and beatmap.is_suspicious():
        raise ValueError('Suspicious .osu file (rosu-pp refused to evaluate)')

    kwargs = dict(mods=mods, combo=int(row['max_combo']),
                  n300=int(row['n300']), n100=int(row['n100']),
                  n50=int(row['n50']), n_geki=int(row['ngeki']),
                  n_katu=int(row['nkatu']))
    if hasattr(rosu, 'Performance'):
        if played_mode != native_mode:
            mode = {1: 'Taiko', 2: 'Catch', 3: 'Mania'}[played_mode]
            beatmap.convert(getattr(rosu.GameMode, mode), mods)
        result = rosu.Performance(lazer=False, misses=int(row['nmiss']), **kwargs).calculate(beatmap)
    elif hasattr(rosu, 'Calculator'):
        result = rosu.Calculator(mode=played_mode, n_misses=int(row['nmiss']),
                                 **kwargs).performance(beatmap)
    else:
        raise ValueError('Unsupported rosu-pp-py version; update rosu-pp-py')
    pp = float(result.pp)
    if not 0 <= pp < 1_000_000:
        raise ValueError('Invalid pp result from rosu-pp-py')
    difficulty = getattr(result, 'difficulty', None)
    stars = getattr(difficulty, 'stars', None)
    return round(pp, 2), round(float(stars), 2) if stars is not None else None


# osu! recalculated standard, taiko and catch PP in July 2026. The latest
# public rosu-pp-py 4.0.2 was released in April 2026. Do NOT mislabel its
# results as current official PP, even with lazer=False.
def engine_status(rosu=None):
    from importlib import metadata
    try:
        ver = metadata.version('rosu-pp-py')
    except metadata.PackageNotFoundError:
        ver = getattr(rosu, '__version__', None) if rosu else None
    # Avoid claiming newer/locally-built wheels necessarily include the July
    # rework; publishing dates alone cannot verify an algorithm's provenance.
    parsed = None
    if ver:
        parts = str(ver).split('.')
        if len(parts) >= 3 and all(part.isdigit() for part in parts[:3]):
            parsed = tuple(int(part) for part in parts[:3])
    predates = parsed <= (4, 0, 2) if parsed is not None else None
    if predates:
        notice = ('osu! updated standard, taiko and catch PP/SR in July 2026, '
                  'after rosu-pp-py 4.0.2 was published. '
                  'These offline values use older formulas; --official compares live values.')
    else:
        notice = ('osu! updated standard, taiko and catch PP/SR in July 2026. '
                  'The installed rosu-pp-py build has NOT been verified against '
                  'that update; --official compares live values.')
    return {
        'engine': 'rosu-pp-py',
        'installed_version': ver,
        'predates_july_2026_update': predates,
        'current_online_formula_verified': False,
        'notice': notice,
    }


def attach_official(rows, maps, client=None):
    """Add current server values where available; never replace offline estimates.

    Only existing score and beatmap IDs are sent. Local hit counts, filenames,
    replay hashes, usernames, and private scores are not sent to osu!'s API.
    Individual errors are isolated to a score. The optional client makes this
    testable without a network connection.
    """
    from .api import Client, ApiError
    client = client or Client()
    names = {0: 'osu', 1: 'taiko', 2: 'fruits', 3: 'mania'}
    attrs_cache = {}
    for item in rows:
        item['official_pp'] = None
        item['official_stars'] = None
        item['official_note'] = None
        score_id = int(item.get('online_score_id') or 0)
        bm = maps.get(item.get('map_md5'))
        if bm is None or bm.beatmap_id <= 0:
            item['official_note'] = 'No known online beatmap ID'
            continue
        mode = names.get(item.get('mode'))
        if mode is None:
            item['official_note'] = 'Unknown played mode'
            continue
        key = (bm.beatmap_id, mode, int(item['mods_bitmask']))
        if key not in attrs_cache:
            try:
                data = client.beatmap_attributes(*key)
                value = (data or {}).get('attributes', {}).get('star_rating')
                attrs_cache[key] = float(value) if value is not None else None
            except (ApiError, ValueError, TypeError, AttributeError) as exc:
                attrs_cache[key] = None
                item['official_note'] = f'Online SR unavailable: {exc}'
        item['official_stars'] = attrs_cache[key]
        if not score_id:
            item['official_note'] = item['official_note'] or 'Score was not submitted online'
            continue
        try:
            data = client.official_score(score_id, mode)
            if not isinstance(data, dict):
                item['official_note'] = 'Online score not found'
                continue
            if score_id not in (data.get('id'), data.get('legacy_score_id')):
                item['official_note'] = 'Online score ID does not match local record'
                continue
            api_map = data.get('beatmap') or {}
            if api_map.get('id') != bm.beatmap_id:
                item['official_note'] = 'Online difficulty ID does not match local score'
                continue
            online_checksum = api_map.get('checksum')
            if online_checksum and online_checksum.lower() != item['map_md5'].lower():
                item['official_note'] = 'Online beatmap revision does not match saved local checksum'
                continue
            api_mode = data.get('mode')
            if api_mode is not None and api_mode not in (mode, 'catch' if mode == 'fruits' else mode):
                item['official_note'] = 'Online played ruleset does not match local score'
                continue
            api_user = (data.get('user') or {}).get('username')
            if api_user and api_user.casefold() != item['player'].casefold():
                item['official_note'] = 'Online player does not match local score'
                continue
            value = data.get('pp')
            if value is None:
                item['official_note'] = 'No awarded online pp (e.g. unranked or unavailable)'
            else:
                value = float(value)
                if not 0 <= value < 1_000_000:
                    raise ValueError('Implausible server pp value')
                item['official_pp'] = round(value, 2)
        except (ApiError, ValueError, TypeError, AttributeError) as exc:
            item['official_note'] = f'Online pp unavailable: {exc}'
    return rows


def local_estimates(rows, maps, *, songs=None, rosu=None, locator=None):
    """Estimate pp for bounded input; return enriched outcomes and skip reasons."""
    if len(rows) > 20:
        raise ValueError('Limit pp calculation to 20 saved scores per invocation')
    locator = locator or MapLocator(songs)
    outcomes = []
    from .scores import enrich
    for score in rows:
        item = enrich(score, maps)
        item['estimated_pp'] = None
        item['estimated_stars'] = None
        bm = maps.get(score['map_md5'])
        if bm is None:
            item['pp_skipped'] = 'Difficulty is not installed or not indexed'
        else:
            file = locator.find(bm)
            if file is None:
                item['pp_skipped'] = 'Matching .osu file not found in indexed beatmap folder'
            else:
                try:
                    item['estimated_pp'], item['estimated_stars'] = estimate(
                        score, file, bm.native_mode, rosu=rosu)
                    item['pp_skipped'] = None
                except (ValueError, RuntimeError, OSError, TypeError) as exc:
                    item['pp_skipped'] = str(exc)
        outcomes.append(item)
    return outcomes


def ranked_recent_estimates(rows, maps, *, limit=10, unique=True,
                            songs=None, rosu=None):
    """Rank a bounded recent-score *window* by estimated pp, not raw score.

    A single MapLocator is reused across 20-score batches so that .osu checksums
    are calculated at most once per folder, even in a 100-score window.
    Missing maps and unsupported scores are excluded, never ranked as zero pp.
    """
    if not 1 <= limit <= 20:
        raise ValueError('Ranked pp result count must be between 1 and 20')
    if len(rows) > 200:
        raise ValueError('pp-top can inspect at most 200 recent scores')
    locator = MapLocator(songs)
    valid = []
    skipped = []
    for offset in range(0, len(rows), 20):
        for item in local_estimates(rows[offset:offset+20], maps, rosu=rosu, locator=locator):
            if item['estimated_pp'] is None:
                skipped.append(item)
            else:
                valid.append(item)
    if unique:
        by_key = {}
        for item in valid:
            key = (item['player'].casefold(), item['map_md5'],
                   item['mode'], item['mods_bitmask'])
            prev = by_key.get(key)
            if (prev is None or (item['estimated_pp'], item['timestamp_ticks']) >
                    (prev['estimated_pp'], prev['timestamp_ticks'])):
                by_key[key] = item
        valid = list(by_key.values())
    valid.sort(key=lambda row: (-row['estimated_pp'], -row['timestamp_ticks'],
                                row['map_md5'], row['player'].casefold()))
    return dict(evaluated=len(rows), estimated=len(rows)-len(skipped),
                skipped_count=len(skipped), unique_groups=len(valid),
                scores=valid[:limit], skipped=skipped[:5])
