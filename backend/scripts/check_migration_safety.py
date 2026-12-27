"""Warns when a migration's upgrade drops or renames something (V39).

A rollback redeploys older code against the newer schema: the deploy runs
`alembic upgrade head` before restarting, and nothing runs a downgrade.
Older code keeps working only if the newer schema still has everything it
used, so a release should only add; a drop or rename belongs in a later
release, after the code that used the old name is gone. Workers restart
after the API, so for a moment the two versions also share the schema.

This reads each migration's upgrade() (never downgrade(), which is meant to
drop) and flags:
- op.drop_table / op.drop_column / op.rename_table;
- op.alter_column(..., new_column_name=...);
- op.execute / sa.text SQL containing DROP TABLE, DROP COLUMN, RENAME,
  or ALTER COLUMN ... TYPE (an old reader may not understand a new type).

Dropping a constraint is not flagged: it only loosens the schema, and older
code never depends on a constraint being there.

    uv run python -m scripts.check_migration_safety                  # every migration
    uv run python -m scripts.check_migration_safety --base origin/main  # only new ones
    ... --strict   # exit 1 on a finding (advisory until the rule is approved)

In GitHub Actions each finding is printed as a ::warning annotation.
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_DROPPING_OPS = {"drop_table", "drop_column", "rename_table"}
_DROPPING_SQL = re.compile(
    r"\bDROP\s+(?:TABLE|COLUMN)\b|\bRENAME\b|\bALTER\s+COLUMN\s+\S+\s+(?:SET\s+DATA\s+)?TYPE\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    what: str


def _op_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in {"op", "batch_op"}:
            return func.attr
    return None


def _strings(node: ast.AST) -> Iterable[str]:
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield child.value


def check_source(source: str, path: Path) -> list[Finding]:
    tree = ast.parse(source, filename=str(path))
    upgrades = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "upgrade"
    ]
    findings: list[Finding] = []
    for upgrade in upgrades:
        for node in ast.walk(upgrade):
            if not isinstance(node, ast.Call):
                continue
            name = _op_name(node)
            if name in _DROPPING_OPS:
                findings.append(Finding(path, node.lineno, f"op.{name}"))
            elif name == "alter_column" and any(
                kw.arg == "new_column_name" for kw in node.keywords
            ):
                findings.append(Finding(path, node.lineno, "op.alter_column(new_column_name=...)"))
            elif name == "execute":
                for text in _strings(node):
                    match = _DROPPING_SQL.search(text)
                    if match:
                        findings.append(
                            Finding(path, node.lineno, f"SQL {' '.join(match.group(0).split())}")
                        )
                        break
    return sorted(findings, key=lambda finding: finding.line)


def _new_migrations(base: str) -> list[Path]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=A", f"{base}...HEAD", "--", str(_VERSIONS)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    return [root / line for line in out.splitlines() if line.endswith(".py")]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", help="git ref; check only migrations added since it")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    args = parser.parse_args()

    paths = _new_migrations(args.base) if args.base else sorted(_VERSIONS.glob("*.py"))
    findings = [
        finding
        for path in paths
        for finding in check_source(path.read_text(encoding="utf-8"), path)
    ]
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    for finding in findings:
        message = (
            f"{finding.what} in upgrade(): a rollback to the previous release would run its "
            "code against a schema missing what it used. Drop or rename in a later release."
        )
        if in_actions:
            print(f"::warning file={finding.path},line={finding.line}::{message}")
        else:
            print(f"{finding.path.name}:{finding.line}: {message}")
    print(f"Checked {len(paths)} migration(s); {len(findings)} finding(s).")
    if findings and args.strict:
        sys.exit(1)


if __name__ == "__main__":
    main()
