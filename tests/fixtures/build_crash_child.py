"""One process that runs a Build, to be killed by a test. The worker, its account and the capacity are synthetic."""

import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from panestria.api.activity_server import build_activity_app
from panestria.api.mission_web import mount_mission_control
from panestria.brokers.harness import claude_check
from panestria.brokers.harness.claude_build import PROFILE, ClaudeScopedBashAdapter
from panestria.brokers.harness.claude_check import CheckProfileObservation
from panestria.brokers.harness.claude_proposal import ClaudeProposalAdapter
from panestria.brokers.harness.process_runner import ProcessReceipt
from panestria.config import Settings
from panestria.config_activity import load_activity_settings
from panestria.config_build import load_build_settings
from panestria.contracts.hardware import HardwareManifest
from panestria.execution import interrupted_builds
from panestria.execution.native_plan import NativePlanRunner
from panestria.execution.owner_build import OwnerBuild
from panestria.execution.scoped_bash import ScopedBashController
from panestria.kernel.build import BuildEvidenceService
from panestria.kernel.leases import LeaseService
from panestria.kernel.scheduler import Scheduler
from panestria.resources.hardware import PROBE_SHA256, HardwareProbe
from panestria.sandbox.runner import DockerSandbox

JOB = json.loads(Path(sys.argv[1]).read_text())


def reached(phase):
    """Wait here to be killed, if this is where the test wants it."""
    if JOB["phase"] == phase:
        Path(JOB["ready"]).touch()
        while True:
            time.sleep(0.1)


def before(owner, name, phase):
    original = getattr(owner, name)

    def stop_first(*args, **kwargs):
        reached(phase)
        return original(*args, **kwargs)

    setattr(owner, name, stop_first)


def worker(self, session, *, public_context, cancel=None, startup_only=False, before_launch=None):
    before_launch()
    paths = json.loads(public_context).get("assignment", {}).get("paths", ["calculator.py", "notes/build.txt"])
    script = "true"
    if "calculator.py" in paths:
        script += "; printf 'value = 43\\n' > calculator.py"
    if "notes/build.txt" in paths:
        script += "; mkdir -p notes; printf 'bounded Bash build\\n' > notes/build.txt"
    calls = (
        {
            "id": "init",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "TEST_FIXTURE_NOT_LIVE", "version": "1"},
            },
        },
        {"method": "notifications/initialized", "params": {}},
        {
            "id": "edit",
            "method": "tools/call",
            "params": {
                "name": "run_scoped_bash",
                "arguments": {"job_ref": session.references[1], "script": script + JOB.get("then", "")},
            },
        },
    )
    for call in calls:
        response = session.handle(json.dumps({"jsonrpc": "2.0", **call}).encode())
    assert json.loads(response)["result"]["isError"] is False
    return CheckProfileObservation(
        ProcessReceipt("CANDIDATE", True, 0, "TEST_FIXTURE_NOT_LIVE", "ab" * 32, "cd" * 32, None),
        True,
        True,
        "ef" * 32,
        profile=PROFILE,
    )


def create_goes_on():
    """``docker create`` is slow, and is still at work when this process has been killed."""
    original = DockerSandbox._docker

    def docker(self, args, **options):
        if args[0] == "create":
            subprocess.Popen(["/bin/sh", "-c", 'sleep 3; exec docker "$@"', "sh", *args], start_new_session=True)
            reached("create under way")
        return original(self, args, **options)

    DockerSandbox._docker = docker


def real_transport(config):
    """Start a native process as for a real worker. The program is a script of the test."""
    program = config.native_binary
    program.write_text(
        f"#!/bin/sh\necho $$ > {JOB['ready']}.new; mv {JOB['ready']}.new {JOB['ready']}; exec sleep 60\n"
    )
    program.chmod(0o700)
    claude_check._unchanged = lambda *_: None  # It is not the pinned program.


def capacity(_self):
    return HardwareManifest(
        observed_at=datetime.now(UTC),
        simulated=False,
        os="Linux",
        arch="fixture",
        kernel="fixture",
        cpu="fixture",
        logical_cores=8,
        ram_available_gib=16.0,
        disk_free_gib=20.0,
        accelerators=(),
        on_ac_power=True,
        gpu_status="NOT_PROBED_CPU_ONLY",
        probe_sha256=PROBE_SHA256,
        catalog_version="TEST_FIXTURE_NOT_LIVE",
    )


def serve():
    import uvicorn

    config, token = load_activity_settings(Path(JOB["activity"]))
    app = build_activity_app(config, Settings(database_url=JOB["dsn"]).validate_profile(), token.get_secret_value())
    mount_mission_control(app, config, token.get_secret_value(), Path(JOB["assets"]), build_run=Path(JOB["config"]))
    uvicorn.run(app, host="127.0.0.1", port=config.bind_port, log_level="error")


def main():
    config = load_build_settings(Path(JOB["config"]))
    if JOB["phase"] == "native process":
        real_transport(config)
    else:
        ClaudeScopedBashAdapter.build_public = worker
    if JOB["phase"] == "create under way":
        create_goes_on()
    ClaudeProposalAdapter.inspect = lambda _self: None
    HardwareProbe.collect_cpu = capacity
    before(LeaseService, "acquire", "before the claim")
    before(DockerSandbox, "_launch", "launch recorded")
    before(ScopedBashController, "verify_for_review", "between two tools")
    before(BuildEvidenceService, "request_merge", "checks recorded")
    before(Scheduler, "complete_node", "before the handoff")
    before(interrupted_builds, "end_attempt", "cleaning up")
    if JOB["run"] == "server":
        return serve()
    owner = OwnerBuild(config, JOB["dsn"])
    if JOB["run"] == "plan":
        result = NativePlanRunner(owner).run(JOB["plan_id"], public_subscription_run=True)
    else:
        goal = JOB["document"]["goal_id"]
        result = owner.submit(JOB["document"], ("calculator.py",), JOB["base"], goal, public_subscription_run=True)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
