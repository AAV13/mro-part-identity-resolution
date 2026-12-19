"""
Builds the working DuckDB database for the project: every FLIS segment
filtered down to the three target Federal Supply Classes.

Codes are loaded as-is. No semantic filtering on RNCC/RNVC/ISC happens
here, because those rules belong in the modelling layer where they can be
changed and tested, not baked into ingest.
"""

import duckdb                                           # embedded analytical DB; also the project's working store
import time                                             # to report how long each load takes, since some scan several GB

RAW = "data/raw/flis"                                   # root of the raw FLIS extracts, kept read-only throughout
DB = "data/mro.duckdb"                                  # the persistent working database this script creates
TARGET_FSC = ("4820", "3110", "5331")                   # valves nonpowered, antifriction bearings, o-rings

con = duckdb.connect(DB)                                # opens or creates the database file on disk
con.execute("SET memory_limit='6GB'")                   # cap RAM so large joins spill to disk rather than exhausting the machine
con.execute("SET preserve_insertion_order=false")       # allows DuckDB to reorder for speed; row order is irrelevant here

fsc_list = ", ".join([f"'{f}'" for f in TARGET_FSC])    # builds the SQL IN-list, quoted so FSC stays a string with leading zeros


def load(name, sql):                                    # small helper so every load reports consistently
    t0 = time.time()                                    # start the timer before the statement runs
    con.execute(f"CREATE OR REPLACE TABLE {name} AS {sql}")        # CREATE OR REPLACE makes the script safe to re-run
    n = con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]  # row count of what was just written
    print(f"  {name:<24} {n:>12,} rows   ({time.time()-t0:.1f}s)") # aligned output so the table sizes are easy to compare


print("building subset for FSC", TARGET_FSC)            # echo the scope so the output is self-documenting
print()                                                 # blank line before the load report

# The master record comes first: every later filter is driven by the NIIN
# set it defines, so it must exist before anything else is loaded.
load("part_master", f"""
    SELECT FSC, NIIN, INC, ITEM_NAME, SOS, END_ITEM_NAME, CANCELLED_NIIN
    FROM read_csv_auto('{RAW}/identification/P_FLIS_NSN.CSV', all_varchar=true)
    WHERE FSC IN ({fsc_list})
""")                                                    # all_varchar keeps FSC, NIIN and INC as strings so leading zeros survive

# Semi-join against part_master rather than a WHERE IN subquery: DuckDB
# pushes it into the scan, so the 2.8 GB characteristics file is filtered
# while being read instead of after.
load("part_characteristics", f"""
    SELECT c.NIIN, c.MRC, c.REQUIREMENTS_STATEMENT, c.CLEAR_TEXT_REPLY
    FROM read_csv_auto('{RAW}/characteristics/V_CHARACTERISTICS.CSV', all_varchar=true) c
    SEMI JOIN part_master m ON c.NIIN = m.NIIN
""")                                                    # one attribute per row: this is the entity-attribute-value spec table

load("part_reference", f"""
    SELECT r.NIIN, r.PART_NUMBER, r.CAGE_CODE, r.CAGE_STATUS,
           r.RNCC, r.RNVC, r.DAC, r.RNAAC, r.RNFC, r.RNSC
    FROM read_csv_auto('{RAW}/reference/V_FLIS_PART.CSV', all_varchar=true) r
    SEMI JOIN part_master m ON r.NIIN = m.NIIN
""")                                                    # manufacturer part numbers per item; RNCC/RNVC decide which are true equivalences

load("part_standardization", f"""
    SELECT s.NIIN, s.RELATED_NSN, s.ISC, s.ORIG_STDZN_DEC, s.DT_STDZN_DEC, s.NIIN_STAT_CD
    FROM read_csv_auto('{RAW}/identification/V_FLIS_STANDARDIZATION.CSV', all_varchar=true) s
    SEMI JOIN part_master m ON s.NIIN = m.NIIN
    WHERE s.RELATED_NSN IS NOT NULL
""")                                                    # the null rows carry no relationship, so they are dropped at ingest

load("part_cancelled", f"""
    SELECT c.NIIN, c.CANCELLED_NIIN_FSC, c.CANCELLED_NIIN, c.NIIN_STAT_CD, c.EFF_DATE
    FROM read_csv_auto('{RAW}/identification/V_FLIS_CANCELLED_NIIN.CSV', all_varchar=true) c
    SEMI JOIN part_master m ON c.NIIN = m.NIIN
""")                                                    # supersession edges with an effective date, straight from source

load("part_flags", f"""
    SELECT i.NIIN, i.INC, i.CRIT_CD, i.HMIC, i.ENAC, i.LST_KWN_SOS
    FROM read_csv_auto('{RAW}/identification/V_FLIS_IDENTIFICATION.CSV', all_varchar=true) i
    SEMI JOIN part_master m ON i.NIIN = m.NIIN
""")                                                    # criticality and hazmat flags; the remaining 12 columns are not needed

print()                                                 # separate the subset loads from the reference-table loads
print("reference tables (loaded whole, all small)")     # these are lookups, not filtered by FSC

load("ref_codes", f"""
    SELECT CODE, LITERAL, DESCRIPTION
    FROM read_csv_auto('{RAW}/identification/P_HELP.CSV', all_varchar=true)
""")                                                    # the dictionary that decodes RNCC, RNVC, ISC, CRIT_CD and the rest

load("ref_fsc", f"""
    SELECT * FROM read_csv_auto('{RAW}/h-series/V_H2_FSC.CSV', all_varchar=true)
""")                                                    # Federal Supply Class code to title

load("ref_inc", f"""
    SELECT * FROM read_csv_auto('{RAW}/h-series/V_H6_NAME_INC.CSV', all_varchar=true)
""")                                                    # the approved item name directory: the label space for name enrichment

load("ref_fsc_inc", f"""
    SELECT * FROM read_csv_auto('{RAW}/h-series/V_H2_FSC_INC.CSV', all_varchar=true)
""")                                                    # which item names are valid within which class; constrains the label space per FSC

load("part_master_full", f"""
    SELECT FSC, NIIN, ITEM_NAME
    FROM read_csv_auto('{RAW}/identification/P_FLIS_NSN.CSV', all_varchar=true)
""")                                                    # whole catalogue, three columns only: existence and naming for any NIIN

print()                                                 # blank line before the summary
print(f"database written to {DB}")                      # confirm where the artefact landed
print("tables:")                                        # list what is now queryable, as a sanity check
for t in con.execute("SHOW TABLES").fetchall():         # SHOW TABLES returns one-tuples of table names
    print(f"  {t[0]}")                                  # indent to nest under the header