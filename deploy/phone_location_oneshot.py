"""Drive the Termux hook with a synthetic marker and a local stdin transport."""
import json
import os
from pathlib import Path
import pty
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        # Substitute only the SSH hop. Invoke the same receiver in a new process.
        ssh = root / "ssh"
        ssh.write_text("""#!/usr/bin/python3
import json, subprocess, sys
assert sys.argv[-1] == "pa-location" and all("http" not in arg for arg in sys.argv)
data = json.load(sys.stdin)
if "clear_through" not in data:
    assert set(data) == {"id", "latitude", "longitude", "observed"}
    assert (data["latitude"], data["longitude"]) == (0.12, -0.46)
subprocess.run([sys.executable, "-B", "-m", "assistant_cli.location_share", "receive"],
               input=json.dumps(data).encode(), check=True)
""")
        ssh.chmod(0o700)
        env = dict(os.environ, PATH=f"{root}:/usr/bin:/bin", XDG_STATE_HOME=directory)
        hook = root / "opener"
        hook.symlink_to(Path("deploy/termux-url-opener").resolve())
        url = "https://www.openstreetmap.org/?mlat=0.12345&mlon=-0.45678#map=16/1/2"
        marker = ["sh", str(hook), url]
        cli = [sys.executable, "-B", "-m", "assistant_cli.location_share"]

        def phone(command, decision):
            reader, terminal = pty.openpty()
            try:
                with subprocess.Popen(command, stdin=terminal, stdout=subprocess.PIPE, env=env) as proc:
                    os.write(reader, (decision + "\n").encode())
                    output = proc.communicate(timeout=8)[0].decode()
                    assert proc.returncode == 0
                    return output
            finally:
                os.close(reader)
                os.close(terminal)

        def current():
            return json.loads(subprocess.check_output([*cli, "show"], env=env))

        assert "已取消" in phone(marker, "")
        assert not (root / "personal-assistant" / "location.sqlite3").exists()
        assert "位置已分享" in phone(marker, "y")
        saved = current()
        assert (saved["latitude"], saved["longitude"]) == (0.12, -0.46)
        assert saved["expires"] - saved["observed"] == 600
        old_clear = json.dumps({"clear_through": saved["observed"] - 1}).encode()
        assert json.loads(subprocess.check_output([*cli, "receive"], input=old_clear, env=env))["status"] == "newer_share_kept"
        assert current() == saved
        assert "位置已撤销" in phone([sys.executable, "-B", "-m", "assistant_cli.phone_location", "clear"], "y")
        assert current() == {"status": "no_current_share"}
        print("Phone hook: cancel, rounded pin, 10-minute window, stale revocation and owner clear passed.")


if __name__ == "__main__":
    main()
