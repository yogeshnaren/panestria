"""Signs the owner in to an agent of another vendor, in a container like the one of a thread.

The vendor's program does it, with a page of its vendor and a code. The new sign-in is written beside the old one, and
takes its place only when it is complete and nothing of that container is left. The owner's own program of the vendor
is not used, and stays signed in as it is.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from panestria import failure_log
from panestria.brokers.harness.agent_thread import ThreadProtocolError
from panestria.contracts.threads import AgentKind, SignInPage
from panestria.execution.agent_launcher import SIGN_IN_FOLDER, AgentContainers, check_sign_in
from panestria.fsutil import LocalStateUnavailable, exclusive_lock, make_removable, private_dir, sync_folder
from panestria.kernel.errors import KernelDenied
from panestria.sandbox.agent_container import RunName

SECONDS = 16 * 60.0  # The vendor's code is of use for 15 minutes, says its program.


def run_name(folder: Path, root: Path) -> RunName:
    """For the folder with the sign-in, which is somewhere in `root`.

    Always the same, so that the next one finds what a killed one has left.
    """
    return RunName("sign-in", str(uuid5(NAMESPACE_URL, str(folder))), 1, root)


class AgentSignIn(AgentContainers):
    def sign_in(self, agent: AgentKind, show: Callable[[SignInPage], None], *, seconds: float = SECONDS) -> None:
        """Returns when the owner is signed in. Until then nothing has changed, however it ends."""
        version = self.version(agent)
        pin = self._pin(agent)
        if not pin.sign_in or pin.signs_in is None:
            raise KernelDenied("agent_not_supported")
        try:
            folder = private_dir(self._root / SIGN_IN_FOLDER / agent)
            if (folder / pin.sign_in).is_dir():  # Nothing could replace it, not even a sign-in that worked.
                failure_log.say("agent_sign_in_failed", agent=agent, cause="sign_in_place_is_a_folder")
                raise LocalStateUnavailable
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        name, new, empty = run_name(folder, self._root), folder / "new", folder / "new" / "empty"
        offered = False
        try:
            with exclusive_lock(folder / "lock"):
                if not self._end(name):
                    raise KernelDenied("agent_docker_unavailable")
                _remove(new)
                try:
                    empty.mkdir(mode=0o700, parents=True)  # It has to start in some folder.
                    os.close(os.open(new / pin.sign_in, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                    program = self._start(name, pin, version, {pin.sign_in: new / pin.sign_in}, empty, pin.signs_in)
                    try:
                        offer = program.begin()
                        offered = True
                        show(offer)
                        program.finish(seconds)
                    finally:
                        program.close()
                    if not self._end(name):  # It could still write.
                        raise KernelDenied("agent_docker_unavailable")
                    _check_new(new / pin.sign_in)
                    os.replace(new / pin.sign_in, folder / pin.sign_in)
                    sync_folder(folder)
                finally:
                    _remove(new)
        except LocalStateUnavailable:
            raise KernelDenied("agent_sign_in_under_way") from None
        except ThreadProtocolError as error:
            failure_log.report("agent_sign_in_failed", error, agent=agent, cause=str(error))
            if not offered:
                raise KernelDenied("agent_sign_in_not_offered") from None
            raise KernelDenied("agent_sign_in_failed") from None


def _check_new(path: Path) -> None:
    """After a power loss, the new name must not lead to an empty file."""
    try:
        check_sign_in(path)
    except KernelDenied:
        raise ThreadProtocolError("sign_in_not_written") from None
    with path.open("rb") as file:
        os.fsync(file.fileno())


def _remove(folder: Path) -> None:
    if folder.exists():
        with suppress(OSError):  # A program that could not be ended may still remove folders there.
            make_removable(folder)
        shutil.rmtree(folder, ignore_errors=True)
