"""Every command in docs/user/MEMORY.md works exactly as written and prints exactly what the guide shows."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from test_memory_cli import Installed, home, in_a_terminal, panestria  # noqa: F401  (fixtures)
from test_owner_serve import owner_setup  # noqa: F401  (a fixture)

from panestria.memory import service

GUIDE = Path(__file__).resolve().parents[2] / "docs/user/MEMORY.md"


def commands() -> Iterator[tuple[str, str]]:
    """Each command with the output below it. A command without output in the guide only has to succeed."""
    for block in re.findall(r"```console\n(.*?)```", GUIDE.read_text(), re.S):
        for part in re.split(r"^\$ ", block, flags=re.M)[1:]:
            command, _, output = part.partition("\n")
            yield command, output


def test_the_commands_of_the_guide_do_what_it_says(
    panestria: Installed,  # noqa: F811
    home: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = list(commands())
    # The ids that the guide shows, in the order in which it saves the memories.
    ids = iter(re.findall(r"^Saved as ([0-9a-f]{8})", "\n".join(output for _, output in steps), re.M))
    add = service.MemoryService.add

    def add_as_in_the_guide(self, uow, actor, document):  # type: ignore[no-untyped-def]
        given = [UUID(next(ids) + str(uuid4())[8:])]
        monkeypatch.setattr(service, "uuid4", lambda: given.pop() if given else uuid4())
        return add(self, uow, actor, document)

    monkeypatch.setattr(service.MemoryService, "add", add_as_in_the_guide)
    folder = tmp_path / "somewhere"
    folder.mkdir()
    environment = {
        "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
        "HOME": str(folder),
        "PANESTRIA_HOME": str(home),
    }
    assert len(steps) > 15
    for command, output in steps:
        shell = ["bash", "-c", command]
        question, answered, result = output.partition("[y/N]: y\n")
        if answered:  # Somebody sits at the terminal and types y.
            assert in_a_terminal("y\n", shell, cwd=folder, env=environment) == (0, question + answered, result)
            continue
        done = subprocess.run(shell, cwd=folder, env=environment, capture_output=True, text=True, timeout=60)
        assert (done.returncode, done.stderr) == (0, ""), command
        if output:
            assert done.stdout == output, command
    assert next(ids, None) is None
