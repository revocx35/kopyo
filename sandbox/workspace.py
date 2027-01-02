"""Disposable storage for the single active broker job."""
import contextlib
import os
import shutil
import tempfile
from pathlib import Path

DISK = Path("/var/lib/kopyo-work")


def storage():
    # Never fall back to the system disk when the scratch volume is offline.
    if not DISK.is_mount():
        raise RuntimeError(f"Missing Hermes workspace mount at {DISK}")
    root = DISK / "jobs"
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def clean_orphans():
    # Called only after the broker has removed old job containers.
    for path in storage().glob("job-*"):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory(dir=storage(), prefix="job-") as directory:
        os.chown(directory, 11001, 11001)
        yield Path(directory)
