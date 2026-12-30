"""Only the last confirmed profile and screen availability belong to launch state."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile

from podle.config import catalog_profile_path, home, list_profiles, load_profile


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', delete=False)
    tmp = Path(out.name)
    try:
        with out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Selection:
    profile: str
    screens_enabled: bool


class LaunchStore:
    def __init__(self, root: Path | None = None):
        self.path = (home() if root is None else root) / 'state' / 'launch.json'
        self._saved = None

    @staticmethod
    def _read(path: Path) -> Selection | None:
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise ValueError(f'{path.name} is unreadable or damaged; back it up and repair it locally') from None
        if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1:
            raise ValueError(f'{path.name} has an unsupported schema; update Illuminate or repair it locally')
        if not isinstance(value.get('profile'), str) or type(value.get('screens_enabled')) is not bool:
            raise ValueError(f'{path.name} has invalid launch settings; back it up and repair it locally')
        return Selection(value['profile'], value['screens_enabled'])

    def read(self) -> Selection | None:
        self._saved = self._read(self.path)
        return self._saved

    def save(self, profile: str, screens_enabled: bool) -> None:
        value = Selection(profile, screens_enabled)
        if self._saved == value:
            return
        try:
            # Never overwrite an unreadable or newer record, including one placed here after startup.
            if self._read(self.path) != value:
                write_atomic(self.path, json.dumps({'version': 1, **vars(value)}).encode())
        except (OSError, ValueError):
            raise ValueError('profile applied live but launch settings could not be saved; check the local state folder and retry') from None
        self._saved = value


def resolve(explicit: str | None, saved: Selection | None) -> str:
    slug = explicit if explicit is not None else (saved.profile if saved else None)
    if slug not in list_profiles():
        raise ValueError('choose an installed profile explicitly (illuminate list; lights.ps1 -Name <slug>)')
    try:
        load_profile(catalog_profile_path(slug))
    except (OSError, ValueError):
        if explicit is None:
            raise ValueError("the saved profile could not be loaded; choose an installed profile explicitly "
                             "(illuminate list; lights.ps1 -Name <slug>)") from None
        raise
    return slug
