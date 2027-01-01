"""Work that the Claude desktop app hands over. It waits for the owner, and starts nothing.

Its text is there only as long as it waits. The thread that the owner starts has its own copy of what was really sent.
"""

from alembic import op
from downgrade_guard import refuse_populated_drop

revision = "0049_agent_handover"
down_revision = "0048_phone_reads_agents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE panestria.agent_handover (
        id uuid PRIMARY KEY, owner_id uuid NOT NULL, project_id uuid NOT NULL,
        title text NOT NULL CHECK(char_length(title) BETWEEN 1 AND 200),
        text text CHECK(char_length(text) BETWEEN 1 AND 32768),
        folder text CHECK(char_length(folder) BETWEEN 1 AND 4096),
        agent text CHECK(agent IN ('claude-code','codex','cursor','copilot')),
        state text NOT NULL DEFAULT 'WAITING' CHECK(state IN ('WAITING','TAKEN','REMOVED')),
        thread_id uuid, created_at timestamptz NOT NULL DEFAULT clock_timestamp(), decided_at timestamptz,
        CHECK((state='WAITING')=(text IS NOT NULL)), CHECK((state='WAITING')=(decided_at IS NULL)),
        CHECK(state='WAITING' OR folder IS NULL), CHECK((state='TAKEN')=(thread_id IS NOT NULL)),
        FOREIGN KEY(project_id,owner_id) REFERENCES panestria.project(id,owner_id),
        FOREIGN KEY(thread_id,owner_id,project_id) REFERENCES panestria.agent_thread(id,owner_id,project_id))""")
    op.execute("CREATE INDEX ix_agent_handover_newest ON panestria.agent_handover(owner_id,project_id,created_at,id)")
    # ANALYZE copies samples of a column into pg_statistic. These texts stay in their own table.
    for column in ("title", "text", "folder"):
        op.execute(f"ALTER TABLE panestria.agent_handover ALTER COLUMN {column} SET STATISTICS 0")
    op.execute("""CREATE FUNCTION panestria.guard_agent_handover() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, pg_temp AS $fn$
        BEGIN
            IF TG_OP='DELETE' THEN RAISE EXCEPTION 'agent_handover is not deleted'; END IF;
            IF OLD.state<>'WAITING' OR NEW.state='WAITING' OR (NEW.id,NEW.owner_id,NEW.project_id,NEW.title,NEW.agent,
                NEW.created_at) IS DISTINCT FROM (OLD.id,OLD.owner_id,OLD.project_id,OLD.title,OLD.agent,OLD.created_at)
                THEN RAISE EXCEPTION 'agent handover is decided once'; END IF;
            RETURN NEW;
        END; $fn$""")
    op.execute(
        "CREATE TRIGGER guard_agent_handover BEFORE UPDATE OR DELETE ON panestria.agent_handover"
        " FOR EACH ROW EXECUTE FUNCTION panestria.guard_agent_handover()"
    )


def downgrade() -> None:
    refuse_populated_drop(revision, tables=("agent_handover",))
    op.execute("DROP TABLE panestria.agent_handover")
    op.execute("DROP FUNCTION panestria.guard_agent_handover()")
