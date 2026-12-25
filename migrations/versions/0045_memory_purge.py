"""Delete a memory for good. Its text leaves every table; a tombstone without text stays.

Memory records are immutable, and they stay so. ``purge_memory`` is the only way to delete some: it works for one
memory of one owner and project. While it runs, a tombstone stands beside a memory that still exists, and the
triggers recognise this. The tombstone cannot be committed beside its memory, so this state never outlasts the
transaction, and no other transaction sees it.

A digest of a short text can be guessed. So the digests of the text, and of the prompts and answers that had it in
them, go with the text.
"""

from alembic import op
from downgrade_guard import refuse_populated_drop

revision = "0045_memory_purge"
down_revision = "0044_activity_page_indexes"
branch_labels = None
depends_on = None

_FIXED = "SET search_path = pg_catalog, pg_temp"
# What a purge may do to a row that is otherwise immutable: delete the ones of its memory (by item or by source),
# delete copies of its text, or change digests in these columns.
_IMMUTABLE = (
    ("memory_source", "immutable_memory", "'source','id'"),
    ("memory_classification", "immutable_classification", "'source','source_id'"),
    ("memory_revision", "immutable_memory", "'item'"),
    ("memory_use_event", "immutable_memory", "'item'"),
    ("user_correction", "immutable_learning", "'copy'"),
    ("curated_example_review", "immutable_curated_example_review", "'copy'"),
    ("curated_example_withdrawal", "immutable_curated_example_withdrawal", "'copy'"),
    ("context_pack", "immutable_memory", "'digests','sha256','metadata'"),
    ("learning_record", "immutable_learning", "'digests','sha256','body'"),
    ("ask_profile_context", "immutable_profile_context", "'digests','manifest_sha256'"),
)
# ANALYZE copies samples of a column into pg_statistic, and leaves them there when the table becomes empty.
# No plan needs samples of these: they are texts, their digests, or found through a unique index.
_WITHOUT_SAMPLES = {
    "memory_source": ("source_uri text", "body text", "sha256 char(64)"),
    "memory_item": ("conflict_key text",),
    "memory_revision": ("body text", "sha256 char(64)", "search_document tsvector"),
    "memory_classification": ("source_sha256 char(64)", "review_effect_digest char(64)"),
    "memory_review": ("old_sha256 char(64)", "proposed jsonb", "effect_digest char(64)"),
    "user_correction": ("output_sha256 char(64)", "body text", "body_sha256 char(64)"),
    "curated_example_review": (
        "review_sha256 char(64)",
        "example_sha256 char(64)",
        "content_sha256 char(64)",
        "preview jsonb",
    ),
    "curated_example_withdrawal": ("content_sha256 char(64)", "review_sha256 char(64)"),
    "context_pack": ("sha256 char(64)", "metadata jsonb"),
    "ask_request": ("response_sha256 char(64)",),
    "ask_profile_context": ("manifest_sha256 char(64)",),
    "learning_record": ("body jsonb", "sha256 char(64)"),
}


def _triggers(*, purge: bool) -> None:
    for table, trigger, arguments in _IMMUTABLE:
        function = f"immutable_but_for_a_purge({arguments})" if purge else "immutable_memory_record()"
        op.execute(f"DROP TRIGGER {trigger} ON panestria.{table}")
        op.execute(
            f"CREATE TRIGGER {trigger} BEFORE UPDATE OR DELETE ON panestria.{table}"
            f" FOR EACH ROW EXECUTE FUNCTION panestria.{function}"
        )


def _review_guard(exception: str = "") -> None:
    """The guard of 0014, with an exception before its rules."""
    op.execute(f"""CREATE OR REPLACE FUNCTION panestria.guard_memory_review() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN{exception}
            IF TG_OP='DELETE' THEN RAISE EXCEPTION 'memory review is immutable'; END IF;
            IF (NEW.id,NEW.owner_id,NEW.project_id,NEW.item_id,NEW.expected_version,NEW.old_sha256,
                NEW.old_label,NEW.policy_ref,NEW.proposed,NEW.effect_digest,NEW.expires_at,NEW.created_at)
                IS DISTINCT FROM (OLD.id,OLD.owner_id,OLD.project_id,OLD.item_id,OLD.expected_version,
                OLD.old_sha256,OLD.old_label,OLD.policy_ref,OLD.proposed,OLD.effect_digest,OLD.expires_at,OLD.created_at)
                THEN RAISE EXCEPTION 'memory review identity is immutable'; END IF;
            IF NOT (NEW.state=OLD.state OR (OLD.state='PENDING' AND NEW.state IN ('APPROVED','DENIED'))
                OR (OLD.state='APPROVED' AND NEW.state='CONSUMED'))
                THEN RAISE EXCEPTION 'invalid memory review transition'; END IF;
            IF OLD.decided_by IS NOT NULL AND (NEW.decided_by,NEW.decided_at)
                IS DISTINCT FROM (OLD.decided_by,OLD.decided_at)
                THEN RAISE EXCEPTION 'memory decision is immutable'; END IF;
            RETURN NEW;
        END; $fn$""")


def _ask_guard(exception: str = "") -> None:
    """The guard of 0021, with an exception before its rules."""
    op.execute(f"""CREATE OR REPLACE FUNCTION panestria.guard_ask_request() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN{exception}
            IF (NEW.id,NEW.owner_id,NEW.project_id,NEW.request_sha256,NEW.context_pack_id,NEW.model_ref,
                NEW.policy_ref,NEW.trace_id,NEW.deadline_at,NEW.created_at,NEW.response_digest_mode) IS DISTINCT FROM
                (OLD.id,OLD.owner_id,OLD.project_id,OLD.request_sha256,OLD.context_pack_id,OLD.model_ref,
                 OLD.policy_ref,OLD.trace_id,OLD.deadline_at,OLD.created_at,OLD.response_digest_mode) THEN
                RAISE EXCEPTION 'ask request identity is immutable'; END IF;
            IF OLD.state IN ('COMPLETED','UNAVAILABLE','CANCELLED') AND NEW IS DISTINCT FROM OLD THEN
                RAISE EXCEPTION 'terminal ask receipt is immutable'; END IF;
            RETURN NEW;
        END; $fn$""")


def _digest_modes(allowed: str, without_digest: str) -> None:
    op.execute(f"""ALTER TABLE panestria.ask_request
        DROP CONSTRAINT ask_request_response_digest_mode_check,
        DROP CONSTRAINT ask_receipt_digest_mode,
        ADD CONSTRAINT ask_request_response_digest_mode_check CHECK(response_digest_mode IN ({allowed})),
        ADD CONSTRAINT ask_receipt_digest_mode CHECK(
            (response_digest_mode='SHA256' AND (state='COMPLETED')=(response_sha256 IS NOT NULL))
            OR ({without_digest} AND response_sha256 IS NULL))""")


def upgrade() -> None:
    op.execute("""CREATE TABLE panestria.memory_tombstone (
        item_id uuid PRIMARY KEY, owner_id uuid NOT NULL, project_id uuid NOT NULL,
        source_ids uuid[] NOT NULL CHECK(cardinality(source_ids)>0),
        texts integer NOT NULL CHECK(texts>0), answers integer NOT NULL CHECK(answers>=0),
        corrections integer NOT NULL CHECK(corrections>=0), examples integer NOT NULL CHECK(examples>=0),
        build_note text CHECK(build_note ~ '^panestria:offline-build-recall:v1:[0-9a-f]{64}$'),
        purged_by uuid NOT NULL REFERENCES panestria.principal(id),
        purged_at timestamptz NOT NULL DEFAULT now(),
        CHECK(purged_by=owner_id),
        FOREIGN KEY(project_id,owner_id) REFERENCES panestria.project(id,owner_id))""")
    op.execute(
        "CREATE INDEX ix_memory_tombstone_time ON panestria.memory_tombstone(owner_id,project_id,purged_at DESC)"
    )
    # Deleting a revision looks for its use events; without this it reads all of them.
    op.execute("CREATE INDEX ix_memory_use_item ON panestria.memory_use_event(item_id,revision_id)")
    op.execute("""CREATE TRIGGER immutable_memory BEFORE UPDATE OR DELETE ON panestria.memory_tombstone
        FOR EACH ROW EXECUTE FUNCTION panestria.immutable_memory_record()""")
    op.execute(f"""CREATE FUNCTION panestria.require_purged_memory() RETURNS trigger LANGUAGE plpgsql {_FIXED} AS $fn$
        BEGIN
            IF EXISTS (SELECT 1 FROM panestria.memory_item i WHERE i.id=NEW.item_id)
                OR EXISTS (SELECT 1 FROM panestria.memory_source s WHERE s.id=ANY(NEW.source_ids))
                THEN RAISE EXCEPTION 'a tombstone cannot stand beside its memory'; END IF;
            RETURN NULL;
        END; $fn$""")
    op.execute("""CREATE CONSTRAINT TRIGGER purged_memory AFTER INSERT ON panestria.memory_tombstone
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION panestria.require_purged_memory()""")

    # now() is the start of this transaction, so the index leads straight to the tombstone that it wrote.
    op.execute(f"""CREATE FUNCTION panestria.memory_purge_running(p_owner uuid,p_project uuid) RETURNS boolean
        LANGUAGE sql STABLE {_FIXED} AS $fn$
        SELECT EXISTS (SELECT 1 FROM panestria.memory_tombstone t JOIN panestria.memory_item i ON i.id=t.item_id
            WHERE t.owner_id=p_owner AND t.project_id=p_project AND t.purged_at=now()) $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.immutable_but_for_a_purge() RETURNS trigger
        LANGUAGE plpgsql {_FIXED} AS $fn$
        BEGIN
            IF TG_OP='DELETE' THEN
                IF TG_ARGV[0]='item' THEN
                    IF EXISTS (SELECT 1 FROM panestria.memory_tombstone t WHERE t.item_id=OLD.item_id)
                        THEN RETURN OLD; END IF;
                ELSIF TG_ARGV[0]='source' THEN
                    IF EXISTS (SELECT 1 FROM panestria.memory_tombstone t
                        WHERE t.owner_id=OLD.owner_id AND t.project_id=OLD.project_id AND t.purged_at=now()
                        AND (to_jsonb(OLD)->>TG_ARGV[1])::uuid=ANY(t.source_ids)) THEN RETURN OLD; END IF;
                ELSIF TG_ARGV[0]='copy' THEN
                    IF panestria.memory_purge_running(OLD.owner_id,OLD.project_id) THEN RETURN OLD; END IF;
                END IF;
            ELSIF TG_ARGV[0]='digests' THEN
                IF to_jsonb(NEW)-TG_ARGV[1:]=to_jsonb(OLD)-TG_ARGV[1:]
                    AND panestria.memory_purge_running(OLD.owner_id,OLD.project_id) THEN RETURN NEW; END IF;
            END IF;
            RAISE EXCEPTION 'memory history is immutable';
        END; $fn$""")
    _triggers(purge=True)
    _review_guard("""
            IF TG_OP='DELETE' AND EXISTS (SELECT 1 FROM panestria.memory_tombstone t
                WHERE t.item_id=OLD.item_id) THEN RETURN OLD; END IF;""")
    _ask_guard("""
            IF NEW.response_digest_mode='OMITTED_PURGED_MEMORY' AND OLD.response_digest_mode='SHA256'
                AND to_jsonb(NEW)-ARRAY['response_sha256','response_digest_mode']
                    =to_jsonb(OLD)-ARRAY['response_sha256','response_digest_mode']
                AND panestria.memory_purge_running(OLD.owner_id,OLD.project_id) THEN RETURN NEW; END IF;""")
    _digest_modes(
        "'SHA256','OMITTED_RESTRICTED_PROFILE','OMITTED_PURGED_MEMORY'",
        "response_digest_mode IN ('OMITTED_RESTRICTED_PROFILE','OMITTED_PURGED_MEMORY')",
    )
    for table, columns in _WITHOUT_SAMPLES.items():
        # Setting the type a column already has rewrites nothing, but forgets the samples that exist.
        changes = [f"ALTER COLUMN {c.split()[0]} TYPE {c.split()[1]}" for c in columns]
        op.execute(f"ALTER TABLE panestria.{table} " + ",".join(changes))
        targets = [f"ALTER COLUMN {c.split()[0]} SET STATISTICS 0" for c in columns]
        op.execute(f"ALTER TABLE panestria.{table} " + ",".join(targets))

    # Copies often differ in case, line breaks or quotation marks, so only the words count.
    op.execute(rf"""CREATE FUNCTION panestria.plain_words(p_text text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT {_FIXED} AS $fn$
        SELECT btrim(regexp_replace(lower(p_text),
            '[\s!-/:-@\[-`{{-~\u0080-\u00BF\u0964\u0965\u2000-\u206F\u3000-\u303F\uFF00-\uFF0F]+',' ','g')) $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.asks_with_memory(p_item uuid)
        RETURNS TABLE(context_pack_id uuid,request_id uuid) LANGUAGE sql STABLE {_FIXED} AS $fn$
        SELECT DISTINCT c.id,c.request_id FROM panestria.memory_use_event u
            JOIN panestria.context_pack c ON c.id=u.context_pack_id
            WHERE u.item_id=p_item AND u.stage='included' $fn$""")
    # What else holds a text of this memory: corrections of answers that used it, and corrections, examples and other
    # memories with one of its texts in them. A purge deletes the corrections and examples. It leaves other memories
    # alone, because they have an id and a history of their own; the owner is told of them.
    op.execute(f"""CREATE FUNCTION panestria.copies_of_memory(p_item uuid)
        RETURNS TABLE(kind text,id text) LANGUAGE sql STABLE {_FIXED} AS $fn$
        WITH item AS (SELECT i.owner_id,i.project_id FROM panestria.memory_item i WHERE i.id=p_item),
        words AS MATERIALIZED (
            -- Whole words only, or "tea" would be found in "steam".
            SELECT CASE WHEN w ~ '^[a-z0-9]' THEN ' ' ELSE '' END||w||CASE WHEN w ~ '[a-z0-9]$' THEN ' ' ELSE '' END w
            FROM (SELECT DISTINCT panestria.plain_words(r.body) w FROM panestria.memory_revision r
                WHERE r.item_id=p_item) texts WHERE w<>''),
        examples AS MATERIALIZED (
            SELECT e.review_sha256,e.content_sha256,EXISTS (
                SELECT 1 FROM jsonb_path_query(e.preview,'strict $.**') part
                    CROSS JOIN LATERAL (SELECT ' '||panestria.plain_words(part #>> '{{}}')||' ' copy) c, words
                    WHERE jsonb_typeof(part)='string' AND strpos(c.copy,words.w)>0) found
            FROM panestria.curated_example_review e JOIN item USING(owner_id,project_id))
        SELECT 'correction',c.id::text FROM panestria.user_correction c JOIN item USING(owner_id,project_id)
            WHERE c.request_id IN (SELECT a.request_id FROM panestria.asks_with_memory(p_item) a)
            OR EXISTS (SELECT 1 FROM words WHERE strpos(' '||panestria.plain_words(c.body)||' ',words.w)>0)
        UNION ALL
        -- Every review of the same example, or one that was withdrawn could come back through another review.
        SELECT 'example',e.review_sha256::text FROM examples e
            WHERE e.content_sha256 IN (SELECT f.content_sha256 FROM examples f WHERE f.found)
        UNION ALL
        SELECT DISTINCT 'memory',r.item_id::text FROM panestria.memory_revision r JOIN item USING(owner_id,project_id)
            WHERE r.item_id<>p_item
            AND EXISTS (SELECT 1 FROM words WHERE strpos(' '||panestria.plain_words(r.body)||' ',words.w)>0)
        $fn$""")

    op.execute(f"""CREATE FUNCTION panestria.purge_memory(p_item uuid,p_owner uuid,p_project uuid,p_row_version bigint)
        RETURNS panestria.memory_tombstone LANGUAGE plpgsql SECURITY DEFINER {_FIXED} AS $fn$
        DECLARE
            tombstone panestria.memory_tombstone;
            item panestria.memory_item;
            asks uuid[];
            unfinished uuid[];
            part uuid[];
            corrections uuid[];
            examples text[];
            no_digest constant text := repeat('0',64);
        BEGIN
            -- Waits for questions that are being prepared or sent with this memory, and for another purge of it. It
            -- takes no lock that other questions need. A caller who suppresses the memory first, in a transaction
            -- of its own, makes nobody wait: no question reads it then.
            SELECT i.* INTO item FROM panestria.memory_item i
                WHERE i.id=p_item AND i.owner_id=p_owner AND i.project_id=p_project FOR UPDATE;
            IF NOT FOUND THEN
                SELECT t.* INTO tombstone FROM panestria.memory_tombstone t
                    WHERE t.item_id=p_item AND t.owner_id=p_owner AND t.project_id=p_project;
                IF FOUND THEN RETURN tombstone; END IF;
                RAISE EXCEPTION 'not_found' USING ERRCODE='no_data_found'; END IF;
            IF item.row_version<>p_row_version THEN
                RAISE EXCEPTION 'version_conflict' USING ERRCODE='object_not_in_prerequisite_state'; END IF;
            -- From here on nothing new can refer to these rows. Each statement below sees what was saved until then.
            PERFORM 1 FROM panestria.memory_revision r WHERE r.item_id=p_item FOR UPDATE;
            PERFORM pg_advisory_xact_lock(hashtextextended(
                concat_ws(':','curation',p_owner,p_project,'registry'),0));
            asks:=ARRAY(SELECT a.request_id FROM panestria.asks_with_memory(p_item) a);
            unfinished:=ARRAY(SELECT a.id FROM panestria.ask_request a WHERE a.id=ANY(asks) AND a.owner_id=p_owner
                AND a.project_id=p_project AND a.state NOT IN ('COMPLETED','UNAVAILABLE','CANCELLED'));
            part:=ARRAY(SELECT unnest(asks) EXCEPT SELECT unnest(unfinished));
            PERFORM 1 FROM panestria.ask_request a
                WHERE a.id=ANY(part) AND a.owner_id=p_owner AND a.project_id=p_project ORDER BY a.id FOR UPDATE;
            SELECT array_agg(c.id::uuid) FILTER (WHERE c.kind='correction'),
                array_agg(c.id) FILTER (WHERE c.kind='example')
                INTO corrections,examples FROM panestria.copies_of_memory(p_item) c;

            INSERT INTO panestria.memory_tombstone
                (item_id,owner_id,project_id,source_ids,texts,answers,corrections,examples,build_note,purged_by)
                SELECT p_item,p_owner,p_project,array_agg(s.id ORDER BY r.version),count(*),cardinality(asks),
                    COALESCE(cardinality(corrections),0),COALESCE(cardinality(examples),0),
                    max(s.source_uri)
                        FILTER (WHERE s.source_uri ~ '^panestria:offline-build-recall:v1:[0-9a-f]{{64}}$'),
                    p_owner
                FROM panestria.memory_revision r JOIN panestria.memory_source s ON s.id=r.source_id
                WHERE r.item_id=p_item RETURNING * INTO tombstone;

            -- Receipts stay, without the digests that the text was part of.
            UPDATE panestria.context_pack c SET
                sha256=CASE WHEN c.metadata->'sources' @> jsonb_build_array(
                    jsonb_build_object('item_id',p_item,'included',true)) THEN no_digest ELSE c.sha256 END,
                metadata=jsonb_set(c.metadata,'{{sources}}',(SELECT jsonb_agg(
                    CASE WHEN x.source->>'item_id'=p_item::text
                        THEN x.source||'{{"sha256": null,"purged": true}}'::jsonb ELSE x.source END ORDER BY x.place)
                    FROM jsonb_array_elements(c.metadata->'sources') WITH ORDINALITY x(source,place)))
                WHERE c.id IN (SELECT u.context_pack_id FROM panestria.memory_use_event u WHERE u.item_id=p_item);
            DELETE FROM panestria.user_correction c WHERE c.id=ANY(corrections);
            DELETE FROM panestria.curated_example_withdrawal w WHERE w.review_sha256=ANY(examples);
            DELETE FROM panestria.curated_example_review e WHERE e.review_sha256=ANY(examples);
            DELETE FROM panestria.memory_use_event u WHERE u.item_id=p_item;
            FOR step IN 1..2 LOOP
                IF step=2 THEN
                    -- An answer that is still being written needs its row. So it is locked only for the last moment.
                    part:=unfinished;
                    PERFORM 1 FROM panestria.ask_request a WHERE a.id=ANY(part) AND a.owner_id=p_owner
                        AND a.project_id=p_project ORDER BY a.id FOR UPDATE;
                    DELETE FROM panestria.user_correction c
                        WHERE c.request_id=ANY(part) AND c.owner_id=p_owner AND c.project_id=p_project;
                END IF;
                UPDATE panestria.ask_request a SET response_sha256=NULL,response_digest_mode='OMITTED_PURGED_MEMORY'
                    WHERE a.id=ANY(part) AND a.owner_id=p_owner AND a.project_id=p_project
                    AND a.response_digest_mode='SHA256';
                UPDATE panestria.ask_profile_context p SET manifest_sha256=no_digest
                    WHERE p.request_id=ANY(part) AND p.owner_id=p_owner AND p.project_id=p_project;
                UPDATE panestria.learning_record l SET sha256=no_digest,body=l.body||CASE l.kind
                    WHEN 'outcome' THEN '{{"output_sha256": null}}'::jsonb
                    ELSE jsonb_build_object('payload_manifest_sha256',no_digest,'evidence_ref',
                        replace(l.body->>'evidence_ref',l.body->>'payload_manifest_sha256',no_digest)) END
                    WHERE l.request_id=ANY(part) AND l.owner_id=p_owner AND l.project_id=p_project
                    AND (l.kind='exposure' OR (l.kind='outcome' AND l.body->>'output_sha256' IS NOT NULL));
            END LOOP;
            DELETE FROM panestria.memory_revision r WHERE r.item_id=p_item;
            DELETE FROM panestria.memory_classification c WHERE c.source_id=ANY(tombstone.source_ids);
            DELETE FROM panestria.memory_source s WHERE s.id=ANY(tombstone.source_ids);
            DELETE FROM panestria.memory_review v WHERE v.item_id=p_item;
            DELETE FROM panestria.memory_item i WHERE i.id=p_item;
            RETURN tombstone;
        END; $fn$""")
    # Only the role that owns the tables. One that may not delete anything itself can be given just this function.
    op.execute("REVOKE ALL ON FUNCTION panestria.purge_memory(uuid,uuid,uuid,bigint) FROM PUBLIC")


def downgrade() -> None:
    # Without a tombstone no digest was removed either.
    refuse_populated_drop(revision, tables=("memory_tombstone",))
    op.execute("DROP FUNCTION panestria.purge_memory(uuid,uuid,uuid,bigint)")
    op.execute("DROP FUNCTION panestria.copies_of_memory(uuid)")
    op.execute("DROP FUNCTION panestria.asks_with_memory(uuid)")
    op.execute("DROP FUNCTION panestria.plain_words(text)")
    for table, columns in _WITHOUT_SAMPLES.items():
        targets = [f"ALTER COLUMN {c.split()[0]} SET STATISTICS -1" for c in columns]
        op.execute(f"ALTER TABLE panestria.{table} " + ",".join(targets))
    _digest_modes("'SHA256','OMITTED_RESTRICTED_PROFILE'", "response_digest_mode='OMITTED_RESTRICTED_PROFILE'")
    _ask_guard()
    _review_guard()
    _triggers(purge=False)
    op.execute("DROP FUNCTION panestria.immutable_but_for_a_purge()")
    op.execute("DROP FUNCTION panestria.memory_purge_running(uuid,uuid)")
    op.execute("DROP TABLE panestria.memory_tombstone")
    op.execute("DROP FUNCTION panestria.require_purged_memory()")
    op.execute("DROP INDEX panestria.ix_memory_use_item")
