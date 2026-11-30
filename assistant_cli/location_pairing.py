"""Prepare the dedicated phone SSH profile or one restricted receiver key line."""
import argparse
import base64
import hashlib
import ipaddress
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory


def public_key(path):
    with path.open("rb") as stream:
        line = stream.readline(4097)
    fields = line.split(None, 2)
    if len(line) > 4096 or len(fields) < 2 or fields[0] != b"ssh-ed25519":
        raise ValueError("expected an OpenSSH Ed25519 public key")
    raw = base64.b64decode(fields[1], validate=True)
    if len(raw) != 51 or not raw.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
        raise ValueError("invalid Ed25519 public key")
    fingerprint = base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return "ssh-ed25519 " + base64.b64encode(raw).decode(), "SHA256:" + fingerprint


def profile_dir():
    return Path.home()/".ssh"/"pa-location.d"


def safe_path(path):
    path = str(path)
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", path):
        raise ValueError("expected an absolute POSIX path without spaces or substitutions")
    return path


def receiver_key(device_key, code_dir, state_dir):
    key, _ = public_key(device_key)
    command = (f"cd {safe_path(code_dir)} && exec /usr/bin/env XDG_STATE_HOME={safe_path(state_dir)} "
               "/usr/bin/python3 -B -m assistant_cli.location_share receive")
    return f'restrict,command="{command}" {key}'


def pair(host, port, user, identity, host_key, fingerprint):
    key, actual = public_key(host_key)
    if fingerprint != actual:
        raise ValueError("host key did not match the independently verified fingerprint")
    try:
        host = str(ipaddress.ip_address(host))
        if "%" in host:
            raise ValueError("interface-qualified address")
    except ValueError:
        if not (len(host) <= 253 and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                        for label in host.split("."))):
            raise ValueError("invalid SSH host") from None
    if not 1 <= port <= 65535 or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
        raise ValueError("invalid receiver account or port")
    if not identity.is_file():
        raise ValueError("device identity file missing")
    dest = profile_dir()
    hosts = safe_path(dest/"known_hosts")
    config = (f"Host pa-location\n  HostName {host}\n  Port {port}\n  User {user}\n"
              f"  IdentityFile {safe_path(identity)}\n  HostKeyAlias pa-location\n"
              f"  UserKnownHostsFile {hosts}\n  GlobalKnownHostsFile /dev/null\n"
              "  HostKeyAlgorithms ssh-ed25519\n  UpdateHostKeys no\n")
    dest.parent.mkdir(mode=0o700, exist_ok=True)
    if os.path.lexists(dest):
        raise ValueError("a device profile already exists")
    with TemporaryDirectory(dir=dest.parent) as tmp:
        folder = Path(tmp)/"profile"
        folder.mkdir(mode=0o700)
        for name, content in (("config", config), ("known_hosts", "pa-location " + key + "\n")):
            path = folder/name
            path.touch(mode=0o600)
            path.write_text(content, encoding="ascii")
        folder.rename(dest)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    device = commands.add_parser("phone")
    device.add_argument("--host", required=True)
    device.add_argument("--port", type=int, default=22)
    device.add_argument("--user", required=True)
    device.add_argument("--identity", type=Path, required=True)
    device.add_argument("--host-key", type=Path, required=True)
    device.add_argument("--fingerprint", required=True)
    server = commands.add_parser("receiver-key")
    server.add_argument("--device-key", type=Path, required=True)
    server.add_argument("--code-dir", type=Path, required=True)
    server.add_argument("--state-dir", type=Path, required=True)
    args = vars(parser.parse_args(argv))
    try:
        if args.pop("action") == "phone":
            pair(**args)
            print("手机位置接收端已配对。")
        else:
            print(receiver_key(**args))
    except (ValueError, OSError) as error:
        parser.exit(2, f"location pairing failed: {error}\n")


if __name__ == "__main__":
    main()
