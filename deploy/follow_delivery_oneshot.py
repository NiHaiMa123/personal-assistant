"""Run the synthetic mediated follow-up notification drill."""
import subprocess
import sys


def main():
    done = subprocess.run([sys.executable, "-B", "-m", "unittest", "tests.test_follow_delivery", "-v"], check=False)
    if done.returncode:
        return done.returncode
    print("follow-delivery oneshot passed: mediated claim, one proactive send, no owner-seen marking, "
          "no retry after ambiguity, duplicate suppression and strict schema")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
