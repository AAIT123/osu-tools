"""Named osu! game folders ("installs"), and the osupath file that picks the active one.

The osupath file (osu-winello's switch) is the only source of truth for which install is
active. Nothing about "active" is stored here, so switching by hand (cp osupath.lite osupath)
and switching with `osu switch` can never disagree.
"""
import glob
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

SUBCOMMANDS = ('list', 'add', 'remove', 'current', 'import', 'use')
RESERVED = frozenset(SUBCOMMANDS) | {'help', 'rm', 'path'}
NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


class InstallError(ValueError):
    """A user-correctable problem (bad name, missing folder...). Printed without a traceback."""


@dataclass
class Switched:
    name: str
    path: Path
    changed: bool
    notes: list[str] = field(default_factory=list)


def config_file() -> Path:
    return paths.config_dir() / 'installs.json'


def same(a, b) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def _atomic_write(target: Path, text: str, mode: int = 0o644) -> None:
    target = Path(os.path.realpath(target))  # write through a symlinked pointer file, don't replace it
    fd, tmp = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.tmp', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load() -> dict[str, str]:
    path = config_file()
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise InstallError(f'{path} is not valid JSON ({exc}); fix or delete it') from exc
    entries = data.get('installs') if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in entries.items()):
        raise InstallError(f'{path} has an unexpected layout; fix or delete it')
    return dict(entries)


def _save(entries: dict[str, str]) -> None:
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps({'version': 1, 'installs': entries}, indent=2, sort_keys=True) + '\n')


def check_name(name: str) -> None:
    if not NAME_RE.fullmatch(name):
        raise InstallError(f"Invalid name {name!r}: use letters, digits, '.', '_' or '-' "
                           '(start with a letter or digit, at most 64 characters)')
    if name in RESERVED:
        raise InstallError(f"'{name}' is a command word; pick another name")


def folder_notes(path: Path) -> list[str]:
    if not path.is_dir():
        return ['missing (is its drive mounted?)']
    return [] if (path / 'osu!.exe').exists() else ['no osu!.exe in this folder']


def add(name: str, folder, *, check_exists: bool = True) -> list[str]:
    """Register a folder under a name. Returns non-fatal notes about the folder."""
    check_name(name)
    path = Path(os.path.abspath(Path(folder).expanduser()))
    if path.name.lower() == 'osu!.exe':
        path = path.parent
    if check_exists and not path.is_dir():
        raise InstallError(f'{path} is not a directory')
    entries = load()
    if name in entries:
        raise InstallError(f"'{name}' already exists ({entries[name]}); remove it first")
    for other, other_path in entries.items():
        if same(other_path, path):
            raise InstallError(f"{path} is already registered as '{other}'")
    entries[name] = str(path)
    _save(entries)
    return folder_notes(path)


def remove(name: str) -> None:
    """Forget a name. Never touches the game folder or the osupath file."""
    entries = load()
    if name not in entries:
        raise InstallError(f"No install named '{name}'")
    del entries[name]
    _save(entries)


def active() -> tuple[Path | None, str | None]:
    """(folder osupath points at, its registered name or None)."""
    root = paths.active_root()
    if root is None:
        return None, None
    for name, folder in load().items():
        if same(folder, root):
            return root, name
    return root, None


def activate(name: str) -> Switched:
    entries = load()
    if name not in entries:
        known = ', '.join(sorted(entries)) or 'none registered'
        raise InstallError(f"No install named '{name}' (known: {known})")
    target = Path(entries[name])
    if not target.is_dir():
        raise InstallError(f'{target} does not exist. Is its drive mounted?')
    notes = [f'{target}: {note}' for note in folder_notes(target)]
    current = paths.active_root()
    if current is not None and same(current, target):
        return Switched(name, target, False, notes)
    pointer = paths.path_file()
    if not pointer.parent.is_dir():
        raise InstallError(f'{pointer.parent} not found; this expects osu-winello\'s layout '
                           '(set OSU_PATH_FILE if your osupath file lives elsewhere)')
    try:
        old = pointer.read_text(encoding='utf-8')
        mode = pointer.stat().st_mode & 0o777
    except (OSError, UnicodeDecodeError):
        old, mode = '', 0o644
    first = next((raw.strip() for raw in old.splitlines() if raw.strip()), '')
    value = str(target / 'osu!.exe') if first.lower().endswith('osu!.exe') else str(target)
    _atomic_write(pointer, value + ('' if old and not old.endswith('\n') else '\n'), mode)
    return Switched(name, target, True, notes)


def import_siblings() -> tuple[list[str], list[str]]:
    """Adopt osupath.<name> files that sit next to the pointer file (e.g. osupath.big)."""
    pointer = paths.path_file()
    if not pointer.parent.is_dir():
        raise InstallError(f'{pointer.parent} not found')
    adopted, skipped = [], []
    for sibling in sorted(pointer.parent.glob(glob.escape(pointer.name) + '.*')):
        name = sibling.name[len(pointer.name) + 1:]
        try:
            folder = paths.parse_install_path(sibling.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError):
            skipped.append(f'{sibling.name}: unreadable')
            continue
        if folder is None:
            skipped.append(f'{sibling.name}: no path in it')
            continue
        try:
            add(name, folder, check_exists=False)
            adopted.append(name)
        except InstallError as exc:
            skipped.append(f'{sibling.name}: {exc}')
    return adopted, skipped


def override_conflict() -> str | None:
    """Explain when $OSU_SONGS makes the tools ignore the active install."""
    explicit = paths.explicit_songs()
    root = paths.active_root()
    if not explicit or root is None:
        return None
    songs = Path(explicit).expanduser()
    if same(songs, root / 'Songs'):
        return None
    return (f'$OSU_SONGS is set to {songs}, so osu tools ignore the active install ({root}). '
            'Unset it to make them follow `osu switch`.')


def running_watchers() -> list[int]:
    """PIDs of `osu-current watch` processes (started by the launcher for some install)."""
    found = []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = [a for a in (entry / 'cmdline').read_bytes().split(b'\0') if a]
        except OSError:
            continue
        if len(args) >= 2 and args[-1] == b'watch' and os.path.basename(args[-2]) == b'osu-current':
            found.append(int(entry.name))
    return found
