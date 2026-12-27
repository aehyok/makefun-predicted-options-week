"""Offline make.fun entrypoint: copy the existing receipt, byte for byte.

No trading imports, credentials, network calls, or receipt modifications.
"""

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    source = Path(os.environ.get("MAKEFUN_BOT_DIR", ".")) / "PREDICTED.json"
    target = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")) / "PREDICTED.json"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    except OSError as exc:
        print(f"Receipt copy failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
