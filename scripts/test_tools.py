"""Direct calls against the MCP tool functions, bypassing the protocol layer.

Verifies the SQL and the classification logic before any client is involved,
so a failure here is unambiguously in the tools rather than the transport.
"""

import sys                                              # to put the src directory on the import path
sys.path.insert(0, "src")                               # so the server module can be imported without installing it

import mro_mcp_server as s                              # the module under test; importing it does not start the server

pn = s.q("""
    SELECT pn_raw FROM part_number_norm
    WHERE RNVC = '2' LIMIT 1
""")[0]["pn_raw"]                                       # pick a real identifying part number from the data itself
print(f"resolve_part_number({pn!r}):")                  # !r shows the quotes, making whitespace in the value visible
print(" ", s.resolve_part_number(pn)["status"])         # just the status; the full dict is large

niin = s.q("SELECT niin_from FROM edge_superseded LIMIT 1")[0]["niin_from"]   # a real item that has been superseded
print(f"\nwalk_supersession({niin!r}):")                # newline separates the two checks
w = s.walk_supersession(niin)                           # run the chain walk
print(f"  hops={w['hops']} current={w['current_item']} live={w['terminates_live']}")   # the three values that matter

print(f"\nget_part({niin!r}): attribute_count =", s.get_part(niin)["attribute_count"])  # confirms the characteristics join
print(f"check_stock({niin!r}):", s.check_stock(niin)["total_on_hand"], "on hand")       # confirms the sim layer is wired in
print("\nsearch_parts('VALVE,CHECK'):", s.search_parts("VALVE,CHECK")["match_count"], "matches")  # lexical baseline