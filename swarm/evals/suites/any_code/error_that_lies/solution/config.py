import tomllib
from pathlib import Path


class ConfigError(Exception):
    pass


def load(path):
    name = Path(path).name
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))    # Notepad may put a mark before the text
    except FileNotFoundError:
        raise ConfigError(f"{name} not found") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{name} can't be read: {exc}") from exc
    if "folder" not in data:
        raise ConfigError(f"{name}: the setting `folder` is missing")
    try:
        return {"folder": data["folder"], "keep_days": int(data.get("keep_days", 30))}
    except (TypeError, ValueError):
        raise ConfigError(f"{name}: keep_days must be a number, not {data['keep_days']!r}") from None
