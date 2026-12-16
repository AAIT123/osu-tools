"""Resolve osu!stable locations. Reads at most the tiny osupath pointer file; never scans."""
from pathlib import Path
import os

DEFAULT_ROOT = '~/.local/share/osu-wine/osu!'


def path_file() -> Path:
    """osu-winello's switch: the file holding the game folder that osu-wine launches."""
    return Path(os.environ.get('OSU_PATH_FILE') or '~/.local/share/osuconfig/osupath').expanduser()


def parse_install_path(text: str) -> Path | None:
    """Game folder named by the first non-empty line of an osupath file (None if there is none).

    Tolerates surrounding whitespace/CRLF, one pair of quotes, '~', trailing slashes, and a
    path that points at osu!.exe instead of its folder. The `osu` launcher repeats these rules
    in bash; tests keep the two in step.
    """
    line = next((raw.strip() for raw in text.splitlines() if raw.strip()), '')
    if len(line) > 1 and line[0] == line[-1] and line[0] in '"\'':
        line = line[1:-1].strip()
    if not line:
        return None
    path = Path(line).expanduser()
    return path.parent if path.name.lower() == 'osu!.exe' else path


def active_root() -> Path | None:
    """The install osu-wine will launch, or None when the pointer file is missing/empty."""
    try:
        return parse_install_path(path_file().read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError):
        return None


def explicit_songs() -> str | None:
    """$OSU_SONGS as the user set it. The `osu` launcher also exports a value it derived from
    osupath, marked by OSU_SONGS_DERIVED; that is not an override (and can already be stale)."""
    value = os.environ.get('OSU_SONGS')
    if not value or value == os.environ.get('OSU_SONGS_DERIVED'):
        return None
    return value


def install_source() -> str:
    """Where the game folder comes from: 'OSU_SONGS' (explicit), 'osupath' (active install) or 'default'."""
    if explicit_songs():
        return 'OSU_SONGS'
    return 'osupath' if active_root() is not None else 'default'


def songs_dir() -> Path:
    explicit = explicit_songs()
    if explicit:
        return Path(explicit).expanduser()
    root = active_root()
    return (root if root is not None else Path(DEFAULT_ROOT).expanduser()) / 'Songs'


def osu_root() -> Path:
    return songs_dir().parent


def state_file() -> Path:
    return Path(os.environ.get('OSU_CURRENT_STATE', '~/.cache/osu-current-map')).expanduser()


def cache_dir() -> Path:
    return Path(os.environ.get('XDG_CACHE_HOME', '~/.cache')).expanduser() / 'osu-tools'


def config_dir() -> Path:
    return Path(os.environ.get('XDG_CONFIG_HOME', '~/.config')).expanduser() / 'osu-tools'


def current_map() -> Path:
    p = state_file()
    try:
        path = Path(p.read_text(encoding='utf-8').strip())
    except OSError as exc:
        raise FileNotFoundError(f'No tracked beatmap in {p}; is osu current watch running?') from exc
    if not path.is_file():
        raise FileNotFoundError(f'Tracked beatmap is no longer present: {path}')
    return path
