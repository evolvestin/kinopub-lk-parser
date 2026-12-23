# Person link health queries

Each diagnostic executes its own SQL against live, transactionally maintained
per-key groups. Director groups track distinct local people per canonical
person/title and distinct canonical people per normalized name/title. KP groups
track root people per source ID. These tables contain group membership and
multiplicity, never a global report count.

Migration 0140 initializes the groups and installs database triggers, including
for bulk SQL updates. Changes to credits, names, canonical links and KP IDs
are reflected in the same transaction. Partial indexes select duplicate groups.

## Initialization

The migration takes a SHARE ROW EXCLUSIVE lock on person and crew while
backfilling. This blocks writes to those tables until commit. Schedule an
appropriate maintenance window before production deployment and check disk
headroom for the new tables and WAL. On the local full-sized copy the four
tables occupied approximately 915 MB including indexes. Writes to relevant
records also incur trigger work.

After initialization, compare each group count with the corresponding direct
source query and measure each diagnostic with EXPLAIN (ANALYZE, BUFFERS).
Check both read latency and write workload before deployment.
