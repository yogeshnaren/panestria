"""A sign-in that is stopped by its test. It says "offered" when the page is shown."""

import json
import sys
from pathlib import Path

from agent_container_support import SMALL, stand_in
from panestria.brokers.harness.codex_sign_in import CodexSignIn
from panestria.execution.agent_sign_in import AgentSignIn

root, changed = json.loads(sys.argv[1])
pin = stand_in(sign_in="auth.json", signs_in=CodexSignIn, **changed)
AgentSignIn(Path(root), agents={"codex": pin}, limits=SMALL).sign_in(
    "codex", lambda _offer: print("offered", flush=True), seconds=600
)
