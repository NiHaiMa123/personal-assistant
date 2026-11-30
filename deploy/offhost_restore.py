"""Rehearse receiving five encrypted synthetic VPS snapshots on another machine."""

import argparse
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from assistant_cli.backup import MANIFEST, STORE_FILES


def unpack(archive, destination):
    files = {f"{store}/{name}" for store, filename in STORE_FILES.items() for name in (filename, MANIFEST)}
    with tarfile.open(archive, "r:") as tar:
        for member in tar:
            if member.isdir() and member.name in STORE_FILES:
                continue
            if not member.isfile() or member.name not in files or not 0 < member.size <= 4 * 1024 * 1024:
                raise ValueError("unexpected synthetic archive contents")
            files.remove(member.name)
            path = destination / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, path.open("xb") as out:
                shutil.copyfileobj(source, out)
    if files:
        raise ValueError("incomplete synthetic archive")


def run(target, identity, gpg):
    from deploy.recovery_fixture import verify
    root = Path(__file__).resolve().parents[1]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if not re.fullmatch("[a-f0-9]{40}", revision) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*", target):
        raise ValueError("expected a verified SSH target and a full Git revision")
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10"]
    if identity:
        ssh += ["-o", "IdentitiesOnly=yes", "-i", str(identity)]
    command = f'cd "$HOME/pa-staging/{revision}" && sh deploy/check-encrypted-restore.sh export-synthetic {revision}'
    conf = Path(gpg).with_name("gpgconf" + Path(gpg).suffix)
    with TemporaryDirectory(prefix="pa-offhost-") as work:
        folder = Path(work)
        ring = folder / "receiver"
        ring.mkdir(mode=0o700)
        gpg_home = str(ring)
        if Path(gpg).with_name("msys-2.0.dll").is_file():
            # Git for Windows packages the MSYS build, whose home path must be POSIX.
            cygpath = Path(gpg).with_name("cygpath.exe")
            gpg_home = subprocess.check_output([cygpath, "-au", gpg_home], text=True).strip()
        options = [gpg, "--no-options", "--homedir", gpg_home, "--batch"]
        try:
            subprocess.run([*options, "--pinentry-mode", "loopback", "--passphrase", "",
                            "--quick-generate-key", "Synthetic drill <drill@example.invalid>", "rsa2048", "encr", "1d"],
                           check=True, timeout=90)
            public_key = subprocess.check_output([*options, "--export"])
            if not public_key:
                raise ValueError("empty public key")
            encrypted = subprocess.check_output([*ssh, target, command], input=public_key, timeout=120)
            archive = folder / "restore.tar"
            subprocess.run([*options, "--max-output", str(16 * 1024 * 1024), "--output", archive.name, "--decrypt"],
                           input=encrypted, cwd=folder, check=True, timeout=60)
            unpack(archive, folder / "unpacked")
            verify(folder, revision)
        finally:
            subprocess.run([str(conf), "--homedir", gpg_home, "--kill", "gpg-agent"], check=True, timeout=15)
    print(f"Off-host synthetic recovery verified for {revision}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target")
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--gpg", default="gpg", help="path to GnuPG with gpgconf alongside it")
    args = parser.parse_args()
    binary = shutil.which(args.gpg)
    if not binary:
        parser.error("GnuPG executable not found")
    run(args.target, args.identity, binary)
