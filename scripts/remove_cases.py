"""Remove demo cases (and everything linked to them) from the live DB, plus their uploaded photos.

    python scripts/remove_cases.py C-0014 C-0015

Slots that exist in seed.db are freed; slots created for these cases are deleted. Systemic issues drop the
removed cases, and lose their approval if it belonged to one of them.
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE, SEED, UPLOADS = ROOT / "data" / "simephony.db", ROOT / "data" / "seed.db", ROOT / "uploads"


def main(ids: list[str]) -> None:
    if not ids:
        sys.exit(__doc__)
    q = ",".join("?" * len(ids))
    seed_slots = {r[0] for r in sqlite3.connect(SEED).execute("SELECT slot_id FROM slots")}
    c = sqlite3.connect(LIVE, timeout=30)
    found = [r[0] for r in c.execute(f"SELECT case_id FROM cases WHERE case_id IN ({q})", ids)]
    for (sid,) in c.execute(f"SELECT slot_id FROM slots WHERE case_id IN ({q})", ids).fetchall():
        sql = "UPDATE slots SET case_id = NULL WHERE slot_id = ?" if sid in seed_slots else "DELETE FROM slots WHERE slot_id = ?"
        c.execute(sql, (sid,))
    approvals = {r[0] for r in c.execute(f"SELECT approval_id FROM approvals WHERE case_id IN ({q})", ids)}
    for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if table == "slots":
            continue
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for col in ("case_id", "related_case_id"):
            if col in cols:
                c.execute(f"DELETE FROM {table} WHERE {col} IN ({q})", ids)
    for iid, rel, appr in c.execute("SELECT issue_id, related_cases, approval_id FROM systemic_issues").fetchall():
        old = json.loads(rel or "[]")
        new = [i for i in old if i not in ids]
        if new != old or appr in approvals:
            c.execute("UPDATE systemic_issues SET related_cases = ?, recurrence_count = ?, approval_id = ? WHERE issue_id = ?",
                      (json.dumps(new), len(new), None if appr in approvals else appr, iid))
    c.commit()
    photos = [p for cid in ids for p in UPLOADS.glob(f"{cid}_*")]
    for p in photos:
        p.unlink()
    total = c.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
    print(f"Removed {', '.join(found) or 'nothing (not found)'}; deleted {len(photos)} photo(s). {total} cases left.")


if __name__ == "__main__":
    main(sys.argv[1:])
