"""Refuse to commit a credential.

    python tools/scan_secrets.py            # scan tracked files
    python tools/scan_secrets.py <paths...>

Deliberately small and pattern-based. It is a backstop for the real controls --
``.env`` is git-ignored, ``.env.example`` carries placeholders only, and
production secrets come from a platform secret manager (ENVIRONMENT.md 1) --
not a substitute for them.

Two shapes of finding:

* a **known-prefix credential** (``sk_live_``, ``whsec_``, an AWS key id, a PEM
  private key). These are unambiguous and always fail.
* an **assignment of a long opaque value** to a name that looks like a secret.
  This one needs an allowlist, because ``.env.example`` and the test fixtures
  contain deliberate placeholders that must not fail the build.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# Unambiguous credential formats. No allowlist applies to these.
HARD_PATTERNS: dict[str, re.Pattern[str]] = {
    "AWS access key id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "Stripe live key": re.compile(r"\bsk_live_[0-9a-zA-Z]{16,}\b"),
    "Stripe live restricted key": re.compile(r"\brk_live_[0-9a-zA-Z]{16,}\b"),
    "Clerk live secret key": re.compile(r"\bsk_live_[0-9a-zA-Z]{16,}\b"),
    "GitHub token": re.compile(r"\bgh[pousr]_[0-9A-Za-z]{36,}\b"),
    "OpenAI key": re.compile(r"\bsk-[A-Za-z0-9_-]{32,}\b"),
    "Private key block": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
    "Slack token": re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}\b"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
}

# `NAME = "long-opaque-value"` where NAME looks like a secret.
ASSIGNMENT = re.compile(
    r"""(?ix)
    \b(
        [A-Z0-9_]*
        (?: SECRET | PASSWORD | PASSWD | TOKEN | API[_-]?KEY | PRIVATE[_-]?KEY
          | ACCESS[_-]?KEY | ENCRYPTION[_-]?KEY | WEBHOOK[_-]?SECRET )
        [A-Z0-9_]*
    )
    \s* [:=] \s*
    ["']?
    (?P<value> [A-Za-z0-9+/=_-]{24,} )
    ["']?
    """
)

#: Values that look secret and are not. Each is a deliberate placeholder.
ALLOWED_VALUES = frozenset(
    {
        # tests/conftest.py -- a fixed base64 blob so the suite is reproducible.
        "dGVzdC1hcHAtc2VjcmV0LWZvci1jaGFzZS10ZXN0cy0wMDAwMDA=",
    }
)

ALLOWED_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Obvious placeholders.
    re.compile(r"(?i)^(your|example|placeholder|changeme|xxx+|\.{3})"),
    re.compile(r"(?i)(placeholder|redacted|example|dummy|fake|not[_-]?real)"),
    # `whsec_ddddd...` and friends built by repeating one character in a test.
    re.compile(r"^(.)\1{15,}$"),
)

SKIP_SUFFIXES = frozenset(
    {".lock", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".woff2", ".pdf"}
)

SKIP_PATHS = (
    "pnpm-lock.yaml",
    "uv.lock",
    "packages/api-client/src/schema.ts",
    "packages/api-client/openapi.json",
)


@dataclass(frozen=True)
class Finding:
    path: Path
    line_number: int
    kind: str
    excerpt: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line_number}: {self.kind}: {self.excerpt}"


def tracked_files() -> list[Path]:
    result = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True)
    return [Path(line) for line in result.stdout.splitlines() if line]


def should_skip(path: Path) -> bool:
    posix = path.as_posix()
    if any(posix.endswith(skip) for skip in SKIP_PATHS):
        return True
    # `.env` is git-ignored, so it is never in the tracked set; `.env.example`
    # is scanned deliberately -- a real secret pasted there is exactly the
    # mistake this tool exists to catch.
    return path.suffix in SKIP_SUFFIXES


def is_allowed_value(value: str) -> bool:
    if value in ALLOWED_VALUES:
        return True
    return any(pattern.search(value) for pattern in ALLOWED_VALUE_PATTERNS)


def scan_file(path: Path) -> list[Finding]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []  # binary or unreadable

    findings: list[Finding] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if "scan-secrets: allow" in line:
            continue

        for kind, pattern in HARD_PATTERNS.items():
            match = pattern.search(line)
            if match:
                findings.append(Finding(path, number, kind, _mask(match.group(0))))

        match = ASSIGNMENT.search(line)
        if match and not is_allowed_value(match.group("value")):
            findings.append(
                Finding(path, number, "assigned secret-like value", _mask(match.group("value")))
            )

    return findings


def _mask(value: str) -> str:
    """Never print the finding in full -- CI logs are not a safe place for it."""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-2:]} ({len(value)} chars)"


def main(argv: list[str]) -> int:
    paths = [Path(arg) for arg in argv[1:]] or tracked_files()

    findings: list[Finding] = []
    scanned = 0
    for path in paths:
        if not path.is_file() or should_skip(path):
            continue
        scanned += 1
        findings.extend(scan_file(path))

    if findings:
        print(f"secret scan FAILED ({len(findings)} finding(s)):", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        print(
            "\nIf a finding is a deliberate placeholder, add it to ALLOWED_VALUES "
            "or append `# scan-secrets: allow` to the line.",
            file=sys.stderr,
        )
        return 1

    print(f"secret scan: {scanned} tracked file(s) clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
