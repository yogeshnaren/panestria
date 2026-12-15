"""Side rows store their event's seq: drop the event-sequence default on seven side tables.

RP 1.7 (ARCH-P2-5). These seq columns drew values from task_event's sequence through a
column default, outside the ADR 0002 event lock, so a row's seq was neither its event's seq
nor in commit order. Their services now append the event first and insert the row with that
event's seq, under the lock. Existing rows keep their values; NOT NULL and UNIQUE(seq) stay.

profile_event, local_project_setup, curated_example_review and curated_example_withdrawal
keep their defaults: no task_event accompanies those project-scoped rows.

The downgrade restores the defaults. It drops no table or column, so there is nothing for
refuse_populated_drop to guard, and it changes no row.
"""

from alembic import op

revision = "0043_side_table_event_seq"
down_revision = "0042_task_event_kind_indexes"
branch_labels = None
depends_on = None

TABLES = (
    "research_request",
    "research_source_snapshot",
    "research_source_capture",
    "research_claim",
    "connection_grant_review",
    "connection_grant_decision",
    "connection_grant_revision",
)
# The expression migrations 0023-0027 declared; restoring it verbatim matches a 0042 install.
EVENT_SEQUENCE_DEFAULT = "nextval(pg_get_serial_sequence('panestria.task_event','seq')::regclass)"


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE panestria.{table} ALTER COLUMN seq DROP DEFAULT")


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE panestria.{table} ALTER COLUMN seq SET DEFAULT {EVENT_SEQUENCE_DEFAULT}")
