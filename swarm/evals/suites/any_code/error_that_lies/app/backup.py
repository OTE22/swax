import sys
import time
from pathlib import Path

import config


def main():
    try:
        settings = config.load(sys.argv[1] if len(sys.argv) > 1 else "settings.toml")
    except config.ConfigError as exc:
        print(f"error: {exc}")
        return 1
    limit = time.time() - settings["keep_days"] * 86400
    old = [p.name for p in sorted(Path(settings["folder"]).iterdir()) if p.is_file() and p.stat().st_mtime < limit]
    print(f"{len(old)} old files in {settings['folder']} (older than {settings['keep_days']} days)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
