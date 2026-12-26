"""A phone that may read the agents' work has a role of its own. It never changes, and a new one needs a new code."""

from alembic import op

revision = "0048_phone_reads_agents"
down_revision = "0047_agent_thread_folder"
branch_labels = None
depends_on = None


def _roles(condition: str) -> None:
    op.execute("ALTER TABLE panestria.phone_device DROP CONSTRAINT phone_device_role_check")
    op.execute(f"ALTER TABLE panestria.phone_device ADD CONSTRAINT phone_device_role_check CHECK({condition})")


def upgrade() -> None:
    _roles("role IN ('READ_ONLY_METADATA','READ_ONLY_AGENTS')")


def downgrade() -> None:
    # Lock before checking: no phone row can commit between the check and the change.
    op.execute("LOCK TABLE panestria.phone_device IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM panestria.phone_device WHERE role='READ_ONLY_AGENTS')
        THEN RAISE EXCEPTION 'phone audit prevents downgrade'; END IF; END $$""")
    _roles("role='READ_ONLY_METADATA'")
