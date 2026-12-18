"""
First analysis pass over the working database. Answers three questions
that determine whether the design holds:

  1. How many parts carry enough recorded attributes to validate against?
  2. Which attributes are actually recorded, per supply class?
  3. How large is the duplicate-resolution problem?

Reads data/mro.duckdb; writes nothing.
"""

import duckdb                                           # the working database is already built, so these queries are fast

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only guards against accidentally mutating the subset


def header(text):                                       # small helper so every section is formatted identically
    print()                                             # blank line before each section
    print("=" * 72)                                     # top rule
    print(text)                                         # the section title
    print("=" * 72)                                     # bottom rule


header("1. ATTRIBUTE COVERAGE PER PART, BY SUPPLY CLASS")

rows = con.execute("""
    WITH attr AS (                                      -- attribute count per NIIN, computed once
        SELECT NIIN, count(*) AS n
        FROM part_characteristics
        GROUP BY NIIN
    )
    SELECT m.FSC,
           count(*)                                               AS parts,
           sum(CASE WHEN a.n IS NULL THEN 1 ELSE 0 END)           AS zero_attrs,
           round(avg(coalesce(a.n, 0)), 1)                        AS avg_attrs,
           median(coalesce(a.n, 0))                               AS median_attrs,
           sum(CASE WHEN coalesce(a.n, 0) >= 5 THEN 1 ELSE 0 END) AS attrs_5plus,
           max(coalesce(a.n, 0))                                  AS max_attrs
    FROM part_master m
    LEFT JOIN attr a ON m.NIIN = a.NIIN                 -- LEFT JOIN so parts with no attributes are still counted
    GROUP BY m.FSC
    ORDER BY parts DESC
""").fetchall()                                         # one row per supply class

print(f"{'FSC':<6} {'parts':>9} {'zero':>9} {'avg':>6} {'med':>5} {'>=5 attrs':>10} {'max':>5}")  # column header
for fsc, parts, zero, avg, med, five, mx in rows:       # unpack each class row
    print(f"{fsc:<6} {parts:>9,} {zero:>9,} {avg:>6} {med:>5} {five:>10,} {mx:>5}")  # aligned so classes compare at a glance
print("\n'>=5 attrs' is the population the compatibility validator can actually work on.")  # states why that column is the key one


header("2. WHICH ATTRIBUTES ARE RECORDED, PER CLASS")

attrs = con.execute("""
    SELECT FSC, REQUIREMENTS_STATEMENT, n
    FROM (
        SELECT m.FSC,
               c.REQUIREMENTS_STATEMENT,
               count(*) AS n,
               row_number() OVER (PARTITION BY m.FSC ORDER BY count(*) DESC) AS rk
        FROM part_characteristics c
        JOIN part_master m ON c.NIIN = m.NIIN           -- join back to master to attribute each row to its class
        GROUP BY m.FSC, c.REQUIREMENTS_STATEMENT
    )
    WHERE rk <= 12                                      -- top twelve per class is enough to see what is on offer
    ORDER BY FSC, n DESC
""").fetchall()                                         # ranked attribute names per class

current = None                                          # tracks which class we are printing, to insert headers
for fsc, stmt, n in attrs:                              # walk the ranked list in class order
    if fsc != current:                                  # new class reached
        print(f"\nFSC {fsc}")                           # print its header
        current = fsc                                   # remember it so the header is not repeated
    print(f"    {n:>8,}  {stmt}")                       # frequency first so the list reads as a ranking


header("3. DUPLICATE-RESOLUTION PROBLEM SIZE")

pn = con.execute("""
    WITH per_niin AS (                                  -- how many distinct part numbers each item carries
        SELECT NIIN, count(DISTINCT PART_NUMBER) AS n
        FROM part_reference
        GROUP BY NIIN
    )
    SELECT CASE WHEN n = 1 THEN '1'
                WHEN n = 2 THEN '2'
                WHEN n BETWEEN 3 AND 5  THEN '3-5'
                WHEN n BETWEEN 6 AND 10 THEN '6-10'
                ELSE '11+' END AS bucket,
           count(*)  AS niins,
           sum(n)    AS part_numbers
    FROM per_niin
    GROUP BY bucket
    ORDER BY min(n)                                     -- order buckets by their lowest member, not alphabetically
""").fetchall()                                         # distribution of part numbers per item

print(f"{'part nos':<10} {'NIINs':>10} {'total PNs':>12}")   # column header
for bucket, niins, pns in pn:                           # one line per bucket
    print(f"{bucket:<10} {niins:>10,} {pns:>12,}")      # a NIIN with many part numbers is a SAME_AS cluster

ambig = con.execute("""
    SELECT count(*) FROM (                              -- the reverse case: one part number against several items
        SELECT PART_NUMBER
        FROM part_reference
        WHERE PART_NUMBER IS NOT NULL
        GROUP BY PART_NUMBER
        HAVING count(DISTINCT NIIN) > 1
    )
""").fetchone()[0]                                      # these are the genuinely ambiguous matches
print(f"\npart numbers mapping to more than one NIIN: {ambig:,}")        # the hard cases for any matcher
print("Those are the rows where naive part-number matching produces wrong answers.")  # says plainly why the figure matters


header("4. CODE DICTIONARY FORMAT")

print("sample of ref_codes, to work out how to join it:")              # we do not yet know how CODE is formatted
for code, lit, desc in con.execute("""
    SELECT CODE, LITERAL, DESCRIPTION
    FROM ref_codes
    WHERE CODE IS NOT NULL
    LIMIT 15
""").fetchall():                                        # a small sample is enough to see the convention
    d = (desc[:70] if desc else desc)                   # truncate long descriptions so lines stay readable
    print(f"    {str(code):<22} | {str(lit)[:28]:<28} | {d}")          # three columns: code, short literal, description