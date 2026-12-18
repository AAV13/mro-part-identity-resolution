"""
Finds the dictionary prefix used for the criticality code, so part_flags
can be joined to ref_codes. The layout PDF calls the field
CRITL_CD_FIIG_3843, but the P_HELP dictionary uses its own short prefixes,
so the convention has to be discovered rather than assumed.
"""

import duckdb                                           # queries the working database built earlier

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: this script only inspects

print("codes mentioning CRIT or FIIG:")                 # first guess at the prefix, based on the layout field name
hits = con.execute("""
    SELECT DISTINCT CODE, LITERAL
    FROM ref_codes
    WHERE CODE ILIKE '%CRIT%' OR CODE ILIKE '%FIIG%'
    ORDER BY CODE
    LIMIT 40
""").fetchall()                                         # ILIKE is case-insensitive, so casing in the dictionary does not matter
for code, lit in hits:                                  # print each match with its short literal for context
    print(f"  {code:<24} {lit}")                        # fixed width so the codes line up

if not hits:                                            # if the guess was wrong, fall back to surveying the whole convention
    print("  none found")                               # say so explicitly rather than printing nothing

print()                                                 # spacing before the second block
print("distinct prefixes in ref_codes (text before the colon):")        # reveals how the dictionary names its fields
prefixes = con.execute("""
    SELECT split_part(CODE, ':', 1) AS prefix,          -- everything left of the colon is the field name
           count(*)                 AS n                -- how many values that field has
    FROM ref_codes
    WHERE CODE LIKE '%:%'                               -- only rows that follow the FIELD:VALUE convention
    GROUP BY prefix
    HAVING count(*) BETWEEN 5 AND 40                    -- criticality has ~10 values, so this band narrows the list usefully
    ORDER BY prefix
""").fetchall()                                         # scanning prefixes is more reliable than guessing the field name
for prefix, n in prefixes:                              # one line per candidate field
    print(f"  {prefix:<24} {n:>4} values")              # the value count helps spot the one with ~10