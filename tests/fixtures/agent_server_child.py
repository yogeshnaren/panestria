"""A server with one agent that is killed by its test. It says "runs" when the program has been started."""

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from test_agent_threads import ME

from agent_container_support import SMALL, stand_in
from panestria.execution.agent_launcher import ContainerLauncher
from panestria.execution.fleet import Fleet

dsn, root, project, project_id, thread_id = json.loads(sys.argv[1])
copies = SimpleNamespace(folder_of=lambda _run: Path(project), place=lambda _run: None, root=Path(project))
launcher = ContainerLauncher(Path(root), project_id, copies, agents={"codex": stand_in()}, limits=SMALL)
fleet = Fleet(dsn, ME, launcher)
fleet.start()
assert fleet._ready.wait(10)
fleet.run(thread_id)
print("runs", flush=True)
time.sleep(600)
