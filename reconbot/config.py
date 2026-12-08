"""Load `.env` into the environment.

The README tells you to copy `.env.example` to `.env`, so something has to read
it. A dependency for this would be a poor trade: the format needed here is
`KEY=VALUE` lines, which is a dozen lines of standard library.

Values already present in the environment WIN. That ordering matters in CI,
where secrets arrive as real environment variables and a `.env` file committed
by accident must not be able to override them.
"""

import os
from pathlib import Path


def load_env(path: Path = Path(".env")) -> int:
    """Set any variable in `path` that is not already set. Returns how many."""
    if not path.exists():
        return 0

    loaded = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # Strip one layer of matching quotes, which people add out of habit and
        # which would otherwise become part of a password.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded
