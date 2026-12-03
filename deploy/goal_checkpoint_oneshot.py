"""Run the deterministic opt-in checkpoint pause/resume fixture."""
import subprocess
import sys


def main():
    done = subprocess.run([sys.executable, "-B", "-m", "unittest",
                           "tests.test_goal_checkpoint", "tests.test_project_control", "tests.test_project_requests", "tests.test_goal_deploy_shape", "-q"], check=False)
    if done.returncode:
        return done.returncode
    print("goal-checkpoint oneshot passed: exact immutable binding, delayed-job retarget refusal, token/expiry/malformed-input guards, "
          "waiting-to-pause, checkpointed resume, ordered duplicate/racing controls and commit/pause serialization, restart recovery, "
          "unknown-step refusal, split runtime/project roots, ordinary-order passthrough, CLI entry points, versioned isolated launcher deployment shape and read-only queue resume claim")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
