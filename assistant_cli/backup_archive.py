"""Seal explicit SQLite stores for custody and recover into quarantine."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory, gettempdir

from . import backup, backup_workspace as ws

MIB = 1024 * 1024


def _members(stores):
    return {f"{store}/{name}" for store, filename in stores.items() for name in (filename, backup.MANIFEST)}


def unpack(archive, destination, *, member_limit, expect_stores=None, expect_workspace=False):
    legacy = _members(backup.STORE_FILES)
    expanded = _members(backup.ARCHIVE_STORES)
    files, directories = set(), set()
    workspace_members = {}
    workspace_bytes = 0
    with tarfile.open(archive, "r:") as tar:
        for member in tar:
            if member.isdir() and member.name in backup.ARCHIVE_STORES and member.size == 0:
                if member.name in directories:
                    raise ValueError("duplicate snapshot directory")
                directories.add(member.name)
                continue
            if member.name == ws.MANIFEST or member.name.startswith(ws.PREFIX):
                manifest = member.name == ws.MANIFEST
                if not manifest:
                    ws._name(member.name[len(ws.PREFIX):])
                if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        or member.name in workspace_members or len(workspace_members) >= ws.MAX_FILES + 1
                        or not (0 if not manifest else 1) <= member.size <= min(member_limit, 32768 if manifest else ws.MAX_FILE)):
                    raise ValueError("unexpected workspace archive member")
                workspace_bytes += 0 if manifest else member.size
                if workspace_bytes > ws.MAX_TOTAL:
                    raise ValueError("workspace exceeds the configured archive size")
                workspace_members[member.name] = member.size
                path = destination / member.name
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tar.extractfile(member) as stream, backup._private_file(path).open("wb") as out:
                    shutil.copyfileobj(stream, out)
                continue
            if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or member.name not in expanded
                    or member.name in files or not 0 < member.size <= member_limit
                    or (member.name.endswith("/" + backup.MANIFEST) and member.size > 16384)):
                raise ValueError("unexpected snapshot archive member")
            files.add(member.name)
            path = destination / member.name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tar.extractfile(member) as stream, backup._private_file(path).open("wb") as out:
                shutil.copyfileobj(stream, out)
    if files == expanded:
        selected = backup.ARCHIVE_STORES
    elif files == legacy and directories <= backup.STORE_FILES.keys():
        selected = backup.STORE_FILES
    else:
        raise ValueError("incomplete snapshot archive")
    if expect_stores is not None and len(selected) != expect_stores:
        raise ValueError("archive store count differs from the handoff receipt")
    if workspace_members:
        if selected is not backup.ARCHIVE_STORES:
            raise ValueError("workspace requires the six-store archive")
        ws.validate_members(workspace_members, destination)
    elif expect_workspace:
        raise ValueError("archive is missing the expected workspace")
    return selected


@contextmanager
def output_directory(path):
    scratch = Path(gettempdir()).resolve()
    if scratch.is_relative_to(Path(__file__).resolve().parents[1]) or scratch.is_relative_to(Path(path).resolve()):
        raise ValueError("use private temporary storage outside the checkout and destination")
    destination = backup._directory(path)
    try:
        yield destination
    finally:
        # Remove only an empty reservation. Never overwrite or clean existing archives.
        try:
            destination.rmdir()
        except OSError:
            pass


def gpg(args, *, output=None):
    result = subprocess.run(["gpg", "--no-options", "--batch", "--no-auto-key-retrieve", "--disable-dirmngr", *args], stdin=subprocess.DEVNULL,
                            stdout=output if output else subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=180)
    if result.returncode:
        raise ValueError("GnuPG operation failed; check the key and agent availability")
    return result.stdout


def public_key(path, expected, work):
    if not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", expected):
        raise ValueError("supply the full fingerprint independently confirmed by the receiver")
    with path.open("rb") as src:
        key = src.read(MIB + 1)
    if len(key) > MIB or not key:
        raise ValueError("invalid recipient key size")
    # Use precisely the bytes we inspected even if the supplied key file changes.
    keyfile = work / "recipient.key"
    keyfile.write_bytes(key)
    home = work / "sender"
    home.mkdir(mode=0o700)
    options = ["--homedir", str(home), "--no-autostart", "--no-keyring"]
    listing = gpg([*options, "--with-colons", "--show-keys", str(keyfile)]).splitlines()
    fingerprints = []
    primary = False
    for line in listing:
        fields = line.split(b":")
        if fields[0] in (b"sec", b"ssb"):
            raise ValueError("sender requires a public key export")
        if fields[0] in (b"pub", b"sub"):
            primary = fields[0] == b"pub"
        elif fields[0] == b"fpr" and primary:
            fingerprints.append(fields[9].decode("ascii"))
            primary = False
    if fingerprints != [expected.upper()]:
        raise ValueError("recipient key does not match the pinned primary fingerprint")
    return [*options, "--recipient-file", str(keyfile)]


def seal(sources, destination, revision, keyfile, fingerprint, limit, *, workspace=None):
    if not isinstance(sources, dict):
        raise ValueError("supply a source map")
    stores = backup.ARCHIVE_STORES if sources.keys() == backup.ARCHIVE_STORES.keys() else backup.STORE_FILES
    if sources.keys() != stores.keys():
        raise ValueError("supply the exact legacy five stores or all six with qq-delivery")
    if not all(isinstance(p, str) and Path(p).is_absolute() for p in sources.values()):
        raise ValueError("supply absolute local database paths")
    paths = [Path(p) for p in sources.values()]
    if any(p.samefile(q) for i, p in enumerate(paths) for q in paths[:i]):
        raise ValueError("each store requires a distinct database")
    if workspace is not None and stores is not backup.ARCHIVE_STORES:
        raise ValueError("workspace requires the six-store archive")
    workspace_files = 0
    with output_directory(destination) as dest, TemporaryDirectory(prefix="pa-seal-") as tmp:
        work = Path(tmp)
        recipient = public_key(keyfile, fingerprint, work)
        archive = work / "snapshots.tar"
        with tarfile.open(archive, "x:", format=tarfile.USTAR_FORMAT) as tar:
            for store, name in stores.items():
                bundle = work / store
                backup.snapshot(sources[store], bundle, store=store, revision=revision)
                for filename in (name, backup.MANIFEST):
                    path = bundle / filename
                    if tar.offset + path.stat().st_size + 512 > limit:
                        raise ValueError("snapshot archive exceeds configured size")
                    tar.add(path, arcname=f"{store}/{filename}", recursive=False)
            if workspace is not None:
                workspace_files = ws.add(tar, *workspace, limit)
        if archive.stat().st_size > limit:
            raise ValueError("snapshot archive exceeds configured size")
        partial = dest / ".sealing"
        try:
            with backup._private_file(partial).open("wb") as out:
                gpg([*recipient, "--output", "-", "--encrypt", str(archive)], output=out)
                out.flush()
                os.fsync(out.fileno())
            digest = backup._digest(partial)
            partial.rename(dest / "backup.gpg")
        finally:
            partial.unlink(missing_ok=True)
    result = {"status": "sealed", "stores": len(paths), "revision": revision,
              "recipient": fingerprint.upper(), "sha256": digest}
    if workspace_files:
        result["workspace_files"] = workspace_files
    return result


def recover(archive, destination, revision, checksum, keyring, limit, *, expect_stores=None, expect_workspace=False):
    if not re.fullmatch(r"[0-9a-f]{64}", checksum) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("expected a ciphertext SHA-256 and full code revision")
    if not keyring.is_dir():
        raise ValueError("recipient keyring not found")
    with output_directory(destination) as dest, TemporaryDirectory(prefix="pa-open-") as tmp:
        work = Path(tmp)
        cipher = work / "received.gpg"
        digest = hashlib.sha256()
        cipher_limit = limit + max(MIB, limit // 50)
        with archive.open("rb") as src, cipher.open("xb") as out:
            while block := src.read(MIB):
                if out.tell() + len(block) > cipher_limit:
                    raise ValueError("ciphertext exceeds configured size")
                digest.update(block)
                out.write(block)
        if digest.hexdigest() != checksum:
            raise ValueError("ciphertext differs from the handoff receipt")
        plain = work / "snapshots.tar"
        with plain.open("xb") as out:
            gpg(["--homedir", str(keyring.resolve()), "--max-output", str(limit),
                 "--output", "-", "--decrypt", str(cipher)], output=out)
        if plain.stat().st_size > limit:
            raise ValueError("snapshot archive exceeds configured size")
        stores = unpack(plain, work / "unpacked", member_limit=limit, expect_stores=expect_stores,
                        expect_workspace=expect_workspace)
        workspace = work / "unpacked" / "workspace"
        has_workspace = workspace.is_dir()
        # Only publish the complete guarded set, on the destination filesystem.
        with TemporaryDirectory(prefix=".restoring-", dir=dest) as staging:
            prepared = Path(staging) / "stores"
            prepared.mkdir(mode=0o700)
            for store in stores:
                bundle = work / "unpacked" / store
                manifest = json.loads((bundle / backup.MANIFEST).read_bytes())
                if not isinstance(manifest, dict) or manifest.get("code_revision") != revision:
                    raise ValueError("snapshot revision differs from the handoff receipt")
                selected = "assistant" if manifest.get("format") == 1 else manifest.get("store")
                if selected != store:
                    raise ValueError("snapshot store does not match archive member")
                backup.restore(bundle, prepared / store)
            if has_workspace:
                # Publish database and workspace together with a single same-filesystem rename.
                stage_root = Path(staging) / "quarantine"
                stage_root.mkdir(mode=0o700)
                prepared.rename(stage_root / "stores")
                shutil.copytree(workspace, stage_root / "workspace")
                stage_root.rename(dest / "quarantine")
            else:
                prepared.rename(dest / "stores")
    status = {"status": "review_only", "stores": len(stores), "revision": revision}
    if has_workspace:
        status["workspace_in_quarantine"] = True
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("seal")
    pack.add_argument("--sources", type=Path, required=True, help="private JSON object of five or six named absolute paths")
    pack.add_argument("--recipient-key", type=Path, required=True)
    pack.add_argument("--fingerprint", required=True)
    pack.add_argument("--workspace-root", type=Path, help="explicit private workspace root (Linux)")
    pack.add_argument("--workspace-selection", type=Path, help="private JSON list of exact relative paths")
    open_cmd = commands.add_parser("restore")
    open_cmd.add_argument("--archive", type=Path, required=True)
    open_cmd.add_argument("--sha256", required=True)
    open_cmd.add_argument("--keyring", type=Path, required=True)
    open_cmd.add_argument("--expect-stores", type=int, choices=(5, 6), help="store count on the handoff receipt")
    open_cmd.add_argument("--expect-workspace", action="store_true", help="refuse an archive without selected workspace files")
    for cmd in (pack, open_cmd):
        cmd.add_argument("--revision", required=True)
        cmd.add_argument("--destination", type=Path, required=True, help="new directory outside the checkout")
        cmd.add_argument("--max-mib", type=int, default=512, help="maximum plaintext tar size")
    args = parser.parse_args(argv)
    if args.max_mib < 1:
        parser.error("size limit must be positive")
    try:
        if args.command == "seal":
            with args.sources.open("rb") as stream:
                raw = stream.read(16385)
            if len(raw) > 16384:
                raise ValueError("source map too large")
            workspace = None
            if bool(args.workspace_root) != bool(args.workspace_selection):
                raise ValueError("workspace root and exact selection must be supplied together")
            if args.workspace_root:
                with args.workspace_selection.open("rb") as stream:
                    selection = stream.read(16385)
                if len(selection) > 16384:
                    raise ValueError("workspace selection too large")
                workspace = (args.workspace_root, json.loads(selection))
            result = seal(json.loads(raw), args.destination, args.revision, args.recipient_key,
                          args.fingerprint, args.max_mib * MIB, workspace=workspace)
        else:
            result = recover(args.archive, args.destination, args.revision, args.sha256,
                             args.keyring, args.max_mib * MIB, expect_stores=args.expect_stores,
                             expect_workspace=args.expect_workspace)
    except (OSError, ValueError, sqlite3.Error, tarfile.TarError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"archive operation failed: {exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
