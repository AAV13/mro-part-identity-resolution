"""
Loads a minimal full-catalogue index: NIIN, supply class and item name for
every item in FLIS, not just the three target classes.

Purpose: supersession chains routinely point at replacements outside the
loaded subset. Without this, the resolver can only say "unknown item" about
a part that is perfectly well catalogued - a subsetting artefact presented
as a system limitation. Three columns over 17 million rows is cheap, and it
lets the resolver name any item it encounters while keeping attributes and
inventory scoped to the three classes it actually indexes.
"""

import time                                             # to report how long the single large scan takes
import duckdb                                           # the working database

RAW = "data/raw/flis"                                   # root of the raw FLIS extracts, read-only throughout
DB = "data/mro.duckdb"                                  # the working database this script adds a table to

con = duckdb.connect(DB)                                # read-write: this script creates one table
con.execute("SET memory_limit='6GB'")                   # cap RAM so the scan spills to disk rather than exhausting the machine

print("loading full catalogue index (three columns, all 17M rows)")       # states the scope before the wait begins
t0 = time.time()                                        # start the timer

con.execute(f"""
    CREATE OR REPLACE TABLE part_master_full AS
    SELECT FSC,                                         -- supply class, so out-of-scope items can still be categorised
           NIIN,                                        -- the key every other table joins on
           ITEM_NAME                                    -- the approved name, which is what a user actually needs to see
    FROM read_csv_auto('{RAW}/identification/P_FLIS_NSN.CSV', all_varchar=true)
""")                                                    # no WHERE clause: the point of this table is that it is complete

n = con.execute("SELECT count(*) FROM part_master_full").fetchone()[0]    # confirm the full row count landed
print(f"  part_master_full  {n:,} rows   ({time.time()-t0:.1f}s)")        # size and duration, for the record

in_scope = con.execute("SELECT count(*) FROM part_master").fetchone()[0]  # the subset, for comparison
print(f"  of which in the three indexed classes: {in_scope:,} ({100*in_scope/n:.1f}%)")   # states the scope boundary numerically