#!/usr/bin/env python3
"""Read-only offline replay harness using an isolated copy of a SQLite snapshot (Phase 0 / Phase 3)."""

import hashlib
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from db import RadarDB  # noqa: E402


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    src_db = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "radar_vps_20261218.db")
    if not os.path.isfile(src_db):
        print(f"[REPLAY] Snapshot DB tidak ditemukan: {src_db}", file=sys.stderr)
        return 1
    before_sha = sha256_file(src_db)
    with tempfile.TemporaryDirectory() as tmp:
        copy_db = os.path.join(tmp, "replay_copy.db")
        shutil.copy2(src_db, copy_db)
        rdb = RadarDB(copy_db)
        cfg = rdb.get_settings()
        summary = rdb.paper_summary(cfg)
        trades = rdb.list_all_paper_trades(limit=500)
        closed_net = sum(rdb._trade_net_pnl(t) for t in trades if t.get("status") != "OPEN")
        audit_cnt = 0
        for v in ("SCOUT_PASS", "WATCHLIST", "ENTERED", "REJECTED", "EXPIRED"):
            audit_cnt += len(rdb.list_audits(v, limit=500, include_archived=True))
        print(
            f"[REPLAY BASELINE] src_sha256={before_sha[:16]}... "
            f"closed={summary.get('closed_count')} open={summary.get('open_count')} "
            f"closed_net=${closed_net:.4f} "
            f"live_net=${summary.get('net_pnl_usd', 0.0):.4f} "
            f"audits={audit_cnt} trades={len(trades)}"
        )
    after_sha = sha256_file(src_db)
    if before_sha != after_sha:
        print("[REPLAY FAIL] Source snapshot SHA-256 changed!", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
