# PP/SR upstream checks

`osu-tools` uses `rosu-pp-py` for estimated offline calculations. osu!'s official
ruleset/difficulty source is **C#** in [`ppy/osu`](https://github.com/ppy/osu);
`rosu-pp-py` is a **separately maintained Python binding to a Rust port**. The
latest published Python package can lag deployed osu! updates. Do **not**
assume a new GitHub commit or wheel automatically matches the live website.

The July 2026 standard/taiko/catch recalculation is already live, while the
April 2026 `rosu-pp-py` 4.0.2 release predates it. Local pp and SR remain
estimates; `osu scores pp --official` provides current online references when
possible. `lazer=False` is a scoring-mode option, not a formula version switch.

## Commands

```bash
osu pp-engine status              # show cached report; no network
osu pp-engine check               # fetch current public upstream metadata
osu pp-engine check --json        # machine-readable result
osu pp-engine watch enable        # opt in to checks before launching osu!
osu pp-engine watch enable --interval-days 14
osu pp-engine watch status
osu pp-engine watch disable
```

The opt-in watch runs **at most once every seven days by default**, before the
normal `osu` launch, and skips the network on other launches. If a check is
due it may add several seconds to that launch, depending on GitHub/PyPI
latency. `OSU_TOOLS_SKIP_PRELAUNCH=1 osu` bypasses the hook for one launch.
A failed network check does not block the game or discard the previous report.
No daemon or background process is installed.

Checks query **only** the latest commits in the four difficulty code folders
of `ppy/osu` (using GitHub's public REST API) and the latest published
`rosu-pp-py` version from PyPI. Reports are written to the private file
`~/.cache/osu-tools/pp-engine-report.json`; the opt-in configuration is at
`~/.config/osu-tools/pp-engine-watch.json`. Neither requires osu! API credentials.
No map data, scores, replays, or credentials are transmitted.

### How to interpret alerts

* A change in an official difficulty folder means **source changed since the
  previous check**, **not** that a PP rework was necessarily deployed.
* A newer `rosu-pp-py` release means a **new package is available**, **not**
  that it implements the latest official formulas.
* The report always records `current_official_formula_verified: false` until
  a real calculation-engine compatibility check is developed.

**This checker does not download, compile, or install any executable code.**
There is currently no supported way to safely `git pull ppy/osu` and replace
`rosu-pp-py`: their languages and APIs differ. Even `pip install -U
rosu-pp-py` cannot make an unported algorithm current. When a compatible,
independently verifiable engine appears, upgrading it should be a separate,
explicit, version-pinned action with regression tests against official
references, not an automatic arbitrary GitHub build on game launch.
