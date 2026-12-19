"""Pre-purge backup hook for the demo: copies every table in the tombstone schema to CSV.
Real setups use pg_dump / expdp / BACKUP DATABASE / mongodump (see scripts/backup-before-purge.sh)."""
import os
from pathlib import Path

import psycopg

dsn = os.environ[os.environ.get("TOMBSTONE_BACKUP_DSN_ENV", "SHOP_DEV_DSN")]
out = Path(os.environ.get("TOMBSTONE_BACKUP_DIR", "out/backup"))
out.mkdir(parents=True, exist_ok=True)
with psycopg.connect(dsn) as c:
    tables = [r[0] for r in c.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'tombstone' AND tablename <> 'ledger'")]
    for t in tables:
        with (out / f"{t}.csv").open("wb") as f, c.cursor().copy(
                f'COPY tombstone."{t}" TO STDOUT WITH (FORMAT csv, HEADER)') as cp:
            for chunk in cp:
                f.write(chunk)
        print(f"backup: tombstone.{t} -> {out / (t + '.csv')}")
print(f"backup done for: {os.environ.get('TOMBSTONE_OBJECTS', '')}")
