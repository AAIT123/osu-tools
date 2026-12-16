# Local saved-score browser

`osu scores` reads **saved local plays** from osu!stable's `scores.db`, using
osu-tools' existing verified, readable `scores-*.jsonl` library index.
No OAuth key, replay parsing, background daemon, network request, or write to an
osu! database is needed. The tool rebuilds only a stale or damaged readable
index. This also works while offline.

## Commands

```sh
osu scores                              # 20 most recently saved scores
osu scores recent --limit 10 --mode taiko
osu scores best --limit 10             # highest raw score, NOT pp
osu scores map ~/path/to/difficulty.osu
osu scores map :current                # same as bare 'map'; heuristic tracker
osu scores map e6d1...32-character-md5
osu scores search 'Kobaryo' --mode mania
osu scores recent --player 'Username' --json
```

Use `--limit 1..100` and optionally `--mode std|taiko|catch|mania`,
`--player NAME`, or `--json`. `--player` is an exact case-insensitive username
match. `search` matches installed map title, artist, or difficulty text,
case-insensitively; it doesn't search online beatmaps. `map` defaults to the
last tracked `.osu` file (`osu-current` is a heuristic, not guaranteed live
state) and also accepts a checksum directly. Both `recent` and `search` operate
on saved score **records**, not unique beatmaps.

The **played ruleset** of the score is used for `--mode`, so a native standard
beatmap played as a taiko convert will match `--mode taiko` when the local score
record says taiko. The score's map label comes from `osu!.db`, independently of
played mode. All dates are UTC. Accuracy is computed from local hit counts for
the recorded ruleset; when hit counts are zero, accuracy is shown as unknown.
The raw score sort is **not** a pp ranking or an online leaderboard.

## Limitations and privacy

- This reflects **only scores actually saved to `scores.db`**. Failed, quit,
  unsaved, or missing imported scores may be absent.
- The readable cache contains private play history. Avoid publishing it to Git
  or sharing `--json` output unless you intend to.
- `scores.db` isn't modified; the score index is verified against the original
  file's metadata, checksummed and rebuilt if damaged. A corrupted original
  database remains an error.
- Online profile and leaderboard lookups remain separate: `osu profile` and
  `osu compare` require API credentials. `osu compare --legacy-only` requests
  only legacy scores from the public osu! API, where supported.

The installed launcher routes `osu scores` directly to `osu-scores`; all
existing launcher subcommands and the prelaunch behavior remain unchanged.
The direct executable is at `~/.local/share/osu-tools/osu-scores`.

## Saved-play insights

The new insight commands read the **same verified score JSONL** as `recent`,
`best`, `map`, and `search`, without another database format or service:

```sh
osu scores summary                    # saves, unique difficulties, per-mode averages
osu scores summary --mode taiko
osu scores summary --json             # script-friendly aggregates
osu scores pbs --mode taiko           # one highest raw saved score per player/map/mode/mods
osu scores pbs 'Kobaryo' --limit 10   # filter by installed artist/title/difficulty
osu scores pbs --player 'Username' --json
```

`summary` reports how many **saved score records** exist per played mode,
how many difficulty checksums occur, the mean **per-play** hit accuracy among
records with nonzero hit counts, the latest saved score, and the most played
installed difficulty (by number of locally saved scores). The overall unique
count includes a checksum once even if it appears under multiple played modes.
The mode-specific counts use the recorded ruleset, so converts are counted
correctly. No scores saved means no recorded plays; it does not prove the map
was never attempted.

`pbs` means **best among saved local records**, not an official online personal
best and **not pp**. The grouping includes player (case-insensitive), exact
`.osu` difficulty checksum, played ruleset, and exact mod bitmask. A score with
HR is a different group from NM; a standard map played as taiko is a different
group from playing it in standard. The output is sorted by **raw score** within
these groups. This is useful for finding local records without letting many
repeated scores from one marathon dominate every result, but raw scores across
maps or rulesets are not directly comparable measures of skill.

These commands never edit `scores.db`, collections, replays, or cached index
format. The first run may rebuild an outdated index; subsequent runs verify
and reuse it. Local JSON output contains personal play history, so keep it
private if appropriate.

## On-demand estimated legacy pp

**Experimental, read-only:** `osu scores pp` calculates *estimated* pp for up
to 20 **recent locally saved plays** per invocation, using their recorded hit
counts, combo, mods, played ruleset, and a checksum-verified installed `.osu`
file. This is **not a ranking by pp**: it selects recent saved plays and
calculates estimates for those. Unlike `osu scores pbs` and `best`, it uses
`rosu-pp-py` and may take noticeable time to read/calculate each map.

```sh
osu scores pp --mode taiko --limit 5
osu scores pp 'Kobaryo' --limit 10
osu scores pp --mode mania --json
```

The map lookup is limited to the installed difficulty's **known folder** from
`osu!.db`. Files are MD5-verified before calculation; missing, modified, oversized,
or unavailable files are reported as skipped. A native standard beatmap can be
converted to taiko/catch/mania if the recorded play is in that mode; **no
other native mode can convert**. Unsupported assist/practice mods and saved
scores with no recorded hit counts are also skipped, never guessed.

The command supports both modern `rosu-pp-py` `Performance` and older
`Calculator` interfaces. For modern engines it explicitly uses **legacy**
(`lazer=False`) settings. Its estimates may differ from pp awarded at the
original play date, from online scores, or between pp algorithm releases.
It never edits scores, replays, beatmaps, collection databases, or the readable
index itself. The index may be transparently rebuilt if stale, as with other
`osu scores` commands. **No background calculation** runs when launching osu!.


## Estimated pp ranking within a recent window

`osu scores pp-top` **ranks the most recent N matching locally saved plays by
estimated pp**, not their raw score. To keep it responsive on low-end machines,
it considers **50 recent scores by default** (`--window` accepts 1–200) and
shows up to 20 ranked results. Older plays outside the selected window are
**not evaluated**; this is **not an all-time, comprehensive top-plays list**.

```sh
osu scores pp-top --mode taiko --window 50 --limit 10
osu scores pp-top 'Kobaryo' --window 100 --limit 15
osu scores pp-top --mode mania --window 20 --json
osu scores pp-top --all-plays --window 25 --limit 10
```

By default the list keeps only the highest estimated pp result from each
**player + exact difficulty checksum + played mode + mods** combination within
the recent window; `--all-plays` displays repeated attempts separately.
Unsupported calculations and missing files are excluded from ranking, with
skip counts and sample reasons reported. A single checksum-verifying folder
locator is shared across calculation batches. These are approximate legacy
pp values, **not official online pp** or your awarded pp on the play date.
Nothing is cached beyond the existing readable score and beatmap indexes, and
nothing is written to osu!'s files. Larger windows may be noticeably slower.


## July 2026 calculation update: local estimates vs current website

**Formula provenance matters.** osu! introduced major difficulty/pp changes in
July 2026 for **standard, taiko and catch**. The published rosu-pp-py **4.0.2**
was released in April 2026, prior to that update. `lazer=False` means
**legacy score handling**, *not* the July 2026 difficulty formulas. A newer
locally installed package version alone is not proof that it matches the site.

Source: https://osu.ppy.sh/home/news/2026-07-03-performance-points-star-rating-updates
and https://pypi.org/project/rosu-pp-py/ .

Both `osu scores pp` and `osu scores pp-top` now print a formula-provenance
warning to stderr and include a `calculator` object in JSON results. Their
locally estimated values and recent-window rankings may differ from live osu!.

To **compare against current osu! values**, explicitly request API results:

```sh
osu scores pp --mode taiko --limit 5 --official
osu scores pp 'Kobaryo' --limit 3 --official --json
```

This does **not** replace the local estimate or make an arbitrary unsent score
have official pp. Each result contains `official_stars` (current API difficulty
for the beatmap ID, played ruleset and legacy mod bitmask, where available) and
`official_pp` (currently awarded pp from a matching *submitted* score ID).
Unsubmitted plays or maps missing online IDs have no `official_pp`; errors are
reported per result and no invented pp is supplied. Exactly matching score
IDs and beatmap IDs are checked before accepting server pp.

`--official` is only available on `pp` and requires `--limit 5` or fewer to
bound API traffic. It requires the same optional credentials as `osu profile`,
contacts osu! only when requested, and sends **IDs and mods**, not local hit
counts, filenames, private replay data, or local score rows. The client does
not write any osu! database. The website's score pp can be null for
unranked maps, restricted scores or unavailable submissions. Live API
comparisons should be tested with your own account: the automated tests use
mocked API responses, not the live service.

`pp-top` intentionally stays an offline **older-formula estimate** until a
calculator implementing the July rework becomes available and is verified.
Do not mistake its ranking for the site's current top plays.
