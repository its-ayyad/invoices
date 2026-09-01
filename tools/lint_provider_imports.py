"""Keep provider-specific code out of the domain layer.

    usage: python tools/lint_provider_imports.py apps/api/src/chase

ARCHITECTURE §11 says QuickBooks-shaped data is normalized inside
``providers/accounting/quickbooks/mapper.py`` and never escapes it. That is the
entire test of whether the provider seam is real: a Xero adapter later implements
the same protocol with its own mapper, and nothing in ``services/`` changes.

A rule stated in prose decays. This is the enforceable version -- it fails CI if
anything under ``services/``, ``api/``, ``policy/``, ``repositories/``, or
``workers/`` imports
a concrete adapter package.

The registry is the one sanctioned exception: something has to know a concrete
adapter's name, and confining that to a single function keeps the coupling
countable.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

#: Import prefixes that must not appear in domain code. Adding a provider adds
#: one entry; the rule needs no other change.
FORBIDDEN_PREFIXES = (
    "chase.providers.accounting.quickbooks",
    "chase.providers.email.gmail",
    "chase.providers.billing.stripe",
    # Phase 4. Same rule, same reason: the production migration to OpenAI must
    # be a new branch in the AI registry and a changed setting, not a rewrite of
    # the policy engine, validator, guard, or recommendation service.
    "chase.providers.ai.gemini",
)

#: Packages that constitute "the domain layer" for this rule.
GUARDED_PACKAGES = ("services", "api", "policy", "repositories", "workers")

#: Files allowed to name a concrete adapter, each for a stated reason.
ALLOWED_PATHS = {
    # The registry's whole job is mapping an enum value to an implementation.
    "providers/accounting/registry.py": "the provider registry is the sanctioned seam",
}
# `providers/ai/registry.py` needs no entry: `providers/` is not a guarded
# package, so the AI registry is outside the rule's scope by construction rather
# than by exemption. An exemption is a hole; not needing one is better.

MARKER = re.compile(r"#\s*lint-provider-imports:\s*allow\s*--\s*(?P<reason>\S.*)")


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    imported: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: domain code imports provider package {self.imported!r}"


def is_guarded(path: Path) -> bool:
    """Is this file part of the domain layer?

    Anchored on the ``chase`` package when it is present, so that a directory
    called ``api`` somewhere unrelated in the tree is not swept in. When it is
    absent, any guarded package name in the path counts -- which is what lets
    the deliberately-violating fixture under ``tools/fixtures/services/`` be
    checked without living inside the application package.
    """
    parts = path.as_posix().split("/")
    if "chase" in parts:
        index = parts.index("chase")
        return any(package in parts[index:] for package in GUARDED_PACKAGES)
    return any(package in parts for package in GUARDED_PACKAGES)


def is_allowed(path: Path) -> bool:
    posix = path.as_posix()
    return any(posix.endswith(allowed) for allowed in ALLOWED_PATHS)


def forbidden_import(name: str) -> str | None:
    for prefix in FORBIDDEN_PREFIXES:
        if name == prefix or name.startswith(prefix + "."):
            return prefix
    return None


def check_file(path: Path) -> list[Finding]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    findings: list[Finding] = []

    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module]
        else:
            continue

        line_text = lines[node.lineno - 1] if node.lineno <= len(lines) else ""
        if MARKER.search(line_text):
            continue

        for name in names:
            prefix = forbidden_import(name)
            if prefix is not None:
                findings.append(Finding(path, node.lineno, name))

    return findings


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2

    findings: list[Finding] = []
    scanned = 0
    for arg in argv[1:]:
        target = Path(arg)
        paths = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in paths:
            if not is_guarded(path) or is_allowed(path):
                continue
            scanned += 1
            findings.extend(check_file(path))

    if findings:
        print(f"provider-import lint FAILED ({len(findings)} finding(s)):", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        print(
            "\nDomain code must depend on the provider PROTOCOL, never on a concrete\n"
            "adapter. Resolve one through the matching registry instead\n"
            "(providers.accounting.registry, providers.ai.registry) -- ARCHITECTURE 11.",
            file=sys.stderr,
        )
        return 1

    print(f"provider-import lint: {scanned} domain file(s) clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
