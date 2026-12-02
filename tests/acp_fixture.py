"""Shared fixture: run the runtime against the scriptable fake ACP binary."""
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

FAKE = str(Path(__file__).resolve().parent / "fake_acp.py")


def install(testcase, root):
    """Patch agent_runtime.config so sessions spawn tests/fake_acp.py.

    Returns the fake session-state directory (persists across restarts)."""
    fake_state = root / "fake-acp-state"
    fake_state.mkdir(exist_ok=True)
    binary = root / "fake-devin"
    binary.write_text("#!/bin/sh\nFAKE_ACP_STATE=%s exec python3 %s\n" % (fake_state, FAKE))
    binary.chmod(0o755)
    options = {"binary": str(binary), "model": "fake-model"}
    patcher = patch("assistant_cli.agent_runtime.config",
                    lambda workspace=None, selected=None: ("devin", options))
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return fake_state
