"""Read-only upstream calculation tracking; no executable update from GitHub.

The official osu! difficulty engine is C# and rosu-pp-py is an independently
ported Python extension. Neither a newer upstream commit nor a newer wheel is
proof of matching deployed osu! pp formulas. Keep those claims separate.
"""
import argparse
from datetime import datetime, timezone
from importlib import metadata
import json
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import paths
from .prelaunch import _atomic_json, _safe_read_json

SCHEMA = 1
DEFAULT_DAYS = 7
MAX_DAYS = 30
MAX_RESPONSE = 2 * 1024 * 1024
# Track only calculation-related directories, not unrelated osu! UI commits.
OFFICIAL_PATHS = {
    'std': 'osu.Game.Rulesets.Osu/Difficulty',
    'taiko': 'osu.Game.Rulesets.Taiko/Difficulty',
    'catch': 'osu.Game.Rulesets.Catch/Difficulty',
    'mania': 'osu.Game.Rulesets.Mania/Difficulty',
}
PYPI_URL = 'https://pypi.org/pypi/rosu-pp-py/json'
COMMIT_URL = 'https://api.github.com/repos/ppy/osu/commits'
SHA = re.compile(r'^[a-f0-9]{40}$')
VERSION = re.compile(r'^\d+\.\d+\.\d+(?:[a-zA-Z0-9.+-]*)?$')


def config_path():
    return paths.config_dir() / 'pp-engine-watch.json'


def report_path():
    return paths.cache_dir() / 'pp-engine-report.json'


def _read_report():
    try:
        report = _safe_read_json(report_path())
    except (OSError, ValueError, TypeError):
        return {}
    return report if isinstance(report, dict) and report.get('schema') == SCHEMA else {}


def _watch_config():
    try:
        value = _safe_read_json(config_path())
    except FileNotFoundError:
        return {'schema': SCHEMA, 'enabled': False, 'interval_days': DEFAULT_DAYS}
    if (not isinstance(value, dict) or value.get('schema') != SCHEMA
            or type(value.get('enabled')) is not bool
            or type(value.get('interval_days')) is not int
            or not 1 <= value['interval_days'] <= MAX_DAYS):
        raise ValueError('Invalid pp-engine watch configuration')
    return value


def _fetch_json(url, timeout=2):
    # Only controlled upstream URLs; never follow user-provided addresses.
    if not (url == PYPI_URL or url.startswith(COMMIT_URL + '?')):
        raise ValueError('Refusing unrecognized update source')
    request = Request(url, headers={
        'User-Agent': 'osu-tools-pp-upstream-check/1',
        'Accept': 'application/vnd.github+json' if url.startswith(COMMIT_URL) else 'application/json',
    })
    with urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_RESPONSE + 1)
    if len(data) > MAX_RESPONSE:
        raise ValueError('Upstream response exceeds size limit')
    return json.loads(data.decode('utf-8'))


def _installed():
    try:
        return metadata.version('rosu-pp-py')
    except metadata.PackageNotFoundError:
        return None


def _triplet(value):
    # Comparable for stable releases only. Do not silently misorder pre-releases.
    if isinstance(value, str) and re.fullmatch(r'\d+\.\d+\.\d+', value):
        return tuple(map(int, value.split('.')))
    return None


def _check_sources(*, fetch=_fetch_json):
    commits = {}
    for mode, path in OFFICIAL_PATHS.items():
        url = COMMIT_URL + '?' + urlencode({'path': path, 'per_page': 1})
        data = fetch(url)
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise ValueError(f'Unexpected official {mode} commit response')
        item = data[0]
        sha = item.get('sha')
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise ValueError(f'Invalid upstream {mode} commit identifier')
        commits[mode] = {'sha': sha, 'url': f'https://github.com/ppy/osu/commit/{sha}'}
    data = fetch(PYPI_URL)
    latest = (data.get('info') or {}).get('version') if isinstance(data, dict) else None
    if not isinstance(latest, str) or not VERSION.fullmatch(latest) or len(latest) > 64:
        raise ValueError('Unexpected rosu-pp-py package version')
    return commits, latest


def _summary(previous, commits, latest, installed):
    old = previous.get('official_commits') or {}
    changed = [mode for mode in OFFICIAL_PATHS
               if mode in old and isinstance(old[mode], dict)
               and old[mode].get('sha') != commits[mode]['sha']]
    installed_triplet, latest_triplet = _triplet(installed), _triplet(latest)
    newer_wheel = (installed_triplet is not None and latest_triplet is not None
                   and latest_triplet > installed_triplet)
    return {
        'schema': SCHEMA,
        'checked_at': datetime.now(timezone.utc).isoformat(),
        'checked_unix': time.time(),
        'source': 'ppy/osu (calculation directory commits) + PyPI rosu-pp-py',
        'official_commits': commits,
        'upstream_changes_since_previous_check': changed,
        'first_check': not bool(old),
        'latest_pypi_version': latest,
        'installed_pypi_version': installed,
        'newer_python_package_available': newer_wheel,
        'current_official_formula_verified': False,
        'note': ('GitHub commits may be undeployed or unrelated to pp and are NOT installable '
                 'Python formulas. New wheels are not proof of matching deployed osu! pp. '
                 'We have not verified a Python engine port of the July 2026 update.'),
    }


def _show(report, *, json_output=False):
    if json_output:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    if not report:
        print('No upstream check saved yet. Run: osu pp-engine check')
        return
    print('PP/SR upstream check:', report.get('checked_at', 'unknown time'))
    print('rosu-pp-py: installed', report.get('installed_pypi_version') or 'missing',
          '| latest published', report.get('latest_pypi_version') or 'unknown')
    for mode, entry in (report.get('official_commits') or {}).items():
        print(f'  official {mode}: {entry["sha"][:12]} (calculation-directory latest commit)')
    if report.get('first_check'):
        print('Baseline recorded; changes will be detected on subsequent checks.')
    elif report.get('upstream_changes_since_previous_check'):
        print('POTENTIAL UPSTREAM CHANGES:', ', '.join(report['upstream_changes_since_previous_check']))
    else:
        print('No new calculation-directory commits since the previous check.')
    if report.get('newer_python_package_available'):
        print('A newer rosu-pp-py package exists, but formula compatibility is UNVERIFIED.')
    print('Local pp formula is NOT verified against the currently deployed official algorithm.')
    print('Official C# cannot be installed as a Python wheel. No software was changed.')


def main_pp_engine(argv=None):
    parser = argparse.ArgumentParser(description='Track official osu! calculation changes and Python engine releases')
    parser.add_argument('command', nargs='?', choices=['status', 'check', 'watch'], default='status')
    parser.add_argument('action', nargs='?', choices=['enable', 'disable', 'status'])
    parser.add_argument('--interval-days', type=int, default=DEFAULT_DAYS)
    parser.add_argument('--scheduled', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--quiet', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.command == 'watch':
        if args.action in (None, 'status'):
            config = _watch_config()
            print(f'Prelaunch pp-engine watch: {"on" if config["enabled"] else "off"}; '
                  f'every {config["interval_days"]} day(s)')
            return 0
        if not 1 <= args.interval_days <= MAX_DAYS:
            parser.error('--interval-days must be between 1 and 30')
        config = {'schema': SCHEMA, 'enabled': args.action == 'enable',
                  'interval_days': args.interval_days}
        _atomic_json(config_path(), config)
        print('PP-engine upstream checks ' + ('enabled' if config['enabled'] else 'disabled') +
              f'; interval: {args.interval_days} day(s). No automatic software installation.')
        return 0
    if args.action is not None:
        parser.error('Only watch accepts an enable/disable action')
    if args.command == 'status':
        _show(_read_report(), json_output=args.json)
        return 0
    config = _watch_config()
    previous = _read_report()
    if args.scheduled:
        if not config['enabled']:
            return 0
        # no network on most launches, including immediately after a check.
        if time.time() - previous.get('checked_unix', 0) < config['interval_days'] * 86400:
            return 0
    try:
        commits, latest = _check_sources()
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        if not args.quiet:
            print(f'Upstream check unavailable: {exc}. Existing calculator unchanged.', file=sys.stderr)
        return 1 if not args.scheduled else 0
    report = _summary(previous, commits, latest, _installed())
    _atomic_json(report_path(), report)
    if args.scheduled:
        if report['upstream_changes_since_previous_check'] or report['newer_python_package_available']:
            print('osu-tools: pp/SR upstream change detected; run `osu pp-engine status` for details.',
                  file=sys.stderr)
    elif not args.quiet:
        _show(report, json_output=args.json)
    return 0
