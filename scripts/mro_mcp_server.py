"""
MCP server exposing the MRO catalogue as read-only tools.

Every tool is a lookup against data/mro.duckdb. None of them write, and
none of them reason - interpretation is the agent's job, which keeps the
identity rules in SQL where they can be tested.

Run directly for stdio transport, or register with a client such as
Claude Desktop using the config in the project README.
"""

import re                                               # for part number normalisation, which must match the ingest rule exactly
import duckdb                                           # the catalogue store
from mcp.server.mcpserver import MCPServer                   # official MCP Python SDK

DB_PATH = "data/mro.duckdb"                             # relative to the project root, which the client config sets as cwd

mcp = MCPServer("mro-catalog")                              # the server name clients will display


def q(sql, params=None):                                # one helper for every query, so connection handling lives in one place
    con = duckdb.connect(DB_PATH, read_only=True)       # a fresh read-only connection per call keeps tools independent
    try:                                                # ensure the connection closes even if the query raises
        cur = con.execute(sql, params or [])            # parameterised throughout: no string interpolation of user input
        cols = [d[0] for d in cur.description]          # column names, so rows can be returned as dicts
        return [dict(zip(cols, row)) for row in cur.fetchall()]   # list of dicts is what the MCP layer serialises cleanly
    finally:                                            # runs whether or not the query succeeded
        con.close()                                     # release the file handle


def normalise(pn: str) -> str:                          # must mirror build_edges.py exactly, or lookups will silently miss
    return re.sub(r"[^A-Za-z0-9]", "", pn).upper()      # strip punctuation and spaces, then uppercase


@mcp.tool()
def resolve_part_number(part_number: str) -> dict:
    """Resolve a manufacturer or supplier part number to catalogue items.

    Returns every item the number appears against, with the reference codes
    that say whether the number actually identifies an item, is historical,
    or cannot identify it without more information.
    """
    pn = normalise(part_number)                         # normalise before lookup, as the stored column is normalised
    rows = q("""
        SELECT n.NIIN,
               n.pn_raw,
               n.CAGE_CODE,
               n.RNCC,
               n.RNVC,
               m.FSC,
               m.ITEM_NAME,
               m.CANCELLED_NIIN
        FROM part_number_norm n
        JOIN part_master m ON n.NIIN = m.NIIN
        WHERE n.pn_norm = ?
    """, [pn])                                          # one row per item-number pairing, which may be several

    if not rows:                                        # no match at all is a distinct outcome from an ambiguous match
        return {"query": part_number, "normalised": pn,
                "status": "not_found",
                "note": "No catalogue item carries this number. It may be a supplier's internal number, or mistyped."}

    is_spec = q("SELECT niin_count FROM pn_standard WHERE pn_norm = ?", [pn])   # is this a specification covering a family?
    if is_spec:                                         # a specification number is not an item identifier
        return {"query": part_number, "normalised": pn,
                "status": "specification_number",
                "items_covered": is_spec[0]["niin_count"],
                "note": "This number identifies a family of parts, not a single item. Additional attributes are needed."}

    identifying = [r for r in rows if r["RNVC"] == "2"]          # RNVC 2: the number identifies the item
    historical = [r for r in rows if r["RNVC"] == "9" or r["RNCC"] == "E"]   # retired or replaced reference
    weak = [r for r in rows if r["RNVC"] == "1"]                 # cannot identify without additional information

    if len(identifying) == 1:                           # the clean case: exactly one item is identified
        status = "resolved"                             # downstream can proceed without escalation
    elif len(identifying) > 1:                          # the same identifying number against several items
        status = "multiple_matches"                     # genuine duplication or a designation that escaped the guards
    elif historical and not identifying:                # only retired references carry this number
        status = "historical_only"                      # the caller is quoting a number that is no longer current
    else:                                               # everything that remains is insufficient to identify an item
        status = "ambiguous"                            # the agent must gather attributes or escalate

    return {"query": part_number, "normalised": pn, "status": status,
            "identifying_matches": identifying,         # kept separate so the caller need not re-derive the classification
            "historical_matches": historical,
            "weak_matches": weak}


@mcp.tool()
def get_part(niin: str) -> dict:
    """Return the master record and all recorded attributes for one item."""
    master = q("""
        SELECT m.FSC, m.NIIN, m.INC, m.ITEM_NAME, m.END_ITEM_NAME, m.CANCELLED_NIIN,
               f.CRIT_CD, f.HMIC, f.LST_KWN_SOS
        FROM part_master m
        LEFT JOIN part_flags f ON m.NIIN = f.NIIN       -- flags are one row per item, so a LEFT JOIN cannot fan out
        WHERE m.NIIN = ?
    """, [niin])                                        # a single master row, or none

    if not master:                                      # an unknown NIIN is a caller error worth naming explicitly
        return {"niin": niin, "status": "not_found"}

    attrs = q("""
        SELECT REQUIREMENTS_STATEMENT AS attribute,
               CLEAR_TEXT_REPLY       AS value
        FROM part_characteristics
        WHERE NIIN = ?
        ORDER BY REQUIREMENTS_STATEMENT
    """, [niin])                                        # the decoded attribute-value pairs for this item

    blocked = q("SELECT ISC FROM flag_not_procurable WHERE NIIN = ?", [niin])   # item-reduced out of procurement?

    return {"niin": niin, "status": "found",
            "master": master[0],
            "attribute_count": len(attrs),              # stated up front, since zero attributes changes what can be verified
            "attributes": attrs,
            "procurable": not bool(blocked)}            # a plain boolean so callers need not interpret the ISC code


@mcp.tool()
def find_equivalents(niin: str) -> dict:
    """Find other catalogue items recorded as the same physical part.

    Edges are tiered by whether the shared part number belongs to the same
    owning organisation; cross-organisation matches are weaker evidence.
    """
    rows = q("""
        SELECT CASE WHEN niin_a = ? THEN niin_b ELSE niin_a END AS equivalent_niin,
               shared_pn,
               confidence_tier
        FROM edge_same_as
        WHERE niin_a = ? OR niin_b = ?
        ORDER BY confidence_tier                        -- same_cage sorts before cross_cage alphabetically, which is the useful order
    """, [niin, niin, niin])                            # the CASE collapses the undirected edge into "the other end"

    for r in rows:                                      # enrich each match with its item name, so the caller can sanity-check it
        nm = q("SELECT ITEM_NAME, FSC FROM part_master WHERE NIIN = ?", [r["equivalent_niin"]])
        r["item_name"] = nm[0]["ITEM_NAME"] if nm else None      # None rather than a guess when the item is outside the subset
        r["fsc"] = nm[0]["FSC"] if nm else None

    return {"niin": niin, "equivalent_count": len(rows), "equivalents": rows}


@mcp.tool()
def walk_supersession(niin: str, max_hops: int = 6) -> dict:
    """Follow the replacement chain from an item to its current successor.

    Chains can run several hops and can terminate on another cancelled item,
    which is reported rather than hidden.
    """
    chain = []                                          # accumulates each hop in order
    seen = {niin}                                       # guards against cycles in the cancellation data
    current = niin                                      # the item being resolved at this hop

    for _ in range(max_hops):                           # a hard bound, so a malformed chain cannot loop forever
        nxt = q("""
            SELECT niin_to, replacement_fsc, effective_date, status_code
            FROM edge_superseded
            WHERE niin_from = ?
            ORDER BY effective_date DESC                -- most recent decision wins where several exist
            LIMIT 1
        """, [current])                                 # one hop at a time, so each step is inspectable

        if not nxt:                                     # no further replacement recorded: this is the end of the chain
            break

        step = nxt[0]                                   # the single row returned
        if step["niin_to"] in seen:                     # a cycle, which does occur in real cancellation data
            step["note"] = "cycle detected, stopping"    # reported rather than silently truncated
            chain.append(step)
            break

        nm = q("SELECT ITEM_NAME FROM part_master WHERE NIIN = ?", [step["niin_to"]])
        step["item_name"] = nm[0]["ITEM_NAME"] if nm else None   # the successor may sit outside the three target classes
        chain.append(step)                              # record the hop
        seen.add(step["niin_to"])                       # mark it visited
        current = step["niin_to"]                       # continue from the successor

    terminal_live = bool(chain) and not q(              # is the last item in the chain itself cancelled?
        "SELECT 1 FROM edge_superseded WHERE niin_from = ?", [current]
    )

    return {"niin": niin,
            "hops": len(chain),
            "chain": chain,
            "current_item": current if chain else niin,         # the answer the caller actually wants
            "terminates_live": terminal_live if chain else True,  # False means the successor is itself discontinued
            "truncated": len(chain) == max_hops}        # flags that the chain may continue beyond the hop limit


@mcp.tool()
def check_stock(niin: str) -> dict:
    """Return simulated inventory for an item across all plants.

    Inventory in this system is generated, not real. It is returned only to
    exercise the resolution workflow end to end.
    """
    rows = q("""
        SELECT i.plant_code, p.plant_name, i.qty_on_hand,
               i.reorder_point, i.lead_time_days, i.bin
        FROM sim_inventory i
        JOIN sim_plant p ON i.plant_code = p.plant_code
        WHERE i.NIIN = ?
        ORDER BY i.qty_on_hand DESC                     -- sites with stock first, since that is what the caller needs
    """, [niin])                                        # may be empty if the item is not stocked anywhere

    total = sum(r["qty_on_hand"] for r in rows)         # total across sites, computed here rather than by the model
    return {"niin": niin,
            "data_source": "SIMULATED",                 # stated in every response, so provenance travels with the data
            "stocked_at_plants": len(rows),
            "total_on_hand": total,
            "lines": rows}


@mcp.tool()
def search_parts(text: str, limit: int = 20) -> dict:
    """Keyword search over item names. A deliberately simple baseline.

    Hybrid retrieval replaces this later; keeping a plain lexical baseline
    makes the improvement measurable rather than assumed.
    """
    rows = q("""
        SELECT NIIN, FSC, ITEM_NAME
        FROM part_master
        WHERE ITEM_NAME ILIKE ?
        LIMIT ?
    """, [f"%{text.upper()}%", limit])                  # ILIKE for case-insensitivity; item names are stored uppercase
    return {"query": text, "match_count": len(rows), "matches": rows,
            "note": "Lexical baseline only. Fails on classes where item names are not distinctive."}


if __name__ == "__main__":                           # only runs when executed directly, not when imported by tests
    mcp.run(transport="stdio")                       # stdio transport, which is what desktop clients expect