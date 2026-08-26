"""Write the OpenAPI 3.1 schema to a file, deterministically.

    python -m chase.scripts.dump_openapi ../../packages/api-client/openapi.json

Determinism is a Phase 1 exit criterion, not a nicety: ``make gen-client`` runs
twice in CI and the second run must produce byte-identical output, which is what
makes "hand-editing the generated client is a lint failure" enforceable by a
``git diff --exit-code`` instead of by asking people nicely.

Two things make it deterministic: ``sort_keys`` (FastAPI builds the schema from
dict iteration order, which is insertion order and therefore sensitive to import
order) and a trailing newline (so the file is POSIX-clean and git does not report
"\\ No newline at end of file" forever).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def build_schema() -> dict[str, Any]:
    # Imported inside the function so `--help`-style usage errors do not first
    # pay for constructing the whole application.
    from chase.main import create_app

    schema: dict[str, Any] = create_app().openapi()
    return schema


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2

    target = Path(argv[1])
    target.parent.mkdir(parents=True, exist_ok=True)

    serialized = json.dumps(build_schema(), indent=2, sort_keys=True, ensure_ascii=False)
    target.write_text(serialized + "\n", encoding="utf-8")

    print(f"wrote {target} ({len(serialized) + 1} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
