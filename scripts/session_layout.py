"""Locations for packaged code and both organized and legacy recording sessions.

Video filenames in manifests/calibration retain their original basenames. Resolve
source files with raw_file; exported combined/synced filenames are session-relative.
"""
from pathlib import Path
import json
import stat

from session_lock import session_lock

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def session_root(folder):
    root = Path(folder)
    if root.name == "raw" and (root / "session.json").is_file():
        return root.parent
    return root


def raw_directory(folder):
    root = session_root(folder)
    return root / "raw" if (root / "raw" / "session.json").is_file() else root


def raw_file(folder, filename):
    return raw_directory(folder) / filename


def manifest_path(folder):
    return raw_file(folder, "session.json")


def calibration_path(folder):
    root = session_root(folder)
    legacy = root / "sync_calibration.json"
    organized = root / "sync_diagnostics" / "sync_calibration.json"
    if organized.exists():
        return organized
    if legacy.exists() or raw_directory(root) == root:
        return legacy
    return organized


def update_manifest(folder, change):
    """Apply change(manifest) to raw/session.json under the session lock, atomically."""
    path = manifest_path(folder)
    with session_lock(session_root(folder)):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        change(manifest)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        temporary.replace(path)
        return manifest


def _linked(path):
    # Windows reparse points include junctions; compatible with Python 3.11.
    return path.is_symlink() or (path.exists() and bool(
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def organize_session(folder):
    """Move a completed flat session into raw/, preserving every file's bytes.

    Refuse collisions/links before moving anything, and roll back completed moves
    if a move fails. Existing manifests keep their original basename references.
    """
    supplied = Path(folder)
    if _linked(supplied):
        raise ValueError("Use a real session directory, not a filesystem link")
    root = supplied.resolve(strict=True)
    with session_lock(root):
        return _organize_session(root)


def _organize_session(root):
    manifest = root / "session.json"
    if not manifest.exists() and (root / "raw" / "session.json").is_file():
        return []
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not data.get("finished"):
        raise ValueError(f"Stop recording before organizing {root.name}")
    for directory in (root / "raw", root / "sync_diagnostics"):
        if _linked(directory):
            raise ValueError(f"Refusing linked directory: {directory}")
    moves = []
    for source in root.iterdir():
        if _linked(source):
            raise ValueError(f"Refusing linked file/directory: {source}")
        if (not source.is_file() or source.name == ".session.lock"
                or source.name.startswith(("combined", "sync_streams"))):
            continue
        destination = root / ("sync_diagnostics" if source.name == "sync_calibration.json" else "raw") / source.name
        if destination.exists():
            raise FileExistsError(f"Destination already exists: {destination}")
        if not destination.resolve().is_relative_to(root):
            raise ValueError("Destination outside session directory")
        moves.append((source, destination))
    # Keep the manifest in place until all its source files have moved.
    moves.sort(key=lambda pair: pair[0].name == "session.json")
    completed = []
    try:
        for source, destination in moves:
            destination.parent.mkdir(exist_ok=True)
            # Windows rename refuses collisions rather than replacing files.
            source.rename(destination)
            completed.append((source, destination))
    except BaseException:
        for source, destination in reversed(completed):
            destination.rename(source)
        raise
    return completed


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Organize completed sessions into raw/; preserve file contents.")
    parser.add_argument("session", nargs="+", type=Path)
    args = parser.parse_args()
    for folder in args.session:
        moved = organize_session(folder)
        print(f"{folder.name}: moved {len(moved)} files")
