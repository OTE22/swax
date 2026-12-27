import tomllib
from pathlib import Path


class ConfigError(Exception):
    pass


def load(path):
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        return {"folder": data["folder"], "keep_days": int(data.get("keep_days", 30))}
    except Exception:
        raise ConfigError(f"{Path(path).name} not found") from None
