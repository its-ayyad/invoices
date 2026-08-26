"""Layer 2 of tenant isolation: fail CI on an unscoped org-owned query.

    usage: python tools/lint_org_scope.py apps/api/src/chase/repositories [...]

Layer 1 is the signature convention (``organization_id`` first, positional,
no default). Layer 3 is PostgreSQL row-level security. This is the layer in
between, and it exists because the other two have complementary blind spots:
a signature convention is only as good as the reviewer who notices it was
broken, and RLS silently returns an empty set rather than telling anyone a
``WHERE`` clause was forgotten. This tool turns that silence into a build
failure (DATA_MODEL 2, SECURITY 3).

What it checks, per function in the scanned files:

1. If the function builds a ``select(Model)`` over an org-owned model, the
   function must also compare ``Model.organization_id`` somewhere.
2. Such a function must accept ``organization_id`` as its first parameter
   after ``self``.

A function may opt out only with an explicit, reasoned marker on its ``def``
line or in its body::

    # lint-org-scope: unscoped -- acceptance precedes membership

The reason is mandatory. An opt-out nobody has to justify is not a control.

Org-owned models are discovered from ``models/`` rather than hardcoded, so a
table added in a later phase is covered the day it is written.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

MARKER = re.compile(r"#\s*lint-org-scope:\s*unscoped\s*--\s*(?P<reason>\S.*)")

# Models that carry an `organization_id` column but are NOT tenant-scoped data.
# Each entry needs a reason, and each reason has to survive review.
NOT_TENANT_SCOPED: dict[str, str] = {
    # Receipt-time organization is unresolvable for several providers, and the
    # endpoint is authenticated by signature rather than by session.
    "WebhookEvent": "webhook receipt precedes organization resolution",
}


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    function: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.function}(): {self.message}"


def discover_org_owned_models(models_dir: Path) -> set[str]:
    """Any model class with an ``organization_id`` column, minus the exemptions."""
    found: set[str] = set()
    for path in sorted(models_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            if _declares_org_column(node) or _inherits_org_mixin(node):
                found.add(node.name)
    return found - set(NOT_TENANT_SCOPED)


def _inherits_org_mixin(node: ast.ClassDef) -> bool:
    return any(
        isinstance(base, ast.Name) and base.id == "OrganizationScopedMixin" for base in node.bases
    )


def _declares_org_column(node: ast.ClassDef) -> bool:
    return any(
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.target.id == "organization_id"
        for stmt in node.body
    )


def _selected_models(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Model names this function queries.

    Covers both spellings that reach a table:

    * ``select(Membership)`` / ``select(Membership.id)``
    * ``select(func.count()).select_from(Membership)`` -- the aggregate form,
      where the model never appears inside ``select()`` at all. Missing this
      would exempt every ``COUNT``, and a cross-tenant count still leaks how
      many rows another organization has.
    """
    models: set[str] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Call) or not node.args:
            continue

        callee = node.func
        is_select = isinstance(callee, ast.Name) and callee.id == "select"
        is_select_from = isinstance(callee, ast.Attribute) and callee.attr == "select_from"
        if is_select or is_select_from:
            models |= _model_names_in(node.args[0])
    return models


def _model_names_in(expression: ast.expr) -> set[str]:
    if isinstance(expression, ast.Name):
        return {expression.id}
    if isinstance(expression, ast.Attribute) and isinstance(expression.value, ast.Name):
        # Membership.id -- still a query over Membership.
        return {expression.value.id}
    return set()


def _filters_on_organization(function: ast.FunctionDef | ast.AsyncFunctionDef, model: str) -> bool:
    """True if ``<model>.organization_id`` appears anywhere in the function."""
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "organization_id"
            and isinstance(node.value, ast.Name)
            and node.value.id == model
        ):
            return True
    return False


def _first_real_parameter(function: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    args = [arg.arg for arg in function.args.args if arg.arg not in ("self", "cls")]
    return args[0] if args else None


# How many lines above a `def` are searched for the opt-out marker. Comments are
# not in the AST at all, and a marker reads best directly above the signature it
# excuses, so the window has to start before `function.lineno`.
MARKER_LOOKBEHIND = 4


def _opt_out_reason(source_lines: list[str], function: ast.AST) -> str | None:
    """Find a marker just above the ``def``, on it, or inside the body."""
    def_line = getattr(function, "lineno", 1) - 1
    start = max(0, def_line - MARKER_LOOKBEHIND)
    end = getattr(function, "end_lineno", def_line + 1)
    for line in source_lines[start:end]:
        match = MARKER.search(line)
        if match:
            return match.group("reason").strip()
    return None


def check_file(path: Path, org_models: set[str]) -> list[Finding]:
    source = path.read_text(encoding="utf-8")
    source_lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    findings: list[Finding] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue

        selected = _selected_models(node) & org_models
        if not selected:
            continue

        if _opt_out_reason(source_lines, node) is not None:
            continue

        for model in sorted(selected):
            if not _filters_on_organization(node, model):
                findings.append(
                    Finding(
                        path,
                        node.lineno,
                        node.name,
                        f"queries org-owned model {model!r} without a "
                        f"{model}.organization_id filter",
                    )
                )

        first = _first_real_parameter(node)
        if first != "organization_id":
            findings.append(
                Finding(
                    path,
                    node.lineno,
                    node.name,
                    f"org-owned query: first parameter must be 'organization_id', got {first!r}",
                )
            )

    return findings


def iter_python_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    return sorted(p for p in target.rglob("*.py") if p.name != "__init__.py")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2

    args = argv[1:]
    explicit_models: Path | None = None
    if "--models" in args:
        index = args.index("--models")
        try:
            explicit_models = Path(args[index + 1])
        except IndexError:
            print("--models requires a path", file=sys.stderr)
            return 2
        del args[index : index + 2]

    if not args:
        print(__doc__, file=sys.stderr)
        return 2

    targets = [Path(arg) for arg in args]
    models_dir = explicit_models or _locate_models_dir(targets[0])
    if models_dir is None or not models_dir.is_dir():
        print(
            "could not locate chase/models; pass --models <path> when linting a "
            "file outside the source tree",
            file=sys.stderr,
        )
        return 2

    org_models = discover_org_owned_models(models_dir)
    if not org_models:
        print("no org-owned models discovered; refusing to pass vacuously", file=sys.stderr)
        return 2

    findings: list[Finding] = []
    checked = 0
    for target in targets:
        for path in iter_python_files(target):
            checked += 1
            findings.extend(check_file(path, org_models))

    if findings:
        print(f"org-scope lint failed ({len(findings)} finding(s)):", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        print(
            "\nEvery accessor for an org-owned entity takes organization_id as a "
            "mandatory first positional argument and filters on it (SECURITY 3).\n"
            "If a query genuinely cannot be scoped, mark it:\n"
            "    # lint-org-scope: unscoped -- <reason>",
            file=sys.stderr,
        )
        return 1

    print(
        f"org-scope lint: {checked} file(s) clean; models checked: {', '.join(sorted(org_models))}"
    )
    return 0


def _locate_models_dir(target: Path) -> Path | None:
    for parent in [target, *target.resolve().parents]:
        candidate = parent / "models"
        if candidate.is_dir() and (candidate / "enums.py").exists():
            return candidate
        candidate = parent / "src" / "chase" / "models"
        if candidate.is_dir():
            return candidate
    return None


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
