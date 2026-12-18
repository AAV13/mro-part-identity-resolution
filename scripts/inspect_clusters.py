"""
Inspects the highest-degree nodes in the SAME_AS graph, to confirm they are
genuine duplicate families rather than specification numbers that slipped
under the frequency threshold.
"""

import duckdb                                           # queries the working database

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: inspection only

print("highest-degree items in the SAME_AS graph:")     # the suspicious tail from the distribution
rows = con.execute("""
    WITH degree AS (                                    -- count partners for each item, both directions
        SELECT niin_a AS niin, shared_pn FROM edge_same_as
        UNION ALL
        SELECT niin_b, shared_pn FROM edge_same_as
    )
    SELECT niin,
           count(*)                        AS partners,  -- how many other items it is linked to
           count(DISTINCT shared_pn)       AS via_pns,   -- through how many distinct numbers
           max(shared_pn)                  AS example_pn -- one example number, to eyeball its form
    FROM degree
    GROUP BY niin
    ORDER BY partners DESC
    LIMIT 20
""").fetchall()                                         # the twenty worst offenders are enough to judge

for niin, partners, via, pn in rows:                    # one line per item
    name = con.execute("""
        SELECT ITEM_NAME, FSC FROM part_master WHERE NIIN = ?
    """, [niin]).fetchone()                             # parameterised lookup of the item's name and class
    print(f"  {niin}  {partners:>4} partners via {via:>3} numbers  [{pn}]  {name[1]} {name[0]}")  # all context on one line

print()                                                 # spacing before the second block
print("the numbers driving the largest clusters:")      # a number linking many items is the thing to judge
for pn, n in con.execute("""
    SELECT shared_pn, count(*) AS n
    FROM edge_same_as
    GROUP BY shared_pn
    ORDER BY n DESC
    LIMIT 15
""").fetchall():                                        # ranked by how many pairs each number produces
    freq = con.execute("""
        SELECT niin_count FROM pn_frequency WHERE pn_norm = ?
    """, [pn]).fetchone()[0]                            # its true frequency, to see how close to the threshold it sits
    print(f"  {pn:<28} {n:>6} pairs   ({freq} items carry it)")   # a number just under 50 items is a threshold problem