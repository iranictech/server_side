#!/usr/bin/env python3
"""Restricted SSH receiver: verify and unpack an immutable staging candidate.

Install this file outside the incoming release tree. No root, production
configuration, migration, restart, or arbitrary shell execution is performed.
"""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tarfile
import tempfile

MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBERS = 200_000
COMMAND = re.compile(r"gold-receive ([0-9a-f]{40}) ([0-9a-f]{64})\Z")


def extract_source(archive, destination):
    """Reject traversal, symlinks, devices and overwrites before extracting."""
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > MAX_MEMBERS:
            raise ValueError("Too many archive entries")
        seen = set()
        total = 0
        for member in members:
            name = PurePosixPath(member.name)
            if (name.is_absolute() or not name.parts or
                    any(part in {"..", ".git"} for part in name.parts) or
                    name in seen or not (member.isdir() or member.isfile())):
                raise ValueError(f"Unsafe archive entry: {member.name}")
            # Never install production credentials or runtime settings.
            if name == PurePosixPath("src/core/settings.py"):
                raise ValueError("Runtime settings are not release artifacts")
            total += member.size
            if total > MAX_UNPACKED_BYTES:
                raise ValueError("Unpacked archive exceeds limit")
            seen.add(name)
        tar.extractall(destination, members=members, filter="data")
    for required in ("src/manage.py", "requirements.txt"):
        if not (destination / required).is_file():
            raise ValueError(f"Missing expected source file: {required}")


def receive(state, command, stream):
    match = COMMAND.fullmatch(command)
    if match is None:
        raise ValueError("Invalid restricted deployment command")
    sha, expected = match.groups()
    state = state.resolve(strict=True)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o022:
        raise PermissionError("Staging state must be owned by deploy user and private")
    if os.getuid() == 0:
        raise PermissionError("The staging receiver must not run as root")
    releases = state / "releases"
    releases.mkdir(mode=0o700, exist_ok=True)
    if releases.is_symlink() or not releases.is_dir():
        raise PermissionError("Invalid releases directory")
    with (state / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = releases / sha
        temp = Path(tempfile.mkdtemp(prefix=".incoming-", dir=releases))
        try:
            archive = temp / "source.tar.gz"
            digest = hashlib.sha256()
            size = 0
            with archive.open("xb") as out:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_ARCHIVE_BYTES:
                        raise ValueError("Archive exceeds transfer limit")
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != expected:
                raise ValueError("Archive SHA-256 mismatch")
            if target.exists():
                if (target.is_symlink() or
                        (target / "SHA256").read_text().strip() != expected):
                    raise ValueError("Existing immutable release does not match")
            else:
                source = temp / "source"
                source.mkdir(mode=0o700)
                extract_source(archive, source)
                (temp / "SHA256").write_text(expected + "\n")
                temp.rename(target)
            # Candidate pointer is NOT the running production or staging app.
            # Explicit server-side service promotion must be provisioned separately.
            pointer = state / f".candidate-{os.getpid()}"
            try:
                pointer.symlink_to(Path("releases") / sha / "source")
                pointer.replace(state / "candidate")
            finally:
                pointer.unlink(missing_ok=True)
            print(f"STAGING CANDIDATE READY {sha} {expected}")
        finally:
            if temp.exists():
                shutil.rmtree(temp)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    receive(args.state, os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer)


if __name__ == "__main__":
    main()
