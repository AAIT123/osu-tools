# osu fetch: download the beatmapsets you are missing

`osu fetch` works out which beatmapsets you lack (from `osu!.db` *and* the folder names in `Songs`, so a deleted
folder still counts as missing) and downloads them into the **active install** (see `osu switch`).
It never downloads unless you say what you want, and `--dry-run` shows the plan first.

```bash
osu fetch --ranked --loved --all-time --video --dry-run     # exact counts first
osu fetch --ranked --year 2026 --max-gb 50                  # this year's ranked maps, stop at ~50 GB
osu fetch --played                                          # your most-played list
osu fetch --collection "Farm maps"                          # a collection's missing maps
osu fetch --probe                                           # test each source with one set, install nothing
osu fetch --status                                          # what failed, and why
```

Close osu! first (it refuses to run otherwise; `--force` overrides). Afterwards open osu!, which imports the new
folders. Every run is resumable: finished sets are skipped, and Ctrl-C is safe.

## What to get
| flag | meaning |
|---|---|
| `--ranked`, `--loved` | listed from the osu! API, newest first. Needs `--year`, `--since YYYY-MM-DD` or `--all-time` |
| `--played [--user NAME]` | the user's most-played list (default user: the name in `osu!.db`) |
| `--collection NAME` | maps in that collection you do not have. Maps osu! already knows resolve offline; the rest are looked up once by checksum and remembered |

The API needs the same credentials as `osu profile` (`OSU_API_CLIENT_ID` / `OSU_API_CLIENT_SECRET`).

## Where from (`--source`)
* **`mirrors`** (default): community mirrors, rotated, one request every `--delay` seconds each. Defaults, from each
  service's own documentation (December 2026): **hinai** (`/d/{id}?redirect=true`: picks osu.direct for ranked/loved
  and a video specialist for maps with video, then redirects, so the bytes do not pass through its servers),
  **osu.direct**, **Sayobot** (answers 403 for sets it lacks, which is treated as "not here") and **Beatconnect**
  (no known no-video form, so it is skipped in no-video runs). Catboy and Nerinyan are not defaults: catboy answered
  403 to a first probe, and Nerinyan is reported down. Pick a subset with `--mirrors hinai,sayobot`. A mirror that
  rate limits you is backed off by its `Retry-After`; one that keeps failing is benched for 30 minutes.
  **None of this has been tested against the live services by the author**: `osu fetch --probe` asks each mirror for
  the first bytes of three sets, shows the reason for any refusal and says whether a mirror lacks the sets or looks
  dead. `~/.config/osu-tools/mirrors.json` replaces the list (`[{"name", "video", "novideo", "missing": [403]}]`,
  `{id}` placeholder, https only, `"novideo": null` if there is no such form).
* **`official`**: osu!'s own download, the way Collection Manager does it. It needs your logged-in **`osu_session` cookie**
  (`$OSU_SESSION`, or `~/.config/osu-tools/session`, chmod 600). While logged in to osu.ppy.sh, open your browser's
  developer tools (F12) > Storage (Firefox) or Application (Chromium) > Cookies > osu.ppy.sh, and copy the value of
  `osu_session`. To save it without it echoing or entering your shell history:
  `mkdir -p ~/.config/osu-tools; read -rsp 'cookie: ' v; (umask 077; printf %s "$v" > ~/.config/osu-tools/session); unset v`.
  Then `osu fetch --probe --source official` checks it. The cookie
  is sent only to osu.ppy.sh, never to the file server the download redirects to, and never printed.
  **Your account can be temporarily banned from downloading if you go too fast.** Defaults are conservative
  (one request per 21 s, 150 per hour, counted across runs), and a 429 or a rejected session stops official downloads
  for that run. That is about 3,600 sets per day at most, so it suits small jobs, not the whole library.
* **`official-first`**: official while its limits allow, mirrors otherwise.

`--video` asks for the version with video (much larger). Without it, a mirror that ignores the no-video request will
still send the video version, and nothing here can tell the difference in advance.

## Failures are not permanent on weak evidence
| kind | meaning | retried |
|---|---|---|
| `transient` | rate limit, 5xx, network error, truncated or invalid archive | after 30 min, growing |
| `unconfirmed` | every mirror said 404 (they may be down, or lack it) | daily for a week, then weekly |
| `gone` | osu!'s site, with your session, said 404 | never, until `--retry-failed` |

## Safety
* Downloads are unpacked into a staging folder and moved into `Songs` in one rename, so osu! never sees half a set.
* Archive paths are sanitised (no `..`, no absolute paths), the unpacked size is capped, and an archive with no `.osu`
  file is rejected.
* Stops between batches when free space drops below `--min-free-gb` (default 30) or `--max-gb` is reached. It prints an
  average size per set after the first batch so you can project the total.
* One run per install at a time (lock file; a dead run's lock is taken over).

## What has and has not been verified
Tested (against local servers imitating each behaviour, plus ten injected bugs to confirm the tests notice them):
selection and paging logic, retry/backoff, failure classification, the cookie never reaching the file server, hourly
caps surviving restarts, safe unpacking, atomic install, budgets, locking, the running-game check.

**Not tested against the real services**: the mirrors' actual URLs and responses, osu!'s download endpoint with a real
session, the shape of the real `most_played` / `search` responses beyond what their documentation says, and whether
osu!stable imports folders placed in `Songs` the way this assumes. Run `--probe` and a small `--limit 3` job before a
big one.
