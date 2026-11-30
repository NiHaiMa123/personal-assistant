"""Run the QQ-controlled persistent Devin session drill with a fixture ACP agent."""
import subprocess
import sys


def main():
    done = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                           "-p", "test_dev_session.py", "-v"], check=False)
    if done.returncode:
        return done.returncode
    print("dev-session oneshot passed: owner entry, same saved session, follow-up, duplicate suppression, "
          "restart recovery, permission decision, pause/resume and exit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
