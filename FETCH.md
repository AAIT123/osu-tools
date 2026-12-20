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

Every run is resumable: finished sets are skipped, and Ctrl-C is safe. The first line of a run names the install it is
filling (`Target: ... (install: big)`), so check that before a long job.

## How the sets reach osu!
By default (`--install-as osz`) each download is verified and then placed in `Songs` as `ID Artist - Title.osz`. osu!'s
own documentation says to put `.osz` files in the `Songs` folder (or drag them onto the window): the game imports them
and deletes the archives. The files this tool leaves in `Songs` are the downloaded archives themselves, never folders
(a file manager that can browse archives may *show* them as folders). `osu fetch` only reads `osu!.db` and
`collection.db` and never touches `scores.db`. If a set does not show up, think before pressing F5: it rescans the
whole `Songs` folder, and this author has not verified what that does to local scores, so run `osu backup` first.
Verification
reads every member of the archive, because an `.osz` osu! cannot import can leave its import screen stuck. Archives not
yet imported count as already wanted, so a second run does not download them again. `--install-as folder` unpacks them
into folders instead (paths are sanitised); osu! picks those up on its next scan.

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

## Parallelism, speed and rate limits
* **Parallel**: `--workers` downloads at once (default 3). Each set's first choice is mirror number
  `set id mod number of mirrors`, so load spreads evenly; if that mirror fails or lacks the set, the next one in order is
  tried. A mirror that answered 429 is skipped while another is ready, instead of making a worker wait out its
  `Retry-After` (if every mirror is busy it waits for the soonest, and stops cleanly if even that is over ten minutes
  away, without blaming any set). Each mirror gets at least
  `--delay` seconds (default 1.5) between requests, a 429 makes it back off by its `Retry-After`, and a mirror that
  keeps failing is benched for 30 minutes. That keeps you well-behaved; it cannot promise a mirror never limits you.
* **Bandwidth**: not capped by default, so a big run can fill your connection and lag online play. `--max-mbps N` caps
  the *total* across all workers (e.g. `--max-mbps 60` on a 100 Mbit/s line).
* **Official** downloads have their own, stricter limits (see above).
* **osu! API (the listing that `--dry-run` also does)**: requests start at least `--api-delay` seconds apart (default 1.2,
  so under 60 a minute, which is what osu!'s documentation asks of API clients). Going faster is allowed but warned about,
  because exceeding it may get your API token revoked. One budget is shared by `--ranked/--loved`, `--played` and
  `--collection`, and a 429 is retried with a growing wait. A listing without a date range prints the total after the
  first page and an estimated time. Listings are cached for 12 hours, so a real run right after a dry run does not list
  again (`--refresh` forces it).

## Playing while it runs
Installs are separate folders, so playing one install while another is being filled does not touch its files. Before
and during a run the tool checks whether osu! is running **from the install being filled** (it reads which
`osu!.exe` file each running osu! loaded). Another install's osu! is ignored; one it cannot identify is assumed to be
in the way, so it refuses to start, or stops between batches (nothing is lost; run again). `--force` turns the check
off. The run fills the install that was active when it started, even if you `osu switch` later. Downloads compete
with the game for bandwidth, so use `--max-mbps` if you play online meanwhile.

`--video` asks for the version with video (much larger). Without it, a mirror that ignores the no-video request will
still send the video version, and nothing here can tell the difference in advance.

## Failures are not permanent on weak evidence
| kind | meaning | retried |
|---|---|---|
| `transient` | rate limit, 5xx, network error, truncated or invalid archive | after 30 min, growing |
| `unconfirmed` | every mirror said 404 (they may be down, or lack it) | daily for a week, then weekly |
| `gone` | osu!'s site, with your session, said 404 | never, until `--retry-failed` |

## Safety
* A download is verified (valid zip, has `.osu` files, every member readable, sane size) and only then moved into `Songs`
  in one rename, so osu! never sees half a file. A download cut short is caught by its length.
* In `folder` mode archive paths are sanitised (no `..`, no absolute paths).
* Stops between batches when free space drops below `--min-free-gb` (default 30) or `--max-gb` is reached. It prints an
  average size per set after the first batch so you can project the total.
* One run per install at a time (lock file; a dead run's lock is taken over).

## What has and has not been verified
Tested (against local servers imitating each behaviour, plus ten injected bugs to confirm the tests notice them):
selection and paging logic, retry/backoff, failure classification, the cookie never reaching the file server, hourly
caps surviving restarts, safe unpacking, atomic install, budgets, locking, the running-game check.

Checked against the live services by the first user: `--probe` of hinai, osu.direct and Sayobot (zips delivered) and
the official session (logged in, redirects to the file server).

**Not tested end to end against the real services**: a full download and import in osu! itself, the shape of the real
`most_played` / `search` responses beyond what their documentation says, and the identification of a running osu! from
its memory maps on Wine (if your osu! cannot be identified, the tool plays it safe and treats it as in the way). Run a
small `--limit 3` job first.
