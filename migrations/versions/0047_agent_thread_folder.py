"""The project of an agent thread: the owner's folder that its copy is made from. It never changes.

A thread from before has none, and cannot start. No command could make such a thread.
"""

from alembic import op
from downgrade_guard import refuse_populated_drop

revision = "0047_agent_thread_folder"
down_revision = "0046_agent_threads"
branch_labels = None
depends_on = None


def _guard(new: str = "", old: str = "") -> None:
    op.execute(f"""CREATE OR REPLACE FUNCTION panestria.guard_agent_thread() RETURNS trigger LANGUAGE plpgsql
            SET search_path = pg_catalog, pg_temp AS $fn$
            BEGIN
                IF TG_OP='DELETE' THEN RAISE EXCEPTION 'agent_thread is not deleted'; END IF;
        IF (NEW.id,NEW.owner_id,NEW.project_id,NEW.agent,NEW.created_at{new})
            IS DISTINCT FROM (OLD.id,OLD.owner_id,OLD.project_id,OLD.agent,OLD.created_at{old})
            OR (OLD.vendor_thread_id IS NOT NULL AND NEW.vendor_thread_id IS DISTINCT FROM OLD.vendor_thread_id)
            OR NEW.runs NOT BETWEEN OLD.runs AND OLD.runs+1 OR NEW.events<OLD.events
            THEN RAISE EXCEPTION 'agent thread identity is immutable'; END IF;
                RETURN NEW;
            END; $fn$""")


def upgrade() -> None:
    op.execute("""ALTER TABLE panestria.agent_thread ADD COLUMN folder text
        CHECK(char_length(folder) BETWEEN 1 AND 4096 AND left(folder,1)='/')""")
    # ANALYZE copies samples of a column into pg_statistic. The names of the owner's folders stay in their own table.
    op.execute("ALTER TABLE panestria.agent_thread ALTER COLUMN folder SET STATISTICS 0")
    _guard(",NEW.folder", ",OLD.folder")


def downgrade() -> None:
    refuse_populated_drop(revision, columns={"agent_thread": ("folder",)})
    _guard()
    op.execute("ALTER TABLE panestria.agent_thread DROP COLUMN folder")
