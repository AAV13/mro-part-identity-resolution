"""Confirms find_equivalents returns edges for an item known to have one."""

import sys                                              # to import the tool module
sys.path.insert(0, "scripts")                           # same path convention as the other scripts
import duckdb                                           # to pick an item that definitely has an edge
import mro_mcp_server as tools                          # the tool under test

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: inspection only
row = con.execute("""
    SELECT niin_a FROM edge_same_as
    WHERE confidence_tier = 'same_cage'                 -- the high-confidence tier the composer reports as fact
    LIMIT 1
""").fetchone()                                         # one item guaranteed to have at least one equivalent

if not row:                                             # guards against an empty edge table
    print("no same_cage edges exist - nothing to test")
    raise SystemExit                                    # exit cleanly rather than crashing on a None subscript

niin = row[0]                                           # the item under test
print(f"testing find_equivalents on {niin}")            # echo which item, so the result is interpretable
result = tools.find_equivalents(niin)                   # the call under test
print(f"  equivalent_count: {result['equivalent_count']}")       # should be 1 or more
for e in result["equivalents"]:                         # list whatever came back
    print(f"  -> {e['equivalent_niin']}  {e['confidence_tier']}  via {e['shared_pn']}  {e['item_name']}")