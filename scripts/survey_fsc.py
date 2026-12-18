"""
Survey of Federal Supply Classes in P_FLIS_NSN, to decide which classes
carry the valve, pump, seal and bearing families this project targets.

Chosen empirically rather than by assuming FSC codes, so the subset is
defensible. Single pass over the file; nothing is written.
"""

import duckdb                                           # embedded analytical DB, scans the 943 MB CSV without loading it into memory

NSN_PATH = "data/raw/flis/identification/P_FLIS_NSN.CSV"  # the spine file; every other segment joins to it on NIIN
FAMILIES = ["VALVE", "PUMP", "SEAL", "BEARING", "GASKET", "O-RING"]   # target families plus two adjacent ones kept as fallback

con = duckdb.connect()                                  # in-memory connection; the persistent database comes later, once the subset is fixed
con.execute(f"""
    CREATE VIEW nsn AS
    SELECT * FROM read_csv_auto('{NSN_PATH}', all_varchar=true)
""")                                                    # all_varchar keeps FSC and NIIN as strings, preserving their leading zeros

print("=" * 72)                                         # separator so each block is easy to find in the terminal
print("BASELINE DATA QUALITY")                          # how much of the master is usable at all, before any filtering
print("=" * 72)                                         # closing separator

baseline = con.execute("""
    SELECT count(*)                                                      AS total_niins,
           sum(CASE WHEN ITEM_NAME = 'UNKNOWN' THEN 1 ELSE 0 END)        AS unknown_name,
           sum(CASE WHEN CANCELLED_NIIN IS NOT NULL THEN 1 ELSE 0 END)   AS has_cancellation,
           count(DISTINCT FSC)                                           AS distinct_fsc
    FROM nsn
""").fetchone()                                         # one pass computes all four figures together
print(f"total NIINs:            {baseline[0]:,}")       # overall size of the master catalog
print(f"ITEM_NAME = UNKNOWN:    {baseline[1]:,}  ({100*baseline[1]/baseline[0]:.1f}%)")   # placeholder rate is a real data-quality finding
print(f"with CANCELLED_NIIN:    {baseline[2]:,}  ({100*baseline[2]/baseline[0]:.1f}%)")   # tells us how many real supersession edges exist
print(f"distinct FSC classes:   {baseline[3]:,}")       # breadth of the classification, for context

# Build one OR clause per family so a single grouped query can attribute
# each matching NIIN to its Federal Supply Class.
like_clause = " OR ".join([f"ITEM_NAME LIKE '%{f}%'" for f in FAMILIES])   # LIKE is case-sensitive here; FLIS item names are stored uppercase

print()                                                 # spacing between blocks
print("=" * 72)                                         # separator
print("FSC CLASSES CARRYING TARGET FAMILIES")           # the question this script exists to answer
print("=" * 72)                                         # closing separator

rows = con.execute(f"""
    SELECT FSC,
           count(*)                   AS niins,
           count(DISTINCT ITEM_NAME)  AS distinct_names
    FROM nsn
    WHERE {like_clause}
    GROUP BY FSC
    HAVING count(*) >= 200
    ORDER BY niins DESC
    LIMIT 25
""").fetchall()                                         # the HAVING floor drops incidental keyword matches in unrelated classes

print(f"{'FSC':<6} {'NIINs':>9} {'names':>8}")          # column header for the table below
for fsc, n, names in rows:                              # one line per candidate class
    print(f"{fsc:<6} {n:>9,} {names:>8,}")              # right-align the counts so magnitudes are comparable at a glance

print()                                                 # spacing before the per-class detail
print("=" * 72)                                         # separator
print("TOP ITEM NAMES IN THE LEADING CLASSES")          # confirms each class really is the family we think it is
print("=" * 72)                                         # closing separator

for fsc, n, _ in rows[:8]:                              # inspect only the eight largest candidates; beyond that is noise
    top = con.execute(f"""
        SELECT ITEM_NAME, count(*) AS c
        FROM nsn
        WHERE FSC = '{fsc}'
        GROUP BY ITEM_NAME
        ORDER BY c DESC
        LIMIT 5
    """).fetchall()                                     # the five most common item names characterise the class
    print(f"\nFSC {fsc}  ({n:,} matching NIINs)")       # header naming the class and its match count
    for name, c in top:                                 # print each item name with its frequency
        print(f"    {c:>8,}  {name}")                   # frequency first so the list reads as a ranking