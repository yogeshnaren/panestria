"""Agent threads: their runs, what happened, the owner's orders and the requests that wait for an answer.

A run is one program from its start to its end. At most one run of a thread is open, and a new one begins only when
every earlier program is confirmed as gone. All writes name their run, so a program that was given up cannot write.

The event of a request names the row that has it, with the owner's answer.

An event is `json` and not `jsonb`, because an agent's text can contain characters that `jsonb` refuses.
"""

from alembic import op
from downgrade_guard import refuse_populated_drop

revision = "0046_agent_threads"
down_revision = "0045_memory_purge"
branch_labels = None
depends_on = None

_TABLES = ("agent_thread_event", "agent_thread_request", "agent_thread_order", "agent_thread_run", "agent_thread")
_SCOPE = """owner_id uuid NOT NULL, project_id uuid NOT NULL"""
_OF_RUN = """FOREIGN KEY(thread_id,owner_id,project_id) REFERENCES panestria.agent_thread(id,owner_id,project_id),
        FOREIGN KEY(thread_id,run) REFERENCES panestria.agent_thread_run(thread_id,run)"""
# What may change in a row, and when. Everything else, and every DELETE, is refused.
_GUARDS = {
    "agent_thread": """
        IF (NEW.id,NEW.owner_id,NEW.project_id,NEW.agent,NEW.created_at)
            IS DISTINCT FROM (OLD.id,OLD.owner_id,OLD.project_id,OLD.agent,OLD.created_at)
            OR (OLD.vendor_thread_id IS NOT NULL AND NEW.vendor_thread_id IS DISTINCT FROM OLD.vendor_thread_id)
            OR NEW.runs NOT BETWEEN OLD.runs AND OLD.runs+1 OR NEW.events<OLD.events
            THEN RAISE EXCEPTION 'agent thread identity is immutable'; END IF;""",
    "agent_thread_run": """
        IF (NEW.thread_id,NEW.run,NEW.owner_id,NEW.project_id,NEW.agent_version,NEW.policy_ref,NEW.started_at)
            IS DISTINCT FROM (OLD.thread_id,OLD.run,OLD.owner_id,OLD.project_id,OLD.agent_version,OLD.policy_ref,
                OLD.started_at)
            OR (OLD.ended_at IS NOT NULL AND (NEW.ended_at,NEW.end_state,NEW.end_reason)
                IS DISTINCT FROM (OLD.ended_at,OLD.end_state,OLD.end_reason))
            OR (OLD.gone_at IS NOT NULL AND NEW.gone_at IS DISTINCT FROM OLD.gone_at)
            THEN RAISE EXCEPTION 'agent thread run is immutable'; END IF;""",
    "agent_thread_event": """
        RAISE EXCEPTION 'agent thread event is immutable';""",
    "agent_thread_order": """
        IF (NEW.id,NEW.place,NEW.thread_id,NEW.run,NEW.owner_id,NEW.project_id,NEW.kind,NEW.text,NEW.created_at)
            IS DISTINCT FROM (OLD.id,OLD.place,OLD.thread_id,OLD.run,OLD.owner_id,OLD.project_id,OLD.kind,OLD.text,
                OLD.created_at)
            OR NOT ((OLD.state='WAITING' AND NEW.state IN ('TAKEN','REFUSED'))
                OR (OLD.state='TAKEN' AND NEW.state IN ('DONE','REFUSED','UNKNOWN')))
            THEN RAISE EXCEPTION 'invalid agent thread order change'; END IF;""",
    "agent_thread_request": """
        IF (NEW.id,NEW.thread_id,NEW.run,NEW.owner_id,NEW.project_id,NEW.request_id,NEW.body::text,NEW.sha256,
                NEW.expires_at,NEW.created_at)
            IS DISTINCT FROM (OLD.id,OLD.thread_id,OLD.run,OLD.owner_id,OLD.project_id,OLD.request_id,
                OLD.body::text,OLD.sha256,OLD.expires_at,OLD.created_at)
            OR OLD.delivered_at IS NOT NULL
            OR NOT (NEW.state=OLD.state OR OLD.state='WAITING'
                OR (OLD.state IN ('ALLOWED','REFUSED') AND NEW.state='WITHDRAWN'))
            OR (OLD.decided_by IS NOT NULL AND (NEW.decided_by,NEW.decided_at)
                IS DISTINCT FROM (OLD.decided_by,OLD.decided_at))
            THEN RAISE EXCEPTION 'invalid agent thread request change'; END IF;""",
}


def upgrade() -> None:
    op.execute(f"""CREATE TABLE panestria.agent_thread (
        id uuid PRIMARY KEY, {_SCOPE},
        agent text NOT NULL CHECK(agent IN ('claude-code','codex','cursor','copilot')),
        title text NOT NULL CHECK(char_length(title) BETWEEN 1 AND 200),
        vendor_thread_id text CHECK(char_length(vendor_thread_id) BETWEEN 1 AND 128),
        state text NOT NULL DEFAULT 'CLOSED' CHECK(
            state IN ('IDLE','WORKING','NEEDS_YOU','STILL_RUNNING','FAILED','CLOSED','UNKNOWN')),
        runs integer NOT NULL DEFAULT 0 CHECK(runs>=0),
        events bigint NOT NULL DEFAULT 0 CHECK(events>=0),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE(id,owner_id,project_id), UNIQUE(agent,vendor_thread_id),
        FOREIGN KEY(project_id,owner_id) REFERENCES panestria.project(id,owner_id))""")
    op.execute(f"""CREATE TABLE panestria.agent_thread_run (
        thread_id uuid NOT NULL, run integer NOT NULL CHECK(run>=1), {_SCOPE},
        agent_version text NOT NULL CHECK(char_length(agent_version) BETWEEN 1 AND 64),
        policy_ref text NOT NULL,
        started_at timestamptz NOT NULL DEFAULT clock_timestamp(), ended_at timestamptz,
        end_state text CHECK(end_state IN ('FAILED','CLOSED','UNKNOWN')),
        end_reason text CHECK(char_length(end_reason) BETWEEN 1 AND 200),
        gone_at timestamptz,
        PRIMARY KEY(thread_id,run),
        CHECK((ended_at IS NULL)=(end_state IS NULL) AND (ended_at IS NULL)=(end_reason IS NULL)),
        CHECK(gone_at IS NULL OR ended_at IS NOT NULL),
        FOREIGN KEY(thread_id,owner_id,project_id) REFERENCES panestria.agent_thread(id,owner_id,project_id))""")
    op.execute(f"""CREATE TABLE panestria.agent_thread_order (
        id uuid PRIMARY KEY, place bigint NOT NULL GENERATED ALWAYS AS IDENTITY,
        thread_id uuid NOT NULL, run integer NOT NULL, {_SCOPE},
        kind text NOT NULL CHECK(kind IN ('MESSAGE','STEER','INTERRUPT','CLOSE')),
        text text NOT NULL CHECK(char_length(text)<=32768),
        state text NOT NULL DEFAULT 'WAITING' CHECK(state IN ('WAITING','TAKEN','DONE','REFUSED','UNKNOWN')),
        reason text CHECK(char_length(reason) BETWEEN 1 AND 200),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(), taken_at timestamptz, settled_at timestamptz,
        CHECK((kind IN ('MESSAGE','STEER'))=(text<>'')), UNIQUE(id,thread_id), {_OF_RUN})""")
    op.execute(f"""CREATE TABLE panestria.agent_thread_request (
        id uuid PRIMARY KEY, thread_id uuid NOT NULL, run integer NOT NULL, {_SCOPE},
        request_id text NOT NULL CHECK(char_length(request_id) BETWEEN 1 AND 128),
        body json NOT NULL, sha256 char(64) NOT NULL CHECK(sha256 ~ '^[0-9a-f]{{64}}$'),
        state text NOT NULL DEFAULT 'WAITING' CHECK(state IN ('WAITING','ALLOWED','REFUSED','WITHDRAWN')),
        expires_at timestamptz NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        decided_by uuid REFERENCES panestria.principal(id), decided_at timestamptz, delivered_at timestamptz,
        CHECK((decided_by IS NULL)=(decided_at IS NULL)),
        CHECK(decided_by IS NOT NULL OR state NOT IN ('ALLOWED','REFUSED')),
        CHECK(decided_by IS NULL OR decided_by=owner_id),
        UNIQUE(id,thread_id), UNIQUE(thread_id,run,request_id), {_OF_RUN})""")
    op.execute(f"""CREATE TABLE panestria.agent_thread_event (
        thread_id uuid NOT NULL, seq bigint NOT NULL CHECK(seq>=1), run integer NOT NULL, {_SCOPE},
        body json, order_id uuid, request_id uuid,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(thread_id,seq), CHECK((body IS NULL)<>(order_id IS NULL)),
        CHECK(request_id IS NULL OR body IS NOT NULL),
        FOREIGN KEY(order_id,thread_id) REFERENCES panestria.agent_thread_order(id,thread_id),
        FOREIGN KEY(request_id,thread_id) REFERENCES panestria.agent_thread_request(id,thread_id), {_OF_RUN})""")
    for statement in (
        "INDEX ix_agent_thread_newest ON panestria.agent_thread(owner_id,project_id,changed_at,id)",
        "UNIQUE INDEX uq_agent_thread_open_run ON panestria.agent_thread_run(thread_id) WHERE ended_at IS NULL",
        "INDEX ix_agent_thread_run_not_gone ON panestria.agent_thread_run(owner_id,project_id) WHERE gone_at IS NULL",
        "INDEX ix_agent_thread_order_open ON panestria.agent_thread_order(thread_id,run,place)"
        " WHERE state IN ('WAITING','TAKEN')",
        "INDEX ix_agent_thread_request_open ON panestria.agent_thread_request(thread_id,run) WHERE delivered_at IS NULL"
        " AND state<>'WITHDRAWN'",
    ):
        op.execute("CREATE " + statement)
    # ANALYZE copies samples of a column into pg_statistic. These texts stay in their own table.
    op.execute("ALTER TABLE panestria.agent_thread ALTER COLUMN title SET STATISTICS 0")
    op.execute("ALTER TABLE panestria.agent_thread_order ALTER COLUMN text SET STATISTICS 0")
    for table, rule in _GUARDS.items():
        op.execute(f"""CREATE FUNCTION panestria.guard_{table}() RETURNS trigger LANGUAGE plpgsql
            SET search_path = pg_catalog, pg_temp AS $fn$
            BEGIN
                IF TG_OP IN ('DELETE','TRUNCATE') THEN RAISE EXCEPTION '{table} is not deleted'; END IF;{rule}
                RETURN NEW;
            END; $fn$""")
        op.execute(
            f"CREATE TRIGGER guard_{table} BEFORE UPDATE OR DELETE ON panestria.{table}"
            f" FOR EACH ROW EXECUTE FUNCTION panestria.guard_{table}()"
        )
        op.execute(
            f"CREATE TRIGGER guard_{table}_truncate BEFORE TRUNCATE ON panestria.{table}"
            f" FOR EACH STATEMENT EXECUTE FUNCTION panestria.guard_{table}()"
        )


def downgrade() -> None:
    refuse_populated_drop(revision, tables=_TABLES)
    for table in _TABLES:
        op.execute(f"DROP TABLE panestria.{table}")
        op.execute(f"DROP FUNCTION panestria.guard_{table}()")
