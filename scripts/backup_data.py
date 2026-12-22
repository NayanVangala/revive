#!/usr/bin/env python3
"""Back up a Revive data dir into data/backups/<timestamp>/ + manifest.json.

Copies the SQLite DB with the sqlite3 backup API (safe against a live
WAL writer; for plain file copies the app should be stopped) and any
other files under the data dir. Prints only the backup path and counts.

    python3 scripts/backup_data.py [--data-dir DIR] [--out DIR]
    python3 scripts/backup_data.py --verify data/backups/<timestamp>

--verify is a dry-run check only: it verifies manifest sha256 hashes and
runs PRAGMA integrity_check on the backed-up DB. It never restores or
overwrites anything. Exit 0 = ok, 1 = fail.
"""
import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_db(path: Path) -> bool:
    return path.suffix.lower() in (".db", ".sqlite", ".sqlite3")


def backup(data_dir, out_root) -> Path:
    data_dir, out_root = Path(data_dir), Path(out_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = out_root / stamp
    suffix = 1
    while dest.exists():
        suffix += 1
        dest = out_root / f"{stamp}-{suffix}"
    dest.mkdir(parents=True)
    try:
        dest.chmod(0o700)  # backups contain password/session hashes
    except OSError:
        pass
    files = []
    for src in sorted(p for p in data_dir.rglob("*") if p.is_file()):
        rel = src.relative_to(data_dir)
        if "backups" in rel.parts:  # never back up backups
            continue
        if "outbox" in rel.parts:  # dev outbox holds live reset tokens
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if _is_db(src):
            src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            try:
                dst_conn = sqlite3.connect(str(target))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
        else:
            shutil.copy2(src, target)
        files.append({"name": str(rel), "size": target.stat().st_size,
                      "sha256": _sha256(target)})
    manifest = {"format": "revive-backup-v1",
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "files": files}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"backup: {dest} files={len(files)}")
    return dest


def verify_backup(path) -> bool:
    """Dry-run verify: manifest hashes + DB integrity_check. No writes
    to the live data dir, no restore."""
    folder = Path(path)
    try:
        manifest = json.loads((folder / "manifest.json").read_text())
        files = manifest["files"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    for entry in files:
        name = str(entry["name"])
        if name.startswith("/") or ".." in Path(name).parts:
            return False  # manifest names must stay inside the folder
        target = (folder / name).resolve()
        if folder.resolve() not in target.parents:
            return False
        if not target.is_file():
            return False
        if target.stat().st_size != entry["size"] or _sha256(target) != entry["sha256"]:
            return False
        if _is_db(target):
            try:
                conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
                try:
                    row = conn.execute("PRAGMA integrity_check").fetchone()
                finally:
                    conn.close()
            except sqlite3.Error:
                return False
            if not row or row[0] != "ok":
                return False
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--out", default=None, help="default: <data-dir>/backups")
    ap.add_argument("--verify", default=None, help="verify a backup folder (dry-run)")
    args = ap.parse_args(argv)
    if args.verify:
        ok = verify_backup(args.verify)
        print("verify: ok" if ok else "verify: fail")
        return 0 if ok else 1
    out = Path(args.out) if args.out else Path(args.data_dir) / "backups"
    backup(args.data_dir, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
