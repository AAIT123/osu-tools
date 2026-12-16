"""CLI frontends: import submodules only when the corresponding command runs."""
import argparse
import hashlib
from pathlib import Path
import sys
import time
from . import paths
from .binary import FormatError
from .database import load_collections, dump_collections, player_from_header
from .collections import sync as sync_collection_rules
from .safety import SafetyError, sha256, write_verified
from .cache import cached_beatmaps, cached_played_hashes, source_fingerprint
from .policy import load_policy, init_policy, policy_path, save_policy, ALLOWED_TARGETS


COMMANDS = ['sync', 'sync-all', 'sync-modes', 'sync-variants', 'sync-loved', 'sync-played']


def _label(h, by_md5):
    bm = by_md5.get(h.lower())
    return bm.label if bm else h


def _report(diff, by_md5):
    for name in diff.created:
        print(f"Creating collection: {name}")
    for name, hashes in diff.additions.items():
        if not hashes:
            continue
        print(f'{name}: +{len(hashes)}')
        for h in hashes[:5]:
            print(f'  + {_label(h, by_md5)}')
        if len(hashes) > 5:
            print(f'    ... {len(hashes)-5} more')
        origins = sorted(diff.sources.get(name, {}).items(), key=lambda item: (-item[1], item[0]))
        for origin, count in origins[:5]:
            print(f'    from {origin}: {count}')
        if len(origins) > 5:
            print(f'    ... {len(origins)-5} additional source(s)')
    for name, hashes in diff.removals.items():
        print(f'{name}: -{len(hashes)} verifiably non-native entries')
        for h in hashes[:5]:
            print(f'  - {_label(h, by_md5)}')
    if not diff.has_changes():
        print('No changes needed.')
    print(f'Change total: +{diff.counts["hashes_added"]} / -{diff.counts["hashes_removed"]} '
          f'in {diff.counts["collections_changed"]} collection(s)')
    for msg in diff.warnings[:30]:
        print('NOTICE:', msg, file=sys.stderr)
    if len(diff.warnings) > 30:
        print(f'NOTICE: ... and {len(diff.warnings)-30} more messages', file=sys.stderr)
    if diff.counts.get('played_unknown'):
        print(f'NOTICE: {diff.counts["played_unknown"]} scored checksums not installed locally', file=sys.stderr)


def main_collections(argv=None):
    parser = argparse.ArgumentParser(description='Audit and safely sync a personal osu!stable collection layout')
    parser.add_argument('command', nargs='?', default='summary',
                        choices=['summary', 'show', 'policy-init', 'policy-show', 'policy-add', 'policy-remove', *COMMANDS])
    parser.add_argument('name', nargs='?', help='Collection to show or policy variant source')
    parser.add_argument('destination', nargs='?', help='Policy-add destination mode aggregate')
    parser.add_argument('--policy', help='JSON rules file; default ~/.config/osu-tools/collections.json')
    parser.add_argument('--apply', action='store_true', help='Write changes after verified backup')
    parser.add_argument('--force', action='store_true', help='Override osu! process detection (unsafe)')
    parser.add_argument('--create-missing', action='store_true', help='Create missing destination collections')
    parser.add_argument('--from-root', action='store_true',
                        help='Also classify maps in all into native mode groups (large changes possible)')
    parser.add_argument('--max-additions', type=int, default=1000,
                        help='Maximum new memberships allowed per apply, default 1000')
    parser.add_argument('--max-removals', type=int, default=100,
                        help='Maximum native-aggregate removals allowed per apply, default 100')
    parser.add_argument('--allow-large', action='store_true',
                        help='Explicitly approve an apply exceeding --max-additions after reviewing the preview')
    parser.add_argument('--prune-mismatches', action='store_true', help='Remove known wrong-native hashes from native aggregates (preview first)')
    parser.add_argument('--refresh-cache', action='store_true', help='Reparse osu!.db and scores.db and refresh the disk cache')
    parser.add_argument('--no-cache', action='store_true', help='Read original osu! databases directly (for troubleshooting)')
    parser.add_argument('--timings', action='store_true', help='Show database and sync durations')
    args = parser.parse_args(argv)
    if args.max_additions < 0 or args.max_removals < 0:
        parser.error('--max-additions and --max-removals must be nonnegative')
    if args.command == 'policy-init':
        print(f'Created conservative policy: {init_policy(args.policy)}')
        print('Edit variant_sources to opt selected variant collections into upward propagation.')
        return 0
    if args.command == 'policy-show':
        import json
        policy = load_policy(args.policy)
        print(f'Policy: {args.policy or policy_path()}')
        print(json.dumps(policy.to_dict(), indent=2, ensure_ascii=False))
        return 0
    if args.command in {'policy-add', 'policy-remove'}:
        policy = load_policy(args.policy)
        if not args.name:
            parser.error(f'{args.command} requires an exact source collection name')
        if args.command == 'policy-add':
            if not args.destination or args.destination not in ALLOWED_TARGETS:
                parser.error('policy-add requires a destination: std all, taiko all, ctb, '
                             'mania all, taiko converts, ctb converts or mania converts')
            if args.name == args.destination or args.name in ALLOWED_TARGETS:
                parser.error('A variant source must be a distinct, non-aggregate collection')
            previous = policy.variant_sources.get(args.name)
            policy.variant_sources[args.name] = args.destination
            save_policy(policy, args.policy)
            print(f'{"Updated" if previous else "Added"}: {args.name} -> {args.destination}')
        else:
            if args.name not in policy.variant_sources:
                print(f'No configured variant source: {args.name}', file=sys.stderr)
                return 1
            del policy.variant_sources[args.name]
            save_policy(policy, args.policy)
            print(f'Removed variant source: {args.name}')
        print('Next sync is a dry run unless --apply is explicitly requested.')
        return 0
    policy = load_policy(args.policy)
    root = paths.osu_root()
    if args.apply and args.command in COMMANDS:
        from .safety import game_is_running
        if not args.force and game_is_running():
            raise SafetyError('osu! appears to be running; close it before using --apply')
    t0 = time.perf_counter()
    map_path = root / 'osu!.db'
    map_source = source_fingerprint(map_path)
    _, _, maps = cached_beatmaps(map_path, refresh=args.refresh_cache,
                                enabled=not args.no_cache,
                                inform=lambda text: print(text, file=sys.stderr))
    t_maps = time.perf_counter()
    colpath = root / 'collection.db'
    database = load_collections(colpath)  # always live; never cache mutable target
    t_collections = time.perf_counter()

    if args.command == 'summary':
        missing = 0
        print(f'{len(maps)} installed difficulties, {len(database.collections)} collection(s)')
        for c in database.collections:
            dead = sum(h.lower() not in maps for h in c.hashes)
            missing += dead
            print(f'  {c.name:<32} {len(c.hashes):>6} entries   {dead} unresolved')
        print(f'Total unresolved collection entries: {missing} (some may be obsolete hashes)')
        return 0
    if args.command == 'show':
        if not args.name:
            parser.error('show requires a collection name')
        found = [c for c in database.collections if args.name.casefold() in c.name.casefold()]
        if not found:
            print(f'No matching collection: {args.name}', file=sys.stderr)
            return 1
        for c in found:
            print(f'{c.name} ({len(c.hashes)} entries)')
            for h in c.hashes:
                print(' ', _label(h, maps))
        return 0

    operations = (args.command.removeprefix('sync-'),) if args.command != 'sync' else ('sync',)
    # Any writing command validates the database bytes before its first mutation.
    original_hash = sha256(colpath)
    t_hash = time.perf_counter()
    played = None
    score_source = None
    if args.command in {'sync', 'sync-played'} and policy.sync_played:
        scores = root / 'scores.db'
        if scores.is_file():
            score_source = source_fingerprint(scores)
            played = cached_played_hashes(scores, refresh=args.refresh_cache,
                                          enabled=not args.no_cache,
                                          inform=lambda text: print(text, file=sys.stderr))
        elif args.command == 'sync-played':
            raise FileNotFoundError(f'No scores.db found at {scores}')
    t_scores = time.perf_counter()
    print(f'Policy: {args.policy or policy_path()} ({len(policy.variant_sources)} explicit variant rule(s)); other variants stay untouched')
    changes = sync_collection_rules(database, maps, operations=operations,
                                    played=played, create_missing=args.create_missing,
                                    prune_mismatches=args.prune_mismatches,
                                    from_root=args.from_root, policy=policy)
    _report(changes, maps)
    if args.timings:
        t_end = time.perf_counter()
        print(f'Timings: beatmaps {t_maps-t0:.3f}s, collections {t_collections-t_maps:.3f}s, '
              f'collection hash {t_hash-t_collections:.3f}s, scores {t_scores-t_hash:.3f}s, '
              f'sync/report {t_end-t_scores:.3f}s, '
              f'total {t_end-t0:.3f}s')
    too_large = (changes.counts['hashes_added'] > args.max_additions or
                 changes.counts['hashes_removed'] > args.max_removals)
    if too_large:
        print('BULK-CHANGE WARNING: '
              f"{changes.counts['hashes_added']} additions (limit {args.max_additions}), "
              f"{changes.counts['hashes_removed']} removals (limit {args.max_removals}). "
              'Check the source breakdown above.', file=sys.stderr)
        if args.apply and not args.allow_large:
            raise SafetyError('Refusing a bulk apply. Review the dry run, then pass '
                              '--allow-large only if you really intend these changes.')
    if not changes.has_changes():
        return 0
    if not args.apply:
        print('Dry run only. Re-run with --apply after closing osu!.')
        return 0
    # Source databases might be rewritten by osu! between cache lookup
    # and apply. Never apply a plan based on stale cached metadata/scores.
    if source_fingerprint(map_path) != map_source:
        raise SafetyError('osu!.db changed during sync; redo the preview')
    if score_source is not None and source_fingerprint(scores) != score_source:
        raise SafetyError('scores.db changed during sync; redo the preview')
    payload = dump_collections(database)
    # Verify the proposed bytes before touching original.
    _verify_payload(payload, database)
    backup = write_verified(colpath, payload, original_hash, force=args.force)
    check = load_collections(colpath)
    if dump_collections(check) != payload:
        raise SafetyError(f'Post-write validation failed! Restore from {backup}')
    print(f'Applied. Verified backup: {backup}')
    return 0



def main_library(argv=None):
    parser = argparse.ArgumentParser(description='Human-readable library and score snapshots')
    parser.add_argument('command', nargs='?', choices=['snapshot','list','status'], default='status')
    parser.add_argument('--with-replays', action='store_true',
                        help='Also copy Data/r .osr files (potentially large)')
    parser.add_argument('--index-only', action='store_true',
                        help='Readable JSON only; NOT sufficient for exact database restoration')
    args = parser.parse_args(argv)
    from . import library
    from .cache import index_dir
    if args.command == 'snapshot':
        path = library.make_snapshot(with_replays=args.with_replays,
                                     index_only=args.index_only,
                                     progress=lambda message: print(message, flush=True))
        print(f'Snapshot created: {path}')
        print('JSON exports are readable; originals/*.db are the lossless copies'
              if not args.index_only else 'Index-only: not a restorable binary backup')
    elif args.command == 'list':
        paths_list = library.list_snapshots()
        print(f'{len(paths_list)} archived snapshot(s)')
        for path in paths_list:
            print(' ', path)
    else:
        print(f'Active readable index: {index_dir()}')
        print(f'Archive directory: {library.snapshot_dir()}')
        print('Use: osu library snapshot [--with-replays], osu library list')
    return 0


def _verify_payload(payload, expected):
    from io import BytesIO
    from .binary import Reader
    r = Reader(BytesIO(payload))
    if r.int() != expected.version or r.count() != len(expected.collections):
        raise FormatError('Generated collection payload header mismatch')
    for c in expected.collections:
        if r.string() != c.name or r.count() != len(c.hashes):
            raise FormatError('Generated collection payload mismatch')
        for h in c.hashes:
            if r.string() != h:
                raise FormatError('Generated collection payload checksum mismatch')
    if not r.eof():
        raise FormatError('Generated collection payload has extra bytes')


def _local_player():
    return player_from_header(paths.osu_root() / 'osu!.db')


def main_profile(argv=None):
    parser = argparse.ArgumentParser(description='Public osu! user profile without opening a browser')
    parser.add_argument('username', nargs='?', help='Username or ID; defaults to osu!.db username')
    parser.add_argument('--mode', default='std', choices=['std', 'taiko', 'catch', 'mania'])
    args = parser.parse_args(argv)
    from .api import Client
    mode = {'std': 'osu', 'taiko': 'taiko', 'catch': 'fruits', 'mania': 'mania'}[args.mode]
    name = args.username or _local_player()
    if not name:
        parser.error('Specify a username (osu!.db has no local username)')
    result = Client().user(name, mode)
    if not result:
        print(f'No profile found for {name}', file=sys.stderr)
        return 1
    stats = result.get('statistics') or {}
    print(f'{result.get("username", name)} | {mode} | {result.get("country_code", "?")}')
    print(f'pp: {(stats.get("pp") or 0):,.2f} | global rank: {stats.get("global_rank") or "unranked"} | '
          f'country rank: {stats.get("country_rank") or "unranked"}')
    print(f'accuracy: {(stats.get("hit_accuracy") or 0):.2f}% | plays: {stats.get("play_count", 0):,} '
          f'| total hits: {stats.get("total_hits", 0):,}')
    print(f'https://osu.ppy.sh/users/{result.get("id")}/{mode}')
    return 0


def _mods(m):
    if not m:
        return 'NM'
    return ''.join(x.get('acronym','?') if isinstance(x,dict) else str(x) for x in m)


def _score(s):
    user = s.get('user') or {}
    pp = s.get('pp')
    pp_text = f'{pp:.1f}pp' if isinstance(pp, (int,float)) else f'score {s.get("score",0):,}'
    return (f'{user.get("username", "?"):<18} {pp_text:<17} '
            f'{(s.get("accuracy") or 0)*100:6.2f}%  {s.get("max_combo",0):>5}x  {_mods(s.get("mods"))}')


def main_compare(argv=None):
    parser = argparse.ArgumentParser(description='Online leaderboard of your currently selected map')
    parser.add_argument('map', nargs='?', help='.osu map path; defaults to last tracked one')
    parser.add_argument('--mode', choices=['std', 'taiko', 'catch', 'mania'])
    parser.add_argument('--top', type=int, default=10)
    parser.add_argument('--user', help='Profile to compare; default local player')
    parser.add_argument('--legacy-only', action='store_true',
                        help='Request legacy leaderboard scores (osu!stable) only')
    args = parser.parse_args(argv)
    if not 1 <= args.top <= 50:
        parser.error('--top must be between 1 and 50')
    mapfile = Path(args.map) if args.map else paths.current_map()
    with mapfile.open('rb') as f:
        checksum = hashlib.file_digest(f, 'md5').hexdigest()  # required by osu! map lookup
    from .api import Client
    client = Client()
    beatmap = client.beatmap_for_checksum(checksum)
    if not beatmap:
        print('Map checksum not found online (map may be modified/outdated).', file=sys.stderr)
        return 1
    mode = ({'std':'osu', 'taiko':'taiko','catch':'fruits','mania':'mania'}[args.mode]
            if args.mode else beatmap.get('mode','osu'))
    bmset = beatmap.get('beatmapset') or {}
    print(f'{bmset.get("artist","?")} - {bmset.get("title","?")} '
          f'[{beatmap.get("version","?")}] | {mode} | {beatmap.get("difficulty_rating", 0)}★')
    print(beatmap.get('url') or f'https://osu.ppy.sh/beatmaps/{beatmap["id"]}')
    data = client.beatmap_scores(beatmap['id'], mode, legacy_only=args.legacy_only) or {}
    scores = data.get('scores', []) if isinstance(data, dict) else []
    if not scores:
        print('No public leaderboard scores returned for this map/mode.')
    for rank, s in enumerate(scores[:args.top], 1):
        print(f'#{rank:<3} {_score(s)}')
    username = args.user
    if not username:
        try: username = _local_player()
        except (OSError, FormatError): pass
    if username:
        usr = client.user(username, mode)
        if usr:
            placement = client.user_score(beatmap['id'], usr['id'], mode,
                                          legacy_only=args.legacy_only)
            if placement and placement.get('score'):
                print(f'\n{usr.get("username", username)} online: '
                      f'position #{placement.get("position", "?")} | {_score(placement["score"])}')
            else:
                print(f'\n{usr.get("username", username)}: no online score found')
    return 0


def main_scores(argv=None):
    """Browse saved local scores and compute offline summaries."""
    import json
    from .scores import (MODE_IDS, enrich, find_scores, map_checksum, match_maps,
                         best_saved_per_difficulty, summarize_saved_scores)
    parser = argparse.ArgumentParser(description='Offline osu!stable saved scores (scores.db)')
    parser.add_argument('command', nargs='?', default='recent',
                        choices=['recent', 'best', 'map', 'search', 'pbs', 'summary', 'pp', 'pp-top'])
    parser.add_argument('value', nargs='?',
                        help='Map path/checksum (map), or artist/title/difficulty (search, optional for pbs)')
    parser.add_argument('--limit', type=int, default=20, help='Maximum score rows (1-100)')
    parser.add_argument('--mode', choices=sorted(MODE_IDS), help='Played ruleset (including converts)')
    parser.add_argument('--player', help='Filter exactly by player name, case-insensitive')
    parser.add_argument('--window', type=int, default=50,
                        help='pp-top only: evaluate the most recent N matching scores (1–200, default 50)')
    parser.add_argument('--all-plays', action='store_true',
                        help='pp-top only: retain repeated plays with the same map, mode and mods')
    parser.add_argument('--official', action='store_true',
                        help='pp only: compare live osu! pp/SR (max 5, submitted online IDs for pp)')
    parser.add_argument('--json', action='store_true', help='Machine-readable JSON results')
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 100:
        parser.error('--limit must be between 1 and 100')
    if args.official and args.command != 'pp':
        parser.error('--official is only available for the pp command')
    if args.official and args.limit > 5:
        parser.error('--official requires --limit 5 or fewer to limit API traffic')
    if args.command != 'pp-top' and (args.window != 50 or args.all_plays):
        parser.error('--window and --all-plays only apply to pp-top')
    if args.command == 'pp-top' and not 1 <= args.window <= 200:
        parser.error('--window must be between 1 and 200')
    if args.command in {'pp', 'pp-top'} and args.limit > 20:
        parser.error('pp estimation is limited to 20 displayed plays per run')
    if args.command in {'recent', 'best', 'summary'} and args.value:
        parser.error(f'{args.command} does not take a positional value')
    if args.command == 'search' and not args.value:
        parser.error('search requires part of a beatmap title, artist, or difficulty')
    maps_path = paths.osu_root() / 'osu!.db'
    scores_path = paths.osu_root() / 'scores.db'
    mode = MODE_IDS.get(args.mode) if args.mode else None
    eligible = None
    if args.command == 'map':
        eligible = {map_checksum(args.value or ':current')}
    # Resolve titles from the verified beatmap index. A score is identified by
    # its played ruleset, independently of the map's native mode.
    _, _, maps = cached_beatmaps(maps_path)
    if args.command in {'search', 'pbs', 'pp', 'pp-top'} and args.value:
        eligible = match_maps(args.value, maps)

    if args.command == 'summary':
        result = summarize_saved_scores(scores_path, mode=mode, player=args.player)
        for item in result['modes']:
            bm = maps.get(item['most_played_map_md5'])
            item['most_played_map_label'] = (bm.label if bm else
                f'Unknown / uninstalled map ({item["most_played_map_md5"]})')
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        print(f'{result["saved_scores"]:,} saved local score(s) across '
              f'{result["unique_difficulties"]:,} unique difficulty checksum(s)')
        for item in result['modes']:
            acc = (f'{item["mean_accuracy_percent"]:.2f}%'
                   if item['mean_accuracy_percent'] is not None else 'unavailable')
            print(f'{item["mode_name"]}: {item["plays"]:,} plays | '
                  f'{item["unique_difficulties"]:,} difficulties | '
                  f'mean saved accuracy {acc} | latest {item["latest_utc"] or "unknown"}')
            print(f'  Most played: {item["most_played_map_label"]} '
                  f'({item["most_played_count"]} saved plays)')
        if not result['saved_scores']:
            print('No matching saved scores in scores.db.')
        return 0

    if args.command == 'pp-top':
        if args.limit > 20:
            parser.error('pp-top can return at most 20 estimated plays')
        from .local_pp import ranked_recent_estimates, _rosu_engine
        rosu = _rosu_engine()
        from .local_pp import engine_status
        status = engine_status(rosu)
        print('NOTICE: '+status['notice'], file=sys.stderr)
        count, rows = find_scores(scores_path, limit=args.window, order='recent',
                                  mode=mode, player=args.player, eligible=eligible)
        result = ranked_recent_estimates(rows, maps, limit=args.limit,
                                         unique=not args.all_plays, rosu=rosu)
        result.update(calculator=status, matching_count=count, window_count=len(rows),
                      method='estimated_legacy_pp_recent_window',
                      grouping=('none' if args.all_plays else
                                'player+diff_md5+played_mode+mods_bitmask'))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        print(f'{count:,} saved score(s) match; compared the {len(rows)} most recent, '
              f'with {result["skipped_count"]} skipped; '
              f'showing {len(result["scores"])} highest estimated pp results '
              f'(not all-time and not official online pp)')
        for i, row in enumerate(result['scores'], 1):
            stars = (f' | {row["estimated_stars"]:.2f} stars'
                     if row['estimated_stars'] is not None else '')
            print(f'#{i} ~{row["estimated_pp"]:.2f} pp{stars} | '
                  f'{row["mode_name"]} | {row["mods"]} | '
                  f'{row["date_utc"] or "unknown date"}')
            print('  ' + row['map_label'])
        if result['skipped_count']:
            print('Some scores were skipped (missing map or unsupported pp calculation); '
                  'use --json for sample reasons.')
        return 0

    if args.command == 'pp':
        if args.limit > 20:
            parser.error('pp estimation is limited to 20 saved plays per run')
        from .local_pp import local_estimates, _rosu_engine
        rosu = _rosu_engine()  # fail helpfully if optional dependency is missing
        from .local_pp import engine_status, attach_official
        status = engine_status(rosu)
        print('NOTICE: '+status['notice'], file=sys.stderr)
        count, rows = find_scores(scores_path, limit=args.limit, order='recent',
                                  mode=mode, player=args.player, eligible=eligible)
        enriched = local_estimates(rows, maps, rosu=rosu)
        if args.official:
            attach_official(enriched, maps)
        if args.json:
            print(json.dumps({'matching_count': count, 'method': 'estimated_legacy_pp',
                              'calculator': status, 'scores': enriched}, ensure_ascii=False, indent=2))
            return 0
        print(f'{count:,} locally saved score(s) match; estimating most recent '
              f'{len(enriched)} (not official online pp)')
        for row in enriched:
            if row['estimated_pp'] is not None:
                summary = f'~{row["estimated_pp"]:.2f} pp'
                if row['estimated_stars'] is not None:
                    summary += f' | {row["estimated_stars"]:.2f} stars'
            else:
                summary = f'skipped: {row["pp_skipped"]}'
            print(f'{row["mode_name"]} | {row["mods"]} | {summary} | '
                  f'{row["date_utc"] or "unknown date"}')
            print('  ' + row['map_label'])
            if args.official:
                online_pp = (f'{row["official_pp"]:.2f} pp' if row['official_pp'] is not None
                             else 'unavailable')
                online_sr = (f'{row["official_stars"]:.2f}★' if row['official_stars'] is not None
                             else 'unavailable')
                note = f' ({row["official_note"]})' if row['official_note'] else ''
                print(f'  osu! API: {online_pp} awarded | {online_sr} current SR{note}')
        return 0

    if args.command == 'pbs':
        count, groups, rows = best_saved_per_difficulty(
            scores_path, limit=args.limit, mode=mode, player=args.player, eligible=eligible)
        enriched = [enrich(row, maps) for row in rows]
        if args.json:
            print(json.dumps({'matching_count': count, 'unique_groups': groups,
                              'grouping': 'player+diff_md5+played_mode+mods_bitmask',
                              'scores': enriched}, ensure_ascii=False, indent=2))
            return 0
        print(f'{count:,} saved play(s) across {groups:,} player/difficulty/mode/mod group(s); '
              f'showing {len(enriched)} best saved raw scores (not pp)')
    else:
        order = 'best' if args.command == 'best' else 'recent'
        count, rows = find_scores(scores_path, limit=args.limit, order=order,
                                  mode=mode, player=args.player, eligible=eligible)
        enriched = [enrich(row, maps) for row in rows]
        if args.json:
            print(json.dumps({'matching_count': count, 'scores': enriched},
                             ensure_ascii=False, indent=2))
            return 0
        print(f'{count:,} saved local score(s) match; showing {len(rows)} {order} (not pp-ranked)')
    for row in enriched:
        acc = f'{row["accuracy_percent"]:.2f}%' if row['accuracy_percent'] is not None else '? acc'
        print(f'{row["date_utc"] or "unknown date"} | {row["mode_name"]} | '
              f'{row["score"]:,} | {acc} | {row["max_combo"]}x | '
              f'{row["mods"]} | {row["player"]}')
        print('  ' + row['map_label'])
    if not count:
        print('No matching saved scores. Unsaved/failed plays may be absent from scores.db.')
    return 0


def main_search(argv=None):
    """Search installed difficulty metadata; optionally restrict to one collection."""
    import json
    from .search import MODE_IDS, search_beatmaps, as_record
    parser = argparse.ArgumentParser(description='Search installed osu!stable beatmaps offline')
    parser.add_argument('query', nargs='*', help='Artist, title, or difficulty (case-insensitive words)')
    parser.add_argument('--mode', choices=sorted(MODE_IDS),
                        help='Native difficulty mode, NOT the mode used to play converts')
    parser.add_argument('--collection', help='Filter by exact collection name; existing manual tags only')
    parser.add_argument('--loved', action='store_true', help='Only locally identified Loved difficulties')
    parser.add_argument('--beatmap-id', type=int, help='Exact difficulty ID from osu!.db')
    parser.add_argument('--set-id', type=int, help='Exact beatmapset ID from osu!.db')
    parser.add_argument('--limit', type=int, default=20, help='Show 1–100 results (default 20)')
    parser.add_argument('--json', action='store_true', help='Machine-readable output')
    parser.add_argument('--timings', action='store_true', help='Show load and search time (stderr)')
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 100:
        parser.error('--limit must be between 1 and 100')
    if args.beatmap_id is not None and args.beatmap_id <= 0:
        parser.error('--beatmap-id must be positive')
    if args.set_id is not None and args.set_id <= 0:
        parser.error('--set-id must be positive')
    query = ' '.join(args.query).strip()
    if not (query or args.collection or args.loved or args.mode or
            args.beatmap_id is not None or args.set_id is not None):
        parser.error('Supply a search query or at least one filter')
    if len(query) > 512 or len(query.split()) > 16:
        parser.error('Search query is too long (512 characters / 16 words maximum)')
    t0 = time.perf_counter()
    hashes = None
    unresolved = 0
    if args.collection is not None:
        db = load_collections(paths.osu_root()/'collection.db')
        collections = [c for c in db.collections if c.name.casefold() == args.collection.casefold()]
        if not collections:
            raise ValueError(f'No collection named exactly: {args.collection!r}')
        if len(collections) > 1:
            raise ValueError(f'Ambiguous collection name: {args.collection!r}')
        hashes = {h.lower() for h in collections[0].hashes}
    from .cache import iter_search_beatmap_rows
    t_loaded = time.perf_counter()
    params = dict(native_mode=MODE_IDS.get(args.mode), loved=args.loved,
                  collection_hashes=hashes, beatmap_id=args.beatmap_id,
                  beatmapset_id=args.set_id, limit=args.limit)
    discovered = set()
    map_path = paths.osu_root() / 'osu!.db'
    # Search exhausts the stream and verifies its entire digest before
    # returning results. If damaged, discard partial results and rebuild once.
    try:
        total, found = search_beatmaps(iter_search_beatmap_rows(map_path), query,
                                       found_collection_hashes=discovered, **params)
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
        print(f'osu-tools: search index invalid ({exc}); rebuilding...', file=sys.stderr)
        _, _, maps = cached_beatmaps(map_path, refresh=True)
        discovered.clear()
        total, found = search_beatmaps(maps, query,
                                       found_collection_hashes=discovered, **params)
    if hashes is not None:
        unresolved = len(hashes - discovered)
    t_searched = time.perf_counter()
    if args.json:
        print(json.dumps({'matching_count': total, 'returned_count': len(found),
                          'collection_unresolved': unresolved,
                          'native_mode_filter': args.mode,
                          'beatmaps': [as_record(b) for b in found]},
                         ensure_ascii=False, indent=2))
    else:
        print(f'{total:,} installed difficulty match(es); showing {len(found)} '
              f'(native mode filter, not played convert mode)')
        if hashes is not None and unresolved:
            print(f'NOTE: {unresolved} unresolved collection checksum(s) were not searched.')
        for map_ in found:
            mode = as_record(map_)['native_mode_name']
            loved = ' | Loved' if map_.ranked_status == 7 else ''
            print(f'{map_.label} | {mode} | id {map_.beatmap_id} | '
                  f'set {map_.beatmapset_id}{loved}')
        if not total:
            print('No installed difficulties matched the specified filters.')
    if args.timings:
        print(f'Timings: setup {t_loaded-t0:.3f}s, search+verified-index {t_searched-t_loaded:.3f}s, '
              f'total {t_searched-t0:.3f}s', file=sys.stderr)
    return 0


def _switch_list(installs):
    root, active_name = installs.active()
    entries = installs.load()
    width = max((len(name) for name in entries), default=0)
    for name, folder in sorted(entries.items()):
        notes = installs.folder_notes(Path(folder))
        suffix = f'  [{"; ".join(notes)}]' if notes else ''
        print(f'{"*" if name == active_name else " "} {name:<{width}}  {folder}{suffix}')
    if root is None:
        print(f'No active install: {paths.path_file()} is missing or empty.')
    elif active_name is None:
        print(f'? {root}  (active, not registered; add it with: osu switch add NAME "{root}")')
    if not entries:
        print('No installs registered. Add one with: osu switch add NAME /path/to/osu!  '
              '(or: osu switch import)')
    conflict = installs.override_conflict()
    if conflict:
        print(f'Warning: {conflict}')


def _game_running():
    from .safety import game_is_running
    try:
        return game_is_running()
    except SafetyError:
        return False


def _stop_watcher(running):
    """Restart-by-stopping: the next `osu` launch starts a watcher on the new install."""
    import os
    import subprocess
    tool = Path(os.environ.get('OSU_TOOLS_DIR', '~/.local/share/osu-tools')).expanduser() / 'osu-current'
    if not os.access(tool, os.X_OK):
        print(f'  note: a map watcher (pid {running[0]}) is still watching the previous install; '
              'stop it with: osu current stop')
        return
    subprocess.run([str(tool), 'stop'], check=False)
    print('  stopped the map watcher (it was watching the previous install); `osu` starts a fresh one')


def main_switch(argv=None):
    from . import installs
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in installs.SUBCOMMANDS and not argv[0].startswith('-'):
        argv.insert(0, 'use')
    parser = argparse.ArgumentParser(
        prog='osu switch', formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Switch between named osu! game folders. The active one is whatever your\n'
                    f'osupath file ({paths.path_file()}) points at, so switching by hand still works.',
        epilog='examples:\n  osu switch                         list installs\n'
               '  osu switch import                  adopt osupath.big, osupath.lite, ...\n'
               '  osu switch add lite ~/osu-lite/osu!\n  osu switch lite                    make it the active install')
    sub = parser.add_subparsers(dest='command')
    sub.add_parser('list', help='show installs and which one is active (default)')
    add = sub.add_parser('add', help='register a game folder under a name')
    add.add_argument('name')
    add.add_argument('folder')
    remove = sub.add_parser('remove', help='forget a name (never touches files)')
    remove.add_argument('name')
    sub.add_parser('current', help='print the active install')
    sub.add_parser('import', help='adopt osupath.<name> files next to the osupath file')
    use = sub.add_parser('use', help='make a registered install the active one (the default for a bare name)')
    use.add_argument('name')
    args = parser.parse_args(argv)
    command = args.command or 'list'
    if command == 'list':
        _switch_list(installs)
    elif command == 'add':
        for note in installs.add(args.name, args.folder):
            print(f'  note: {note}')
        print(f"Registered '{args.name}'. Activate it with: osu switch {args.name}")
    elif command == 'remove':
        installs.remove(args.name)
        print(f"Forgot '{args.name}' (no files were touched).")
    elif command == 'current':
        root, name = installs.active()
        if root is None:
            print(f'No active install: {paths.path_file()} is missing or empty.', file=sys.stderr)
            return 1
        print(f'{name or "(not registered)"}: {root}')
    elif command == 'import':
        adopted, skipped = installs.import_siblings()
        for name in adopted:
            print(f"Adopted '{name}'.")
        for line in skipped:
            print(f'  skipped {line}')
        if not adopted and not skipped:
            print(f'No osupath.<name> files found next to {paths.path_file()}.')
    else:
        was_running = _game_running()
        result = installs.activate(args.name)
        if result.changed:
            print(f"Switched to '{result.name}' ({result.path}). The next `osu` launch uses it.")
        else:
            print(f"'{result.name}' is already the active install ({result.path}).")
        for note in result.notes:
            print(f'  note: {note}')
        if was_running and result.changed:
            print('  note: osu! is running; it keeps its current install until you restart it')
        elif result.changed:
            watchers = installs.running_watchers()
            if watchers:
                _stop_watcher(watchers)
        conflict = installs.override_conflict()
        if conflict:
            print(f'Warning: {conflict}')
    return 0


def main_doctor(argv=None):
    import importlib.util
    import shutil
    parser = argparse.ArgumentParser(description='Check osu-tools setup without starting background tasks')
    parser.add_argument('--deep', action='store_true', help='Count beatmap folders (slower on large libraries)')
    args = parser.parse_args(argv)
    print('osu-tools diagnostics')
    from . import installs
    root, install_name = installs.active()
    print(f'  Game folder: {paths.osu_root()} (from {paths.install_source()}'
          + (f'; active install: {install_name}' if install_name else '') + ')')
    conflict = installs.override_conflict()
    if conflict:
        print(f'  WARNING: {conflict}')
    for label, p in [('Songs', paths.songs_dir()), ('osu!.db', paths.osu_root()/'osu!.db'),
                     ('collection.db', paths.osu_root()/'collection.db'),
                     ('scores.db', paths.osu_root()/'scores.db'), ('Current state', paths.state_file())]:
        print(f'  {label}: {"OK" if p.exists() else "missing"} ({p})')
    for command in ['inotifywait', 'ffmpeg', 'ffprobe']:
        print(f'  {command}: {"OK" if shutil.which(command) else "missing"}')
    for module in ['rosu_pp_py', 'librosa', 'numpy', 'soundfile']:
        print(f'  Python {module}: {"OK" if importlib.util.find_spec(module) else "optional / not installed"}')
    try:
        from .api import credentials
        credentials()
        print('  osu! API credentials: configured')
    except Exception as e:
        print('  osu! API credentials: not ready (' + str(e).split(';')[0] + ')')
    if args.deep:
        import os
        if paths.songs_dir().is_dir():
            count = sum(e.is_dir(follow_symlinks=False) for e in os.scandir(paths.songs_dir()))
            try: limit = int(Path('/proc/sys/fs/inotify/max_user_watches').read_text().strip())
            except (OSError, ValueError): limit = None
            print(f'  Inotify direct beatmap folders: {count}, configured watches: {limit}')
    return 0


def run(main):
    try:
        return main()
    except (OSError, FormatError, SafetyError, ValueError) as exc:
        print(f'osu-tools: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:
        from .api import ApiError
        if isinstance(exc, ApiError):
            print(f'osu-tools API: {exc}', file=sys.stderr)
            return 1
        raise
