"""A UAT-only test-data loader owned by the QA team. It lives in no application
repository, so no code scan can see it; only the database's own usage counters do.
This is why Tombstone re-proves every object in every environment."""
import sys

import psycopg

with psycopg.connect(sys.argv[1]) as c:
    for batch in range(5):
        c.execute("SELECT count(*) FROM app.tmp_import_batch WHERE batch = %s", (batch,)).fetchone()
print("uat loader: read app.tmp_import_batch")
