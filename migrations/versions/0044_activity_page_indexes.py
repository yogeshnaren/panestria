"""Index requests and goals in the order of the activity view, which shows the newest of a project first.

Without them, each view reads and sorts all requests and goals that the project ever had.

PostgreSQL reads an index in both directions. Ascending, it stays smaller, because new rows arrive at its end.
"""

from alembic import op

revision = "0044_activity_page_indexes"
down_revision = "0043_side_table_event_seq"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("ask_request", "goal"):
        op.execute(f"CREATE INDEX ix_{table}_project_newest ON panestria.{table}(owner_id,project_id,created_at,id)")


def downgrade() -> None:
    for table in ("goal", "ask_request"):
        op.execute(f"DROP INDEX panestria.ix_{table}_project_newest")
