"""
Decodes the coded fields the project depends on, by joining observed code
values against the P_HELP dictionary. Shows each value's frequency beside
its official meaning, so the SAME_AS and alternate rules can be written
against documented semantics rather than guesses.
"""

import duckdb                                           # queries run against the already-built working database

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: this script only inspects


def decode(title, table, column, field):                # one helper covers every coded field
    print()                                             # blank line before each section
    print("=" * 78)                                     # top rule
    print(f"{title}  ({table}.{column})")                # title plus the source of the values
    print("=" * 78)                                     # bottom rule
    rows = con.execute(f"""
        SELECT t.{column}                       AS code,
               count(*)                         AS n,
               max(h.LITERAL)                   AS literal,
               max(h.DESCRIPTION)               AS description
        FROM {table} t
        LEFT JOIN ref_codes h
               ON h.CODE = '{field}:' || t.{column}      -- the dictionary key is FIELD:VALUE, e.g. RNCC:3
        WHERE t.{column} IS NOT NULL
        GROUP BY t.{column}
        ORDER BY n DESC
    """).fetchall()                                     # LEFT JOIN so an undocumented value still shows with its count
    for code, n, lit, desc in rows:                     # one block per observed value
        print(f"\n  {code}   ({n:,} rows)")             # the value and how often it occurs in your subset
        print(f"    {lit}")                             # the short literal from the dictionary
        if desc:                                        # descriptions are long, so wrap them manually
            text = " ".join(desc.split())               # collapse whitespace so the wrap is predictable
            for i in range(0, min(len(text), 320), 110):        # cap at 320 chars; the full text is in the table if needed
                print(f"      {text[i:i+110]}")         # fixed-width continuation lines, indented under the literal


decode("REFERENCE NUMBER CATEGORY CODE", "part_reference", "RNCC", "RNCC")   # decides which part numbers are true identifiers
decode("REFERENCE NUMBER VARIATION CODE", "part_reference", "RNVC", "RNVC")  # distinguishes exact matches from variants
decode("ITEM STANDARDIZATION CODE", "part_standardization", "ISC", "ISC")    # the relationship type on alternate edges
decode("CRITICALITY CODE", "part_flags", "CRIT_CD", "CRITL_CD")              # the criticality label; field name may differ, see note