"""Fill empty secret values in a .env file. Idempotent.

Only ever *fills blanks*. A key that already has a value is left alone, because
regenerating ENCRYPTION_KEY on a database that already holds ciphertext makes
that ciphertext permanently unreadable -- and `make bootstrap` is exactly the
command someone re-runs without thinking.

Local development only. Production secrets come from the platform's secret
manager, never from this script (ENVIRONMENT.md 1).
"""

from __future__ import annotations

import base64
import secrets
import sys
from pathlib import Path

GENERATED = {
    "APP_SECRET": lambda: base64.b64encode(secrets.token_bytes(48)).decode(),
    "ENCRYPTION_KEY": lambda: base64.b64encode(secrets.token_bytes(32)).decode(),
}


def main(env_path: Path) -> int:
    if not env_path.exists():
        print(f"{env_path} does not exist; run `cp .env.example .env` first", file=sys.stderr)
        return 1

    lines = env_path.read_text(encoding="utf-8").splitlines()
    filled: list[str] = []

    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        # An inline `# comment` after the `=` is not a value. Treating it as one
        # is how a blank APP_SECRET silently survives `make bootstrap` and only
        # surfaces as a boot failure in staging.
        value = value.split("#", 1)[0].strip()
        if key in GENERATED and not value:
            lines[index] = f"{key}={GENERATED[key]()}"
            filled.append(key)

    if filled:
        env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"generated: {', '.join(filled)}")
    else:
        print("secrets already present; nothing to do")
    return 0


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else ".env")
    raise SystemExit(main(target))
