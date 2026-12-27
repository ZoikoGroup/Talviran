"""scripts/check_migration_safety.py (V39): only upgrade() is read, and only
changes that would break the previous release's code on rollback count."""

from pathlib import Path

from scripts.check_migration_safety import check_source

_PATH = Path("0099_example.py")


def _whats(source: str) -> list[str]:
    return [finding.what for finding in check_source(source, _PATH)]


def test_an_additive_upgrade_passes_and_downgrade_drops_are_ignored() -> None:
    source = '''
def upgrade():
    op.add_column("t", sa.Column("c", sa.Integer()))
    op.create_table("u")
    op.drop_constraint("ck_old", "t")
    op.execute("CREATE INDEX ix ON t (c)")

def downgrade():
    op.drop_column("t", "c")
    op.drop_table("u")
'''
    assert _whats(source) == []


def test_drops_and_renames_in_upgrade_are_flagged_with_their_line() -> None:
    source = '''
def upgrade():
    op.drop_column("t", "old")
    with op.batch_alter_table("t") as batch_op:
        batch_op.drop_column("other")
    op.alter_column("t", "a", new_column_name="b")
    op.rename_table("t", "t2")
    op.drop_table("gone")
'''
    findings = check_source(source, _PATH)
    assert [f.what for f in findings] == [
        "op.drop_column",
        "op.drop_column",
        "op.alter_column(new_column_name=...)",
        "op.rename_table",
        "op.drop_table",
    ]
    assert findings[0].line == 3


def test_raw_sql_drops_renames_and_type_changes_are_flagged() -> None:
    source = '''
def upgrade():
    op.execute("ALTER TABLE s.t DROP COLUMN old")
    op.execute(sa.text("ALTER TABLE s.t RENAME COLUMN a TO b"))
    op.execute("ALTER TABLE s.t ALTER COLUMN n TYPE bigint")
    op.execute("ALTER TABLE s.t ALTER COLUMN n SET DEFAULT 0")
'''
    assert _whats(source) == [
        "SQL DROP COLUMN",
        "SQL RENAME",
        "SQL ALTER COLUMN n TYPE",
    ]


def test_every_shipped_migration_parses() -> None:
    versions = Path(__file__).resolve().parents[2] / "alembic" / "versions"
    for path in versions.glob("*.py"):
        check_source(path.read_text(encoding="utf-8"), path)
