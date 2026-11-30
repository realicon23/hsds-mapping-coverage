"""Create a private key for coverage-review snapshots."""

from __future__ import annotations

import argparse
import os
import secrets
import stat
import sys
import tempfile


def create_key(path: str) -> None:
    key = secrets.token_bytes(32)
    parent = os.path.dirname(os.path.abspath(path))
    with tempfile.TemporaryDirectory(prefix=".snapshot-key-", dir=parent) as directory:
        if os.name == "posix" and os.stat(directory).st_mode & 0o700 != 0o700:
            raise PermissionError("File creation mask prevents access to the temporary key directory")
        temporary_path = os.path.join(directory, "key")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temporary_path, flags, 0o600)
        try:
            if os.name == "posix" and not os.fstat(descriptor).st_mode & stat.S_IRUSR:
                raise PermissionError("File creation mask prevents owner read access to the snapshot key")
            offset = 0
            while offset < len(key):
                count = os.write(descriptor, key[offset:])
                if count <= 0:
                    raise OSError("Unable to write the complete snapshot key")
                offset += count
            if os.fstat(descriptor).st_size != len(key):
                raise OSError("Unable to write the complete snapshot key")
        finally:
            os.close(descriptor)
        os.link(temporary_path, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a private snapshot key without replacing a file.")
    parser.add_argument("path", metavar="FILE", help="Location for the new key")
    args = parser.parse_args(argv)
    try:
        create_key(args.path)
    except OSError as exc:
        print(f"snapshot_key: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
