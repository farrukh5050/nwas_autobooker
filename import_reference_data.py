"""One-off: copy hospital aliases, time adjustments and the old address cache into Postgres.

Run once, against the target database, from the project folder:  python import_reference_data.py
Safe to re-run (upserts). Reads xl_data/hospital names.xlsx, xl_data/time_adjust.xlsx and
xl_data/address_cache.db (the cache is skipped if the file is missing).
"""
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pandas as pd
from sqlalchemy.dialects.postgresql import insert as pg_insert

from database.pg_models import AddressCache, HospitalAlias, TimeAdjustment
from database.postgres import session_scope

XL = Path("xl_data")


def upsert(db, model, key, rows):
    if not rows:
        return
    cols = [c for c in rows[0] if c != key]
    for i in range(0, len(rows), 1000):
        stmt = pg_insert(model)
        db.execute(
            stmt.on_conflict_do_update(index_elements=[key], set_={c: stmt.excluded[c] for c in cols}),
            rows[i:i + 1000],
        )


def main():
    aliases = {}
    for _, r in pd.read_excel(XL / "hospital names.xlsx").iterrows():
        if pd.notna(r["pts name"]) and pd.notna(r["ghost name"]):
            key = str(r["pts name"]).strip().lower()
            if key:  # an empty key would match every address
                aliases[key] = str(r["ghost name"]).strip()

    adjustments = {}
    for _, r in pd.read_excel(XL / "time_adjust.xlsx").iterrows():
        adjustments[str(r["name"]).strip()] = (str(r["address"]).strip(), int(r["time adjust"]))

    cache = []
    cache_db = XL / "address_cache.db"
    if cache_db.is_file():
        con = sqlite3.connect(cache_db)
        for q, text, lat, lng, zid, zname, pc, town, used in con.execute(
            "SELECT query, text, lat, lng, zone_id, zone_name, postCode, town, last_used FROM addresses"
        ):
            cache.append(dict(
                query=q, text=text, lat=lat, lng=lng, zone_id=zid, zone_name=zname,
                post_code=pc, town=town, last_used=date.fromisoformat(used) if used else date.today(),
            ))
        con.close()

    with session_scope() as db:
        upsert(db, HospitalAlias, "pts_name", [dict(pts_name=k, ghost_name=v) for k, v in aliases.items()])
        upsert(db, TimeAdjustment, "name",
               [dict(name=k, address=a, minutes=m) for k, (a, m) in adjustments.items()])
        upsert(db, AddressCache, "query", cache)

    print(f"hospital aliases: {len(aliases)}, time adjustments: {len(adjustments)}, cached addresses: {len(cache)}")


if __name__ == "__main__":
    sys.exit(main())
