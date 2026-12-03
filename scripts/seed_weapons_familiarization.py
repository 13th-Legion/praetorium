#!/usr/bin/env python3
"""Set the Block 2 "Weapons Familiarization" TRADOC subject to its markdown doc.

The markdown lives in scripts/seed_data/weapons_familiarization.md (MCRP 8-10B.2
Rifle Marksmanship, Chapters 3-4). Idempotent: upserts by (block, name).
"""

import os
import re
import sys
from pathlib import Path

import psycopg2

DB_URL = os.environ.get("DATABASE_URL_SYNC")
if not DB_URL:
    print("ERROR: DATABASE_URL_SYNC environment variable is not set.", file=sys.stderr)
    sys.exit(1)
m = re.match(r'postgresql\+psycopg2://([^:]+):([^@]+)@([^:]+):(\d+)/(.+)', DB_URL)
if not m:
    print("ERROR: could not parse DATABASE_URL_SYNC", file=sys.stderr)
    sys.exit(1)
DB_PARAMS = {
    "user": m.group(1), "password": m.group(2),
    "host": m.group(3), "port": int(m.group(4)), "dbname": m.group(5),
}

BLOCK = 2
NAME = "Weapons Familiarization"
MD_PATH = Path(__file__).parent / "seed_data" / "weapons_familiarization.md"


def main():
    body = MD_PATH.read_text(encoding="utf-8")
    conn = psycopg2.connect(**DB_PARAMS)
    cur = conn.cursor()
    cur.execute("SELECT id FROM tradoc_items WHERE block = %s AND name = %s", (BLOCK, NAME))
    row = cur.fetchone()
    if row:
        cur.execute(
            "UPDATE tradoc_items SET doc_type = 'markdown', doc_title = %s, "
            "doc_body = %s, archived = FALSE WHERE id = %s",
            (NAME, body, row[0]),
        )
        print(f"updated: {NAME} (id {row[0]})")
    else:
        cur.execute(
            "INSERT INTO tradoc_items (block, block_name, name, sort_order, optional, "
            "archived, doc_type, doc_title, doc_body) "
            "VALUES (%s, %s, %s, %s, FALSE, FALSE, 'markdown', %s, %s)",
            (BLOCK, "Weapons Qualification", NAME, 5, NAME, body),
        )
        print(f"inserted: {NAME}")
    conn.commit()
    cur.close()
    conn.close()
    print("\n✅ Weapons Familiarization doc seeded.")


if __name__ == "__main__":
    main()
