"""Atomic file replacement shared by library and configuration writers."""

import contextlib
import os
import stat
import tempfile
from collections.abc import Iterator


@contextlib.contextmanager
def _atomic_output(
    dest: str | os.PathLike[str],
    *,
    sync_directory: bool = False,
    preserve_mode: bool = False,
) -> Iterator[str]:
    """Stage a file beside its destination and replace it after a successful write."""
    dest = os.fspath(dest)
    parent = os.path.dirname(dest) or "."
    with tempfile.TemporaryDirectory(dir=parent, prefix=".cquarry-") as staging:
        payload = os.path.join(staging, "payload")
        yield payload
        with open(payload, "rb") as stream:
            if preserve_mode:
                try:
                    mode = os.stat(dest, follow_symlinks=False).st_mode
                except FileNotFoundError:
                    mode = 0
                if stat.S_ISREG(mode):
                    os.chmod(payload, stat.S_IMODE(mode))
            os.fsync(stream.fileno())
        os.replace(payload, dest)
    if sync_directory and os.name != "nt":
        fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
