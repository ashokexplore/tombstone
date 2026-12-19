#!/usr/bin/env bash
# Example pre-purge backup. $TOMBSTONE_OBJECTS = space separated fqns about to be purged.
# Pick the line for your engine; the purge is aborted if this script fails.
set -euo pipefail
echo "backing up: $TOMBSTONE_OBJECTS"
# postgres : pg_dump "$DB_DSN" -n tombstone -Fc -f "tombstone-$(date +%F).dump"
# oracle   : expdp ... SCHEMAS=ORDERS_APP INCLUDE=TABLE:\"LIKE 'TS\$%'\"
# sqlserver: BACKUP DATABASE ... or bcp per table in schema [tombstone]
# mongodb  : mongodump --uri "$DB_URI" --nsInclude '*.tombstone__*'
# cosmos   : rely on continuous backup (point-in-time restore) or export with the Data Migration tool
exit 1   # remove after choosing a real backup above
