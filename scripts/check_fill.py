"""
Fill-rate checks on the two FLIS segments whose usefulness depends on how
often their key fields are actually populated: the standardization segment
(alternate and replacement edges) and the identification segment
(criticality codes). Read-only.
"""

import duckdb                                           # embedded analytical DB; each file is scanned once, not loaded

STD_PATH = "data/raw/flis/identification/V_FLIS_STANDARDIZATION.CSV"   # candidate source of ALTERNATE_FOR edges
IDN_PATH = "data/raw/flis/identification/V_FLIS_IDENTIFICATION.CSV"    # candidate source of real criticality labels

con = duckdb.connect()                                  # in-memory connection; nothing is persisted by this script

print("=" * 72)                                         # separator so each block is findable in terminal output
print("STANDARDIZATION SEGMENT - ARE THERE REAL RELATIONSHIP EDGES?")  # the question this block answers
print("=" * 72)                                         # closing separator

con.execute(f"""
    CREATE VIEW std AS
    SELECT * FROM read_csv_auto('{STD_PATH}', all_varchar=true)
""")                                                    # all_varchar preserves leading zeros in NIIN and NSN values

std = con.execute("""
    SELECT count(*)                                                    AS total_rows,
           sum(CASE WHEN RELATED_NSN IS NOT NULL THEN 1 ELSE 0 END)    AS has_related,
           count(DISTINCT NIIN)                                        AS distinct_niin,
           count(DISTINCT RELATED_NSN)                                 AS distinct_related
    FROM std
""").fetchone()                                         # one pass gives totals, fill count and both cardinalities
print(f"total rows:              {std[0]:,}")           # confirms the one-row-per-NIIN assumption
print(f"RELATED_NSN populated:   {std[1]:,}  ({100*std[1]/std[0]:.2f}%)")   # the number that decides whether alternates are real
print(f"distinct NIIN:           {std[2]:,}")           # how many items appear at all
print(f"distinct RELATED_NSN:    {std[3]:,}")           # how many distinct targets those edges point to

print("\nISC distribution (relationship type codes):")  # ISC tells us what kind of relationship each edge represents
isc = con.execute("""
    SELECT ISC, count(*) AS n
    FROM std
    WHERE RELATED_NSN IS NOT NULL
    GROUP BY ISC
    ORDER BY n DESC
""").fetchall()                                         # restricted to populated rows, since null rows carry no relationship
for code, n in isc:                                     # print each code with its frequency
    print(f"  ISC {str(code):<6} {n:>10,}")             # str() guards against a null code breaking the format spec

print()                                                 # spacing between the two file blocks
print("=" * 72)                                         # separator
print("IDENTIFICATION SEGMENT - ARE THERE REAL CRITICALITY LABELS?")  # the question this block answers
print("=" * 72)                                         # closing separator

con.execute(f"""
    CREATE VIEW idn AS
    SELECT * FROM read_csv_auto('{IDN_PATH}', all_varchar=true)
""")                                                    # second view over the identification segment

idn = con.execute("""
    SELECT count(*)                                              AS total_rows,
           sum(CASE WHEN CRIT_CD IS NOT NULL THEN 1 ELSE 0 END)  AS has_crit,
           sum(CASE WHEN HMIC   IS NOT NULL THEN 1 ELSE 0 END)   AS has_hmic
    FROM idn
""").fetchone()                                         # fill counts for the two fields worth keeping
print(f"total rows:              {idn[0]:,}")           # should match the NIIN count from P_FLIS_NSN
print(f"CRIT_CD populated:       {idn[1]:,}  ({100*idn[1]/idn[0]:.2f}%)")   # decides whether criticality labels are usable
print(f"HMIC populated:          {idn[2]:,}  ({100*idn[2]/idn[0]:.2f}%)")   # hazmat flag, useful as a handling feature

print("\nCRIT_CD distribution:")                        # the class balance of the criticality label
crit = con.execute("""
    SELECT CRIT_CD, count(*) AS n
    FROM idn
    WHERE CRIT_CD IS NOT NULL
    GROUP BY CRIT_CD
    ORDER BY n DESC
    LIMIT 15
""").fetchall()                                         # top codes only; a long tail of rare codes is not informative here
for code, n in crit:                                    # print each code with its frequency
    print(f"  {str(code):<6} {n:>10,}")                 # same str() guard as above