"""Run the synthetic owner-controlled project pause/resume drill."""
import subprocess
import sys


def main():
    done = subprocess.run([sys.executable, "-B", "-m", "unittest", "tests.test_project_control", "-v"], check=False)
    if done.returncode:
        return done.returncode
    print("project-control oneshot passed: exact QQ pause request, tool status, stale-control rejection, "
          "permission refusal, paused-state resume decision and content-free progress report")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
