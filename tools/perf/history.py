"""One year of synthetic history: Builds with their events, Asks, and memories."""

from __future__ import annotations

import psycopg

from panestria.kernel.goals import Actor

EVENTS_PER_TASK = 20
TASKS_PER_GOAL = 5
WORDS = ("build", "release", "review", "deploy", "storage", "policy", "sandbox")
TOOLS = ("postgres", "docker", "python", "rust", "react", "ollama")


def memories(count: int) -> list[str]:
    return [
        f"Decision {n}: the {WORDS[n % 7]} path uses {TOOLS[n % 6]} because we measured option {n % 97}"
        f" and wrote it down on day {n % 365}"
        for n in range(1, count + 1)
    ]


def add_history(url: str, actor: Actor, *, goals: int, asks: int) -> str:
    """Adds the history and returns the newest Build, which is still active."""
    owner, project = actor.owner_id, actor.project_id
    with psycopg.connect(url, autocommit=True) as c:
        # The rows are consistent by construction, so the check of every foreign key is left out while loading.
        c.execute("SET session_replication_role = replica")
        c.execute("SET statement_timeout = 0")
        c.execute(
            "CREATE TEMP TABLE g AS SELECT gen_random_uuid() id, gen_random_uuid() contract, n,"
            " now() - n * interval '8 hours' AS at FROM generate_series(1,%s) n",
            (goals,),
        )
        c.execute(
            "INSERT INTO panestria.goal(id,owner_id,project_id,intent,status,created_at)"
            " SELECT id,%s,%s,'synthetic build of a small change number '||n,"
            " CASE WHEN n<=3 THEN 'ACTIVE' WHEN n%%9=0 THEN 'FAILED' ELSE 'COMPLETED' END, at FROM g",
            (owner, project),
        )
        c.execute(
            "INSERT INTO panestria.goal_contract(id,goal_id,version,body,sha256) SELECT contract,id,1,"
            " jsonb_build_object('autonomy_profile_ref','test-policy-v1',"
            " 'budget',jsonb_build_object('max_attempts_per_task',3)), repeat('ab',32) FROM g"
        )
        c.execute(
            "CREATE TEMP TABLE t AS SELECT gen_random_uuid() id, gen_random_uuid() attempt, g.id goal, g.contract,"
            " k, g.n, g.at FROM g, generate_series(1,%s) k",
            (TASKS_PER_GOAL,),
        )
        c.execute(
            "INSERT INTO panestria.task(id,goal_id,contract_id,name,state,created_at,lease_epoch)"
            " SELECT id,goal,contract, CASE WHEN k=1 THEN 'Owner PUBLIC native Build' ELSE 'node '||k END,"
            " CASE WHEN n<=3 AND k=2 THEN 'RUNNING' WHEN n%9=0 AND k=5 THEN 'FAILED' ELSE 'COMPLETED' END, at, 1 FROM t"
        )
        c.execute(
            "INSERT INTO panestria.task_attempt(id,task_id,attempt_number,lease_epoch,status,adapter,started_at)"
            " SELECT attempt,id,1,1,'SUCCEEDED','native',at FROM t"
        )
        c.execute(
            "INSERT INTO panestria.task_event(id,goal_id,task_id,kind,actor,payload,occurred_at,trace_id)"
            " SELECT gen_random_uuid(),goal,id,(ARRAY['task.transition','build.scheduler.claimed','effect.prepared',"
            " 'approval.requested','build.scheduler.node_completed'])[1+e%%5],%s,"
            " jsonb_build_object('attempt_id',attempt,'epoch',1,'digest',md5(e::text||id::text)||md5(id::text),"
            " 'from','RUNNING','to','VERIFYING','step',e),at,md5(id::text)"
            " FROM t, generate_series(1,%s) e ORDER BY at",
            (owner, EVENTS_PER_TASK),
        )
        c.execute(
            "CREATE TEMP TABLE a AS SELECT gen_random_uuid() id, gen_random_uuid() pack,"
            " now() - n * interval '100 minutes' AS at, n FROM generate_series(1,%s) n",
            (asks,),
        )
        c.execute(
            "INSERT INTO panestria.context_pack"
            "(id,owner_id,project_id,request_id,sha256,privacy_label,metadata,created_at)"
            " SELECT pack,%s,%s,id,repeat('cd',32),'RESTRICTED','{\"items\":[],\"schema_version\":1}',at FROM a",
            (owner, project),
        )
        c.execute(
            "INSERT INTO panestria.ask_request(id,owner_id,project_id,request_sha256,context_pack_id,model_ref,"
            " policy_ref,trace_id,state,deadline_at,response_sha256,created_at,metadata)"
            " SELECT id,%s,%s,repeat('ef',32),pack,'qwen2.5:1.5b-instruct','project-policy:1:'||repeat('a',64),"
            " md5(id::text),'COMPLETED',at+interval '1 minute',repeat('12',32),at,"
            ' \'{"input_tokens":120,"output_tokens":80}\' FROM a',
            (owner, project),
        )
        c.execute("VACUUM ANALYZE")
        newest = c.execute("SELECT id::text FROM g WHERE n=1").fetchone()
        assert newest is not None
        return str(newest[0])
