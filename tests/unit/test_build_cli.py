"""What the Build and plan commands print beside their JSON result."""

from __future__ import annotations

import json

import pytest
import typer

from panestria.cli.build import _finish
from panestria.explanations import EXPLANATIONS
from panestria.kernel.errors import KernelDenied
from panestria.sandbox.profiles import DEFAULT_WORKSPACE_BYTES
from panestria.sandbox.runner import FREE_DISK_BYTES

DISK, FOLDER = "scoped_gateway_disk_space_low", "scoped_gateway_workspace_quota_exceeded"


@pytest.mark.parametrize(
    "result,said",
    [
        ({"status": "UNAVAILABLE", "reason": DISK}, ["disk is nearly full: less than 512 MiB were free"]),
        ({"status": "UNAVAILABLE", "reason": FOLDER}, ["working folder became too large", "1 GiB"]),
        # Each reason once, also if it stopped both workers of a plan.
        (
            {"status": "STOPPED", "reason": "other", "worker_observations": [{"reason": DISK}, {"reason": DISK}]},
            ["disk is nearly full"],
        ),
        ({"status": "STOPPED", "worker_observations": [{"reason": "independent_checks_passed"}]}, []),
        ({"status": "WAIT"}, []),
    ],
)
def test_a_stop_for_lack_of_space_is_explained_beside_the_result(capsys, result, said):
    try:
        _finish(lambda: result)
    except typer.Exit as ended:
        assert ended.exit_code == 1 and result["status"] == "UNAVAILABLE"
    printed = capsys.readouterr()
    assert json.loads(printed.out) == result
    assert len(printed.err.splitlines()) == bool(said) and all(words in printed.err for words in said)


def test_a_refusal_is_explained_too_and_the_sentences_have_the_real_limits(capsys):
    def refuse():
        raise KernelDenied("foreground_capacity_wait")

    with pytest.raises(typer.Exit):
        _finish(refuse)
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.count("\n") == 1  # An error is one line.
    assert json.loads(printed.err) == {
        "status": "UNAVAILABLE",
        "reason": "foreground_capacity_wait",
        "message": EXPLANATIONS["foreground_capacity_wait"],
    }
    assert (FREE_DISK_BYTES, DEFAULT_WORKSPACE_BYTES) == (512 * 1024**2, 1024**3)
