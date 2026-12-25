"""Delete a memory for good. Its text leaves every table; a tombstone without text stays.

Memory records are immutable, and they stay so. ``purge_memory`` is the only way to delete some: it works for one
memory of one owner and project, and each call does a part of the work, because a memory can be part of very many
answers. The first call writes the tombstone. From then on the memory is forgotten and cannot come back. The last call
deletes the texts, and only then ``purged_at`` tells that the memory is purged.

The triggers let a change through only for the purge that works in this transaction (``working_at``), only for a row of
its memory, and only if the new row is exactly what the purge has to leave.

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
_IMMUTABLE = (
    ("memory_source", "immutable_memory"),
    ("memory_classification", "immutable_classification"),
    ("memory_revision", "immutable_memory"),
    ("memory_use_event", "immutable_memory"),
    ("user_correction", "immutable_learning"),
    ("curated_example_review", "immutable_curated_example_review"),
    ("curated_example_withdrawal", "immutable_curated_example_withdrawal"),
    ("context_pack", "immutable_memory"),
    ("learning_record", "immutable_learning"),
    ("ask_profile_context", "immutable_profile_context"),
)
# ANALYZE copies samples of a column into pg_statistic, and leaves them there when the table becomes empty.
# No plan needs samples of these: they are texts, their digests, or found through a unique index.
_WITHOUT_SAMPLES = {
    "memory_source": ("source_uri text", "body text", "sha256 char(64)"),
    "memory_item": ("conflict_key text",),
    "memory_revision": ("body text", "sha256 char(64)", "search_document tsvector"),
    "memory_classification": ("source_sha256 char(64)", "review_effect_digest char(64)"),
    "memory_use_event": ("evidence_ref text",),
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
    "ask_request": ("request_sha256 char(64)", "response_sha256 char(64)"),
    "ask_profile_context": ("manifest_sha256 char(64)",),
    "learning_record": ("body jsonb", "sha256 char(64)"),
}
# Characters as PostgreSQL's regular expressions name them. The database has no classes for them: its own ones know
# only the letters of one language. ``test_words_of_all_scripts`` compares these with the tables of Unicode.
_INVISIBLE = (
    r"\u00AD\u034F\u061C\u180B-\u180F\u200C-\u200F\u202A-\u202E\u2060-\u206F\uFE00-\uFE0F\uFEFF\U000E0000-\U000E01FF"
)
_BETWEEN_WORDS = (
    r"\u0001-/:-@\[-`{-\u00A9\u00AB\u00AC\u00AE-\u00B4\u00B6-\u00B9\u00BB-\u00BF\u00D7\u00F7\u02C2-\u02C5\u02D2-\u02DF"
    r"\u0375\u037E\u0387\u03F6\u055A-\u055F\u0589-\u058F\u05BE\u05C0\u05C3\u05C6\u05F3-\u060F\u061B-\u061F\u066A-\u066D"
    r"\u06D4\u06DD\u06DE\u06E9\u0700-\u070F\u07F6-\u07F9\u0964\u0965\u0970\u09F2\u09F3\u09FA\u09FB\u0A76\u0AF0\u0AF1"
    r"\u0BF3-\u0BFA\u0DF4\u0E3F\u0E4F\u0E5A\u0E5B\u0F01-\u0F17\u0F3A-\u0F3D\u0F85\u104A-\u104F\u10FB\u1360-\u1368\u1400"
    r"\u166D\u166E\u1680\u17D4-\u17D6\u17D8-\u17DB\u1800-\u180A\u2000-\u200B\u2010-\u2029\u202F-\u205F\u20A0-\u20CF"
    r"\u2E00-\u2E2E\u2E30-\u2E7F\u3000-\u3003\u3008-\u3011\u3014-\u301F\u3030\u303D\u30A0\u30FB"
)
# Thai, Lao, Tibetan, Burmese, Khmer, Chinese and Japanese have no spaces between words, so each of their letters
# counts as a word, with the marks that belong to it. So does each symbol and emoji.
_WITHOUT_SPACES = (
    r"\u0E01-\u0EFF\u0F00-\u109F\u1780-\u17FF\u1950-\u19FF\u1A20-\u1AAF\u2100-\u214D\u214F-\u2183\u2185-\u2BFF\u2E80-\u31FF\u3400-\u4DBF\u4E00-\u9FFF"
    r"\uA9E0-\uA9FF\uAA60-\uAA7F\uF900-\uFAFF\U00016FE0-\U0001B2FF\U0001F000-\U0001FAFF\U00020000-\U0003FFFF"
)
_THEIR_MARKS = (
    r"\u0E31\u0E34-\u0E3A\u0E47-\u0E4E\u0EB1\u0EB4-\u0EBC\u0EC8-\u0ECE\u0F18\u0F19\u0F35\u0F37\u0F39\u0F3E\u0F3F\u0F71-\u0F84"
    r"\u0F86\u0F87\u0F8D-\u0FBC\u0FC6\u102B-\u103E\u1056-\u1059\u105E-\u1060\u1062-\u1064\u1067-\u106D\u1071-\u1074"
    r"\u1082-\u108D\u108F\u109A-\u109D\u17B4-\u17D3\u17DD\u1A55-\u1A7F\u3099\u309A\uA9E5\uAA7B-\uAA7D"
)


def _triggers(*, purge: bool) -> None:
    for table, trigger in _IMMUTABLE:
        function = "immutable_but_for_a_purge()" if purge else "immutable_memory_record()"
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
        texts integer NOT NULL CHECK(texts>0), answers integer NOT NULL DEFAULT 0 CHECK(answers>=0),
        corrections integer NOT NULL DEFAULT 0 CHECK(corrections>=0),
        examples integer NOT NULL DEFAULT 0 CHECK(examples>=0),
        build_note text CHECK(build_note ~ '^panestria:offline-build-recall:v1:[0-9a-f]{64}$'),
        purged_by uuid NOT NULL REFERENCES panestria.principal(id),
        working_at timestamptz NOT NULL DEFAULT now(), purged_at timestamptz,
        CHECK(purged_by=owner_id),
        FOREIGN KEY(project_id,owner_id) REFERENCES panestria.project(id,owner_id))""")
    op.execute(
        "CREATE INDEX ix_memory_tombstone_time ON panestria.memory_tombstone(owner_id,project_id,purged_at DESC)"
    )
    # A purge looks here for the answers that are left, and a deleted revision for its use events.
    op.execute("CREATE INDEX ix_memory_use_item ON panestria.memory_use_event(item_id,context_pack_id)")
    # Somebody may have asked a question that is exactly the text of a memory.
    op.execute(
        "CREATE INDEX ix_context_pack_question ON panestria.context_pack"
        "(owner_id,project_id,(metadata->>'question_sha256'))"
    )

    op.execute(f"""CREATE FUNCTION panestria.guard_memory_tombstone() RETURNS trigger LANGUAGE plpgsql {_FIXED} AS $fn$
        BEGIN
            IF TG_OP='INSERT' THEN
                -- What it says of its memory comes from the memory, not from whoever writes it.
                SELECT array_agg(r.source_id ORDER BY r.version),count(*),max(s.source_uri)
                        FILTER (WHERE s.source_uri ~ '^panestria:offline-build-recall:v1:[0-9a-f]{{64}}$')
                    INTO NEW.source_ids,NEW.texts,NEW.build_note
                    FROM panestria.memory_item i JOIN panestria.memory_revision r ON r.item_id=i.id
                    JOIN panestria.memory_source s ON s.id=r.source_id
                    WHERE i.id=NEW.item_id AND i.owner_id=NEW.owner_id AND i.project_id=NEW.project_id
                    AND i.status='SUPPRESSED';
                IF NEW.texts=0 THEN RAISE EXCEPTION 'a tombstone needs its forgotten memory'; END IF;
                NEW.answers:=0; NEW.corrections:=0; NEW.examples:=0; NEW.working_at:=now(); NEW.purged_at:=NULL;
                RETURN NEW;
            ELSIF TG_OP='UPDATE' AND OLD.purged_at IS NULL AND NEW.working_at=now()
                AND to_jsonb(NEW)-ARRAY['answers','corrections','examples','working_at','purged_at']
                    =to_jsonb(OLD)-ARRAY['answers','corrections','examples','working_at','purged_at']
                AND NEW.answers>=OLD.answers AND NEW.corrections>=OLD.corrections AND NEW.examples>=OLD.examples THEN
                IF NEW.purged_at IS NULL THEN RETURN NEW; END IF;
                IF EXISTS (SELECT 1 FROM panestria.memory_item i WHERE i.id=NEW.item_id)
                    OR EXISTS (SELECT 1 FROM panestria.memory_source s WHERE s.id=ANY(NEW.source_ids))
                    THEN RAISE EXCEPTION 'this memory is not purged yet'; END IF;
                NEW.purged_at:=now();
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'memory history is immutable';
        END; $fn$""")
    op.execute("""CREATE TRIGGER immutable_memory BEFORE INSERT OR UPDATE OR DELETE ON panestria.memory_tombstone
        FOR EACH ROW EXECUTE FUNCTION panestria.guard_memory_tombstone()""")
    op.execute(f"""CREATE FUNCTION panestria.refuse_purged_memory() RETURNS trigger LANGUAGE plpgsql {_FIXED} AS $fn$
        BEGIN
            IF EXISTS (SELECT 1 FROM panestria.memory_tombstone t WHERE t.item_id=NEW.id)
                THEN RAISE EXCEPTION 'a purged memory does not come back'; END IF;
            RETURN NEW;
        END; $fn$""")
    op.execute("""CREATE TRIGGER purged_memory BEFORE INSERT OR UPDATE ON panestria.memory_item
        FOR EACH ROW EXECUTE FUNCTION panestria.refuse_purged_memory()""")
    # now() is the start of this transaction.
    op.execute(f"""CREATE FUNCTION panestria.running_purge(p_owner uuid,p_project uuid)
        RETURNS SETOF panestria.memory_tombstone LANGUAGE sql STABLE {_FIXED} AS $fn$
        SELECT t.* FROM panestria.memory_tombstone t WHERE t.owner_id=p_owner AND t.project_id=p_project
            AND t.purged_at IS NULL AND t.working_at=now() $fn$""")

    # What a purge leaves of a receipt. The purge writes it, and the triggers compare with it.
    op.execute(f"""CREATE FUNCTION panestria.digests_of_memory(p_item uuid) RETURNS text[]
        LANGUAGE sql STABLE {_FIXED} AS $fn$
        SELECT array_agg(DISTINCT r.sha256::text) FROM panestria.memory_revision r WHERE r.item_id=p_item $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.context_has(p_metadata jsonb,p_item uuid) RETURNS boolean
        LANGUAGE sql IMMUTABLE {_FIXED} AS $fn$
        SELECT p_metadata->'sources' @> jsonb_build_array(
            jsonb_build_object('item_id',p_item,'included',true)) $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.context_asks(p_metadata jsonb,p_digests text[]) RETURNS boolean
        LANGUAGE sql IMMUTABLE {_FIXED} AS $fn$
        SELECT COALESCE(p_metadata->>'question_sha256'=ANY(p_digests),false) $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.purged_context(p_metadata jsonb,p_item uuid,p_digests text[])
        RETURNS jsonb LANGUAGE sql IMMUTABLE {_FIXED} AS $fn$
        SELECT p_metadata||jsonb_build_object('sources',(SELECT COALESCE(jsonb_agg(
                CASE WHEN x.source->>'item_id'=p_item::text
                    THEN x.source||'{{"sha256": null,"purged": true}}'::jsonb ELSE x.source END ORDER BY x.place),'[]')
                FROM jsonb_array_elements(p_metadata->'sources') WITH ORDINALITY x(source,place)))
            ||CASE WHEN panestria.context_asks(p_metadata,p_digests)
                THEN '{{"question_sha256": null}}'::jsonb ELSE '{{}}'::jsonb END $fn$""")
    # Of an exposure, the digest of the prompt goes if that had the text. Of an outcome, the digest of the answer.
    op.execute(f"""CREATE FUNCTION panestria.purged_record(p_body jsonb,p_had_text boolean,p_digests text[])
        RETURNS jsonb LANGUAGE sql IMMUTABLE {_FIXED} AS $fn$
        SELECT p_body||CASE
            WHEN p_body ? 'payload_manifest_sha256' AND p_had_text THEN jsonb_build_object(
                'payload_manifest_sha256',repeat('0',64),'evidence_ref',
                replace(p_body->>'evidence_ref',p_body->>'payload_manifest_sha256',repeat('0',64)))
            WHEN p_body ? 'output_sha256' AND (p_had_text OR p_body->>'output_sha256'=ANY(p_digests))
                THEN '{{"output_sha256": null}}'::jsonb
            ELSE '{{}}'::jsonb END $fn$""")

    # Copies often differ in case, line breaks, quotation marks or the way an accent is stored. So only the words
    # count, with one space between two of them. Whole words, or "tea" would be found in "steam".
    # A Greek word ends in ς, but in capital letters it has the same Σ everywhere, and lower() makes that σ.
    op.execute(rf"""CREATE FUNCTION panestria.plain_words(p_text text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT {_FIXED} AS $fn$
        SELECT btrim(regexp_replace(regexp_replace(
            translate(normalize(lower(normalize(regexp_replace(p_text,'[{_INVISIBLE}]+','','g'),NFKC)),NFKC),'ς','σ'),
            '((?![{_THEIR_MARKS}{_BETWEEN_WORDS}])[{_WITHOUT_SPACES}][{_THEIR_MARKS}]*)',' \1 ','g'),
            '[{_BETWEEN_WORDS}]+',' ','g')) $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.words_of_memory(p_item uuid) RETURNS text[]
        LANGUAGE sql STABLE {_FIXED} AS $fn$
        SELECT COALESCE(array_agg(DISTINCT w),'{{}}') FROM (SELECT panestria.plain_words(r.body) w
            FROM panestria.memory_revision r WHERE r.item_id=p_item) texts WHERE w<>'' $fn$""")
    # 2: one of these texts is in it. 1: only inside of longer words, so it may mean something else. 0: none is.
    op.execute(f"""CREATE FUNCTION panestria.words_in(p_text text,p_words text[]) RETURNS integer
        LANGUAGE sql IMMUTABLE {_FIXED} AS $fn$
        SELECT COALESCE(max(CASE WHEN strpos(' '||c.copy||' ',' '||w||' ')>0 THEN 2
            WHEN strpos(replace(c.copy,' ',''),replace(w,' ',''))>0 THEN 1 ELSE 0 END),0)
            FROM (SELECT panestria.plain_words(p_text) copy OFFSET 0) c,unnest(p_words) w $fn$""")
    op.execute(f"""CREATE FUNCTION panestria.words_in_example(p_preview jsonb,p_words text[]) RETURNS integer
        LANGUAGE sql IMMUTABLE {_FIXED} AS $fn$
        SELECT COALESCE(max(panestria.words_in(part #>> '{{}}',p_words)),0)
            FROM jsonb_path_query(p_preview,'strict $.**') part WHERE jsonb_typeof(part)='string' $fn$""")
    # Every review of the same example goes, or one that was withdrawn could come back through another review.
    op.execute(f"""CREATE FUNCTION panestria.example_goes(p_item uuid,p_owner uuid,p_project uuid,p_content text)
        RETURNS boolean LANGUAGE sql STABLE {_FIXED} AS $fn$
        SELECT EXISTS (SELECT 1 FROM panestria.curated_example_review e
            WHERE e.owner_id=p_owner AND e.project_id=p_project AND e.content_sha256=p_content
            AND panestria.words_in_example(e.preview,panestria.words_of_memory(p_item))=2) $fn$""")
    # What else holds a text of this memory. A purge deletes the corrections and examples. It leaves other memories
    # alone, because they have an id and a history of their own, and whatever has the text only inside of longer
    # words. The owner is told of them.
    op.execute(f"""CREATE FUNCTION panestria.copies_of_memory(p_item uuid)
        RETURNS TABLE(kind text,id text,sure boolean) LANGUAGE sql STABLE {_FIXED} AS $fn$
        WITH item AS MATERIALIZED (SELECT i.owner_id,i.project_id,panestria.words_of_memory(p_item) words
            FROM panestria.memory_item i WHERE i.id=p_item)
        SELECT found.* FROM (
            SELECT 'correction',c.id::text,CASE WHEN panestria.context_has(p.metadata,p_item) THEN 2
                ELSE panestria.words_in(c.body,item.words) END matched
                FROM panestria.user_correction c JOIN item USING(owner_id,project_id)
                JOIN panestria.ask_request a ON (a.id,a.owner_id,a.project_id)=(c.request_id,c.owner_id,c.project_id)
                JOIN panestria.context_pack p ON p.id=a.context_pack_id
            UNION ALL
            SELECT 'example',e.review_sha256::text,max(panestria.words_in_example(e.preview,item.words))
                    OVER (PARTITION BY e.content_sha256)
                FROM panestria.curated_example_review e JOIN item USING(owner_id,project_id)
            UNION ALL
            SELECT 'memory',r.item_id::text,max(panestria.words_in(r.body,item.words))
                FROM panestria.memory_revision r JOIN item USING(owner_id,project_id)
                WHERE r.item_id<>p_item GROUP BY r.item_id) copies(kind,id,matched),
            LATERAL (SELECT copies.kind,copies.id,copies.matched=2) found WHERE copies.matched>0 $fn$""")

    # STABLE, so that a statement that deletes several rows judges each by what was there before it.
    op.execute(f"""CREATE FUNCTION panestria.immutable_but_for_a_purge() RETURNS trigger
        LANGUAGE plpgsql STABLE {_FIXED} AS $fn$
        DECLARE
            lost panestria.memory_tombstone;
            digests text[];
            context jsonb;
            changed jsonb;
            no_digest constant text := repeat('0',64);
        BEGIN
            FOR lost IN SELECT * FROM panestria.running_purge(OLD.owner_id,OLD.project_id) LOOP
                IF TG_OP='DELETE' THEN
                    IF TG_TABLE_NAME='memory_source' THEN
                        IF OLD.id=ANY(lost.source_ids) THEN RETURN OLD; END IF;
                    ELSIF TG_TABLE_NAME='memory_classification' THEN
                        IF OLD.source_id=ANY(lost.source_ids) THEN RETURN OLD; END IF;
                    ELSIF TG_TABLE_NAME IN ('memory_revision','memory_use_event') THEN
                        IF OLD.item_id=lost.item_id THEN RETURN OLD; END IF;
                    ELSIF TG_TABLE_NAME='user_correction' THEN
                        IF panestria.words_in(OLD.body,panestria.words_of_memory(lost.item_id))=2 OR EXISTS (
                            SELECT 1 FROM panestria.ask_request a
                                JOIN panestria.context_pack c ON c.id=a.context_pack_id
                                WHERE (a.id,a.owner_id,a.project_id)=(OLD.request_id,OLD.owner_id,OLD.project_id)
                                AND panestria.context_has(c.metadata,lost.item_id)) THEN RETURN OLD; END IF;
                    ELSIF TG_TABLE_NAME IN ('curated_example_review','curated_example_withdrawal') THEN
                        IF panestria.example_goes(lost.item_id,OLD.owner_id,OLD.project_id,OLD.content_sha256)
                            THEN RETURN OLD; END IF;
                    END IF;
                    CONTINUE;
                END IF;
                digests:=panestria.digests_of_memory(lost.item_id);
                changed:=NULL;
                IF TG_TABLE_NAME='context_pack' THEN
                    changed:=jsonb_build_object('metadata',panestria.purged_context(OLD.metadata,lost.item_id,digests),
                        'sha256',CASE WHEN panestria.context_has(OLD.metadata,lost.item_id)
                            OR panestria.context_asks(OLD.metadata,digests) THEN no_digest ELSE OLD.sha256 END);
                ELSIF TG_TABLE_NAME IN ('learning_record','ask_profile_context') THEN
                    SELECT c.metadata INTO context FROM panestria.ask_request a
                        JOIN panestria.context_pack c ON c.id=a.context_pack_id
                        WHERE (a.id,a.owner_id,a.project_id)=(OLD.request_id,OLD.owner_id,OLD.project_id);
                    IF TG_TABLE_NAME='learning_record' THEN
                        changed:=jsonb_build_object('sha256',no_digest,'body',panestria.purged_record(OLD.body,
                            panestria.context_has(context,lost.item_id)
                            OR (OLD.kind='exposure' AND panestria.context_asks(context,digests)),digests));
                        IF changed->'body'=OLD.body THEN CONTINUE; END IF;
                    ELSIF panestria.context_has(context,lost.item_id) OR panestria.context_asks(context,digests) THEN
                        changed:=jsonb_build_object('manifest_sha256',no_digest);
                    END IF;
                ELSIF TG_TABLE_NAME='user_correction' THEN
                    IF OLD.output_sha256=ANY(digests) THEN
                        changed:=jsonb_build_object('output_sha256',no_digest); END IF;
                END IF;
                IF to_jsonb(NEW)=to_jsonb(OLD)||changed THEN RETURN NEW; END IF;
            END LOOP;
            RAISE EXCEPTION 'memory history is immutable';
        END; $fn$""")
    _triggers(purge=True)
    _review_guard("""
            IF TG_OP='DELETE' AND EXISTS (SELECT 1 FROM panestria.running_purge(OLD.owner_id,OLD.project_id) t
                WHERE t.item_id=OLD.item_id) THEN RETURN OLD; END IF;""")
    _ask_guard("""
            IF EXISTS (SELECT 1 FROM panestria.running_purge(OLD.owner_id,OLD.project_id) t
                JOIN panestria.context_pack c ON c.id=OLD.context_pack_id
                CROSS JOIN LATERAL (SELECT panestria.context_has(c.metadata,t.item_id) had,
                    panestria.digests_of_memory(t.item_id) digests) memory
                CROSS JOIN LATERAL (SELECT OLD.response_digest_mode='SHA256'
                    AND (had OR COALESCE(OLD.response_sha256=ANY(digests),false)) answer,
                    panestria.context_asks(c.metadata,digests) question) goes
                WHERE (answer OR question) AND to_jsonb(NEW)=to_jsonb(OLD)
                    ||CASE WHEN answer THEN '{"response_sha256": null,"response_digest_mode": "OMITTED_PURGED_MEMORY"}'
                        ELSE '{}' END::jsonb
                    ||CASE WHEN question THEN jsonb_build_object('request_sha256',repeat('0',64)) ELSE '{}' END)
                THEN RETURN NEW; END IF;""")
    _digest_modes(
        "'SHA256','OMITTED_RESTRICTED_PROFILE','OMITTED_PURGED_MEMORY'",
        "response_digest_mode IN ('OMITTED_RESTRICTED_PROFILE','OMITTED_PURGED_MEMORY')",
    )
    for table, columns in _WITHOUT_SAMPLES.items():
        # Setting the type that a column already has forgets the samples that exist. PostgreSQL does not write the
        # table anew for it, but an index on such a column.
        changes = [f"ALTER COLUMN {c.split()[0]} TYPE {c.split()[1]}" for c in columns]
        op.execute(f"ALTER TABLE panestria.{table} " + ",".join(changes))
        targets = [f"ALTER COLUMN {c.split()[0]} SET STATISTICS 0" for c in columns]
        op.execute(f"ALTER TABLE panestria.{table} " + ",".join(targets))
    # After the loop: an index that is built anew because of the type of its column loses this setting.
    op.execute("ALTER INDEX panestria.ix_context_pack_question ALTER COLUMN 3 SET STATISTICS 0")

    op.execute(f"""CREATE FUNCTION panestria.purge_memory(
            p_item uuid,p_owner uuid,p_project uuid,p_row_version bigint,p_answers integer)
        RETURNS panestria.memory_tombstone LANGUAGE plpgsql SECURITY DEFINER {_FIXED} AS $fn$
        -- The first call begins, whatever p_answers is; with 0 it does no more. Each further one works on up to
        -- p_answers answers. When none is left, the next call deletes the memory, and purged_at says so.
        -- Commit the first call on its own, before any other. Until it is saved, others still see an active memory,
        -- and each question with it waits for this transaction. With all of the work in one, questions would fail.
        DECLARE
            tombstone panestria.memory_tombstone;
            item panestria.memory_item;
            digests text[];
            packs uuid[];
            asks uuid[];
            used uuid[];
            corrections uuid[];
            reviews text[];
            last boolean;
            gone integer;
            no_digest constant text := repeat('0',64);
        BEGIN
            -- Waits for questions that are being prepared or sent with this memory, and for another purge of it.
            SELECT i.* INTO item FROM panestria.memory_item i
                WHERE i.id=p_item AND i.owner_id=p_owner AND i.project_id=p_project FOR UPDATE;
            SELECT t.* INTO tombstone FROM panestria.memory_tombstone t
                WHERE t.item_id=p_item AND t.owner_id=p_owner AND t.project_id=p_project;
            IF tombstone.purged_at IS NOT NULL THEN RETURN tombstone; END IF;
            IF item.id IS NULL THEN RAISE EXCEPTION 'not_found' USING ERRCODE='no_data_found'; END IF;
            IF tombstone.item_id IS NULL THEN
                IF item.row_version IS DISTINCT FROM p_row_version THEN
                    RAISE EXCEPTION 'version_conflict' USING ERRCODE='object_not_in_prerequisite_state'; END IF;
                -- When this is saved, no question uses the memory. So none waits for the rest of the work.
                UPDATE panestria.memory_item i SET status='SUPPRESSED',row_version=i.row_version+1
                    WHERE i.id=p_item AND i.status<>'SUPPRESSED';
                INSERT INTO panestria.memory_tombstone(item_id,owner_id,project_id,purged_by)
                    VALUES(p_item,p_owner,p_project,p_owner) RETURNING * INTO tombstone;
            ELSE
                UPDATE panestria.memory_tombstone t SET working_at=now() WHERE t.item_id=p_item;
            END IF;
            IF p_answers IS NULL OR p_answers<1 THEN RETURN tombstone; END IF;

            digests:=panestria.digests_of_memory(p_item);
            packs:=ARRAY(SELECT DISTINCT u.context_pack_id FROM panestria.memory_use_event u
                WHERE u.item_id=p_item AND u.context_pack_id IS NOT NULL ORDER BY 1 LIMIT p_answers);
            last:=cardinality(packs)=0;
            IF last THEN
                PERFORM pg_advisory_xact_lock(hashtextextended(
                    concat_ws(':','curation',p_owner,p_project,'registry'),0));
                SELECT array_agg(c.id::uuid) FILTER (WHERE c.kind='correction'),
                    array_agg(c.id) FILTER (WHERE c.kind='example')
                    INTO corrections,reviews FROM panestria.copies_of_memory(p_item) c WHERE c.sure;
                -- Questions and answers that never had this memory, but are word for word one of its texts.
                packs:=ARRAY(SELECT c.id FROM panestria.context_pack c WHERE c.owner_id=p_owner
                        AND c.project_id=p_project AND c.metadata->>'question_sha256'=ANY(digests)
                    UNION SELECT a.context_pack_id FROM panestria.ask_request a WHERE a.owner_id=p_owner
                        AND a.project_id=p_project AND a.response_sha256=ANY(digests));
            END IF;

            -- Receipts stay, without the digests that the text was part of. The context comes last, because the
            -- triggers read there what belongs to the memory.
            asks:=ARRAY(SELECT a.id FROM panestria.ask_request a JOIN panestria.context_pack c ON c.request_id=a.id
                AND c.id=a.context_pack_id WHERE c.id=ANY(packs) AND a.owner_id=p_owner AND a.project_id=p_project
                ORDER BY a.id FOR UPDATE OF a);
            used:=ARRAY(SELECT c.request_id FROM panestria.context_pack c
                WHERE c.id=ANY(packs) AND panestria.context_has(c.metadata,p_item));
            DELETE FROM panestria.user_correction c
                WHERE c.request_id=ANY(used) AND c.owner_id=p_owner AND c.project_id=p_project;
            GET DIAGNOSTICS gone=ROW_COUNT;
            UPDATE panestria.learning_record l SET sha256=no_digest,body=n.body
                FROM panestria.learning_record o JOIN panestria.ask_request a
                    ON (a.id,a.owner_id,a.project_id)=(o.request_id,o.owner_id,o.project_id)
                JOIN panestria.context_pack c ON c.id=a.context_pack_id
                CROSS JOIN LATERAL (SELECT panestria.purged_record(o.body,panestria.context_has(c.metadata,p_item)
                    OR (o.kind='exposure' AND panestria.context_asks(c.metadata,digests)),digests) body) n
                WHERE o.request_id=ANY(asks) AND o.owner_id=p_owner AND o.project_id=p_project
                AND l.id=o.id AND n.body<>o.body;
            UPDATE panestria.ask_profile_context p SET manifest_sha256=no_digest FROM panestria.context_pack c
                WHERE p.request_id=ANY(asks) AND p.owner_id=p_owner AND p.project_id=p_project
                AND c.id=ANY(packs) AND c.request_id=p.request_id
                AND (panestria.context_has(c.metadata,p_item) OR panestria.context_asks(c.metadata,digests));
            UPDATE panestria.ask_request a SET response_sha256=NULL,response_digest_mode='OMITTED_PURGED_MEMORY',
                request_sha256=CASE WHEN panestria.context_asks(c.metadata,digests)
                    THEN no_digest ELSE a.request_sha256 END
                FROM panestria.context_pack c WHERE a.id=ANY(asks) AND a.owner_id=p_owner AND a.project_id=p_project
                AND c.id=a.context_pack_id AND a.response_digest_mode='SHA256'
                AND (panestria.context_has(c.metadata,p_item) OR a.response_sha256=ANY(digests));
            UPDATE panestria.ask_request a SET request_sha256=no_digest
                FROM panestria.context_pack c WHERE a.id=ANY(asks) AND a.owner_id=p_owner AND a.project_id=p_project
                AND c.id=a.context_pack_id AND a.request_sha256<>no_digest
                AND panestria.context_asks(c.metadata,digests);
            UPDATE panestria.context_pack c SET metadata=panestria.purged_context(c.metadata,p_item,digests),
                sha256=CASE WHEN panestria.context_has(c.metadata,p_item) OR panestria.context_asks(c.metadata,digests)
                    THEN no_digest ELSE c.sha256 END
                WHERE c.id=ANY(packs);
            DELETE FROM panestria.memory_use_event u WHERE u.item_id=p_item AND u.context_pack_id=ANY(packs);
            UPDATE panestria.memory_tombstone t SET answers=t.answers+cardinality(used),corrections=t.corrections+gone
                WHERE t.item_id=p_item RETURNING * INTO tombstone;
            IF NOT last THEN RETURN tombstone; END IF;

            DELETE FROM panestria.user_correction c WHERE c.id=ANY(corrections);
            GET DIAGNOSTICS gone=ROW_COUNT;
            UPDATE panestria.user_correction c SET output_sha256=no_digest
                WHERE c.owner_id=p_owner AND c.project_id=p_project AND c.output_sha256=ANY(digests);
            DELETE FROM panestria.curated_example_withdrawal w WHERE w.review_sha256=ANY(reviews);
            DELETE FROM panestria.curated_example_review e WHERE e.review_sha256=ANY(reviews);
            DELETE FROM panestria.memory_use_event u WHERE u.item_id=p_item;
            DELETE FROM panestria.memory_revision r WHERE r.item_id=p_item;
            DELETE FROM panestria.memory_classification c WHERE c.source_id=ANY(tombstone.source_ids);
            DELETE FROM panestria.memory_source s WHERE s.id=ANY(tombstone.source_ids);
            DELETE FROM panestria.memory_review v WHERE v.item_id=p_item;
            DELETE FROM panestria.memory_item i WHERE i.id=p_item;
            UPDATE panestria.memory_tombstone t SET corrections=t.corrections+gone,
                examples=COALESCE(cardinality(reviews),0),purged_at=now()
                WHERE t.item_id=p_item RETURNING * INTO tombstone;
            RETURN tombstone;
        END; $fn$""")
    # Only the role that owns the tables. One that may not delete anything itself can be given just this function.
    op.execute("REVOKE ALL ON FUNCTION panestria.purge_memory(uuid,uuid,uuid,bigint,integer) FROM PUBLIC")


def downgrade() -> None:
    # Without a tombstone no digest was removed either.
    refuse_populated_drop(revision, tables=("memory_tombstone",))
    op.execute("DROP TRIGGER purged_memory ON panestria.memory_item")
    op.execute("DROP FUNCTION panestria.refuse_purged_memory()")
    op.execute("DROP FUNCTION panestria.purge_memory(uuid,uuid,uuid,bigint,integer)")
    for table, columns in _WITHOUT_SAMPLES.items():
        targets = [f"ALTER COLUMN {c.split()[0]} SET STATISTICS -1" for c in columns]
        op.execute(f"ALTER TABLE panestria.{table} " + ",".join(targets))
    _digest_modes("'SHA256','OMITTED_RESTRICTED_PROFILE'", "response_digest_mode='OMITTED_RESTRICTED_PROFILE'")
    _ask_guard()
    _review_guard()
    _triggers(purge=False)
    op.execute("DROP FUNCTION panestria.immutable_but_for_a_purge()")
    for function in (
        "copies_of_memory(uuid)",
        "example_goes(uuid,uuid,uuid,text)",
        "words_in_example(jsonb,text[])",
        "words_in(text,text[])",
        "words_of_memory(uuid)",
        "plain_words(text)",
        "purged_record(jsonb,boolean,text[])",
        "purged_context(jsonb,uuid,text[])",
        "context_asks(jsonb,text[])",
        "context_has(jsonb,uuid)",
        "digests_of_memory(uuid)",
        "running_purge(uuid,uuid)",
    ):
        op.execute(f"DROP FUNCTION panestria.{function}")
    op.execute("DROP TABLE panestria.memory_tombstone")
    op.execute("DROP FUNCTION panestria.guard_memory_tombstone()")
    op.execute("DROP INDEX panestria.ix_context_pack_question")
    op.execute("DROP INDEX panestria.ix_memory_use_item")
