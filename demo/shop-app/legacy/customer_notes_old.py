"""Customer notes (legacy). The notes screen was removed from the UI in 2022,
but nobody deleted this module. Tombstone flags it as a dead code path:
the code references app.customer_notes_old, yet the database never sees a read."""
import psycopg


def notes_for(dsn, customer_id):
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT note FROM app.customer_notes_old WHERE customer_id = %s",
                            (customer_id,)).fetchall()
