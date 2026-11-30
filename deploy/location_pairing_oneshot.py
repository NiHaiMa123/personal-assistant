"""Perform one phone pairing on an isolated loopback network with disposable keys."""
import json
import os
from pathlib import Path
import pty
import pwd
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def main():
    home = Path.home()
    assert os.getuid() != 0
    # Require the private home mount and loopback-only network created by the service.
    assert any(line.split()[4] == str(home) and " - tmpfs " in line
               for line in Path("/proc/self/mountinfo").read_text().splitlines())
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    with TemporaryDirectory(dir=home) as tmp:
        root = Path(tmp)
        user = pwd.getpwuid(os.getuid()).pw_name
        cli = [sys.executable, "-B", "-m"]
        for name in ("device", "host", "unpaired"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(root/name)], check=True)
        def fingerprint(name):
            return subprocess.check_output(["ssh-keygen", "-lf", str(root/(name+".pub"))]).decode().split()[1]
        receiver = root/"authorized_keys"
        receiver.write_bytes(subprocess.check_output([*cli, "assistant_cli.location_pairing", "receiver-key",
            "--device-key", str(root/"device.pub"), "--code-dir", str(Path.cwd()), "--state-dir", str(root/"state")]))
        receiver.chmod(0o600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = root/"sshd_config"
        config.write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey {root}/host
PidFile {root}/sshd.pid
AuthorizedKeysFile {receiver}
AllowUsers {user}
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
PermitUserRC no
StrictModes yes
LogLevel ERROR
""")
        pair = [*cli, "assistant_cli.location_pairing", "phone", "--host", "127.0.0.1", "--port", str(port),
                "--user", user, "--identity", str(root/"device"), "--host-key", str(root/"host.pub"), "--fingerprint"]
        assert subprocess.run([*pair, fingerprint("unpaired")], capture_output=True).returncode != 0
        assert not (home/".ssh/pa-location.d").exists()
        subprocess.run([*pair, fingerprint("host")], capture_output=True, check=True)
        daemon = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(config)])
        try:
            for _ in range(100):
                if (root/"sshd.pid").is_file():
                    break
                if daemon.poll() is not None:
                    raise RuntimeError("isolated SSH receiver failed to start")
                time.sleep(0.03)
            hook = ["sh", "deploy/termux-url-opener", "https://www.openstreetmap.org/?mlat=0.12345&mlon=-0.45678"]
            def phone(command):
                master, slave = pty.openpty()
                try:
                    with subprocess.Popen(command, stdin=slave, stdout=subprocess.PIPE) as child:
                        os.write(master, b"y\n")
                        output = child.communicate(timeout=12)[0].decode()
                        assert child.returncode == 0, "phone did not obtain a receipt"
                        return output
                finally:
                    os.close(master)
                    os.close(slave)
            assert "位置已分享" in phone(hook)
            show = [*cli, "assistant_cli.location_share", "show"]
            env = dict(os.environ, XDG_STATE_HOME=str(root/"state"))
            record = json.loads(subprocess.check_output(show, env=env))
            assert (record["latitude"], record["longitude"]) == (0.12, -0.46)
            config_file = str(home/".ssh/pa-location.d/config")
            # A requested read command still goes to the receive-only forced command.
            read = subprocess.run(["ssh", "-F", config_file, "-T", "-o", "BatchMode=yes", "pa-location",
                                   "python3 -m assistant_cli.location_share show"], input=b"{}", capture_output=True)
            assert read.returncode != 0 and not read.stdout
            assert "位置已撤销" in phone([*cli, "assistant_cli.phone_location", "clear"])
            assert json.loads(subprocess.check_output(show, env=env)) == {"status": "no_current_share"}
            receiver.write_bytes(b"")
            revoked = subprocess.run(["ssh", "-F", config_file, "-T", "-o", "BatchMode=yes", "pa-location"],
                                     input=b"{}", capture_output=True)
            assert revoked.returncode == 255 and b"Permission denied" in revoked.stderr
        finally:
            daemon.terminate()
            daemon.wait(timeout=5)
        print("Pinned OpenSSH pairing passed: mismatched pin rejected, share rounded, read command denied,"
              " clear confirmed and removed device key refused.")


if __name__ == "__main__":
    main()
