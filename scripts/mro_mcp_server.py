"""
MCP server exposing the MRO catalogue as read-only tools.

Every tool is a lookup against data/mro.duckdb. None of them write, and
none of them reason - interpretation is the agent's job, which keeps the
identity rules in SQL where they can be tested.

get_part distinguishes three outcomes rather than two: an item fully indexed
by this system, an item that exists in the federal catalogue but sits outside
the three supply classes loaded here, and an item that does not exist at all.
Collapsing the middle case into "not found" would misreport a subsetting
decision as a data gap.

Run directly for stdio transport, or register with an MCP client.
"""

import re                                               # for part number normalisation, which must match the ingest rule exactly
import duckdb                                           # the catalogue store
from mcp.server.mcpserver import MCPServer              # official MCP Python SDK, v2 API

DB_PATH = "data/mro.duckdb"                             # relative to the project root, which the client config sets as cwd

mcp = MCPServer("mro-catalog")                          # the server name clients will display

INDEXED_CLASSES = "4820, 3110, 5331"                    # stated in responses so the scope boundary is explicit to callers


_CON = None                                             # module-level connection, opened once and reused


def _conn():                                            # lazy singleton, so importing the module costs nothing
    """Open the database once and keep it.

    Opening a DuckDB connection against a multi-gigabyte file is not free, and
    a single resolution makes dozens of queries - span matching alone tries up
    to twelve. Reopening per query dominated runtime at roughly 30 seconds a
    case. The connection is read-only and used sequentially, so sharing it is
    safe here.
    """
    global _CON                                         # the cached connection
    if _CON is None:                                    # first call in this process
        _CON = duckdb.connect(DB_PATH, read_only=True)  # read_only: nothing here ever writes
    return _CON                                         # every later call reuses it


def q(sql, params=None):                                # one helper for every query
    cur = _conn().execute(sql, params or [])            # parameterised throughout: no string interpolation
    cols = [d[0] for d in cur.description]              # column names, so rows can be returned as dicts
    return [dict(zip(cols, row)) for row in cur.fetchall()]   # list of dicts serialises cleanly

def normalise(pn: str) -> str:                          # must mirror build_edges.py exactly, or lookups will silently miss
    return re.sub(r"[^A-Za-z0-9]", "", pn).upper()      # strip punctuation and spaces, then uppercase


@mcp.tool()
def resolve_part_number(part_number: str) -> dict:
    """Resolve a manufacturer or supplier part number to catalogue items.

    Identity is judged by exactly the rule the edge builder uses: RNVC 2 for
    an item-identifying number, an approved RNCC category, and not a
    specification number. Keeping the two in step matters - a resolver that
    counts matches the edge builder rejects will disagree with its own
    equivalence graph.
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
               m.CANCELLED_NIIN,
               CASE WHEN n.RNVC = '2'
                     AND n.RNCC IN ('3','5','2','1','8')
                    THEN true ELSE false END AS is_identifying   -- the same rule part_number_identity applies
        FROM part_number_norm n
        JOIN part_master m ON n.NIIN = m.NIIN
        WHERE n.pn_norm = ?
    """, [pn])                                          # one row per item-number pairing, which may be several

    if not rows:                                        # no match at all is a distinct outcome from an ambiguous match
        return {"query": part_number, "normalised": pn,
                "status": "not_found",
                "note": "No indexed item carries this number. It may belong to another supply class, "
                        "be a supplier's internal number, or be mistyped."}

    is_spec = q("SELECT niin_count FROM pn_standard WHERE pn_norm = ?", [pn])   # is this a specification covering a family?
    if is_spec:                                         # a specification number is not an item identifier
        return {"query": part_number, "normalised": pn,
                "status": "specification_number",
                "items_covered": is_spec[0]["niin_count"],
                "note": "This number identifies a family of parts, not a single item. "
                        "Additional attributes are needed to narrow it."}

    short_numeric = pn.isdigit() and len(pn) <= 5       # bearing type designations such as 5207 or 6306
    if short_numeric:                                   # excluded by the edge builder, so excluded here too
        return {"query": part_number, "normalised": pn,
                "status": "specification_number",
                "items_covered": len({r["NIIN"] for r in rows}),
                "note": "Short numeric designations identify a bearing type, not a single item. "
                        "Additional attributes are needed to narrow it."}

    identifying = [r for r in rows if r["is_identifying"]]              # every identifying reference row
    historical = [r for r in rows if r["RNVC"] == "9" or r["RNCC"] == "E"]   # retired or replaced reference
    weak = [r for r in rows if not r["is_identifying"]
            and r["RNVC"] not in ("9",) and r["RNCC"] != "E"]           # neither identifying nor historical

    distinct_items = {r["NIIN"] for r in identifying}   # the count that matters: items, not reference rows

    if len(distinct_items) == 1:                        # one item, however many references point at it
        status = "resolved"                             # two CAGE codes on the same part is not ambiguity
    elif len(distinct_items) > 1:                       # the number genuinely identifies more than one item
        status = "multiple_matches"                     # only this warrants asking a person
    elif historical:                                    # only retired references carry this number
        status = "historical_only"                      # the caller is quoting a number no longer current
    else:                                               # everything that remains is insufficient to identify an item
        status = "ambiguous"                            # the agent must gather attributes or escalate                          # the agent must gather attributes or escalate

    return {"query": part_number, "normalised": pn, "status": status,
            "identifying_matches": identifying,         # kept separate so the caller need not re-derive the classification
            "historical_matches": historical,
            "weak_matches": weak}

@mcp.tool()
def get_part(niin: str) -> dict:
    """Return the master record and all recorded attributes for one item.

    Three possible statuses: 'found' (fully indexed), 'out_of_scope' (exists
    in the federal catalogue but outside the supply classes loaded here), or
    'not_found' (no such item).
    """
    master = q("""
        SELECT m.FSC, m.NIIN, m.INC, m.ITEM_NAME, m.END_ITEM_NAME, m.CANCELLED_NIIN,
               f.CRIT_CD, f.HMIC, f.LST_KWN_SOS
        FROM part_master m
        LEFT JOIN part_flags f ON m.NIIN = f.NIIN       -- flags are one row per item, so a LEFT JOIN cannot fan out
        WHERE m.NIIN = ?
    """, [niin])                                        # a single master row from the indexed subset, or none

    if not master:                                      # not in the subset: check the full catalogue before giving up
        outside = q("""
            SELECT FSC, NIIN, ITEM_NAME
            FROM part_master_full
            WHERE NIIN = ?
        """, [niin])                                    # the three-column index covering all 17M items

        if outside:                                     # the item is real, just not indexed in detail here
            return {"niin": niin,
                    "status": "out_of_scope",           # a scope statement, not a data gap
                    "master": outside[0],               # FSC and item name are still available and still useful
                    "attribute_count": 0,               # attributes were not loaded for this class
                    "attributes": [],
                    "procurable": None,                 # None, not False: unknown rather than denied
                    "note": f"Item exists in the federal catalogue under FSC {outside[0]['FSC']}, "
                            f"but this system indexes attributes and stock only for classes {INDEXED_CLASSES}."}

        return {"niin": niin, "status": "not_found"}    # genuinely absent from the catalogue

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
        ORDER BY confidence_tier                        -- same_cage sorts before cross_cage, which is the useful order
    """, [niin, niin, niin])                            # the CASE collapses the undirected edge into "the other end"

    for r in rows:                                      # enrich each match with its item name, so the caller can sanity-check it
        nm = q("SELECT ITEM_NAME, FSC FROM part_master_full WHERE NIIN = ?", [r["equivalent_niin"]])
        r["item_name"] = nm[0]["ITEM_NAME"] if nm else None      # the full index means this is almost always available now
        r["fsc"] = nm[0]["FSC"] if nm else None

    return {"niin": niin, "equivalent_count": len(rows), "equivalents": rows}


@mcp.tool()
def walk_supersession(niin: str, max_hops: int = 6) -> dict:
    """Follow replacement records from an item toward its current successor.

    Supersession in FLIS is one-to-many: an item can carry several recorded
    replacements, frequently with identical effective dates. Picking one and
    presenting it as the answer would be arbitrary, so where several exist
    this walks on only if exactly one is both indexed here and procurable.
    Otherwise it stops and returns the options for a person to choose from.
    """
    chain = []                                          # the hops actually followed, in order
    seen = {niin}                                       # guards against cycles in the cancellation data
    current = niin                                      # the item being resolved at this hop
    branch = None                                       # set when a hop has several replacements and no single preferred one

    for _ in range(max_hops):                           # a hard bound, so a malformed chain cannot loop forever
        options = q("""
            SELECT niin_to, replacement_fsc, effective_date, status_code
            FROM edge_superseded
            WHERE niin_from = ?
            ORDER BY effective_date DESC
        """, [current])                                 # every recorded replacement, not just the first

        if not options:                                 # no further replacement recorded: the end of the chain
            break

        for o in options:                               # annotate each option so selection is by stated criteria
            nm = q("SELECT ITEM_NAME, FSC FROM part_master_full WHERE NIIN = ?", [o["niin_to"]])
            o["item_name"] = nm[0]["ITEM_NAME"] if nm else None          # available for any item, in or out of scope
            o["in_scope"] = bool(q("SELECT 1 FROM part_master WHERE NIIN = ?", [o["niin_to"]]))
            o["procurable"] = not bool(q("SELECT 1 FROM flag_not_procurable WHERE NIIN = ?", [o["niin_to"]]))

        if len(options) == 1:                           # unambiguous: one recorded replacement
            step = options[0]                           # follow it
        else:                                           # several replacements: selection needs a stated rule
            preferred = [o for o in options if o["in_scope"] and o["procurable"]]   # indexed here and orderable
            if len(preferred) == 1:                     # exactly one option survives the rule
                step = preferred[0]                     # follow it, and say why it was chosen
                step["selection_note"] = (f"chosen from {len(options)} recorded replacements: the only one both "
                                          f"indexed in this system and authorised for procurement")
            else:                                       # zero or several survive: not ours to decide
                branch = {"from": current,              # the item whose replacement is undecided
                          "option_count": len(options),  # how many were recorded
                          "options": options}            # all of them, annotated, for a person to choose from
                break                                   # stop walking rather than pick arbitrarily

        if step["niin_to"] in seen:                     # a cycle, which does occur in real cancellation data
            step["note"] = "cycle detected, stopping"    # reported rather than silently truncated
            chain.append(step)
            break

        chain.append(step)                              # record the hop
        seen.add(step["niin_to"])                       # mark it visited
        current = step["niin_to"]                       # continue from the successor

    terminal_live = bool(chain) and not q(              # does the last item followed have further replacements?
        "SELECT 1 FROM edge_superseded WHERE niin_from = ?", [current]
    )

    return {"niin": niin,
            "hops": len(chain),
            "chain": chain,
            "current_item": current if chain else niin,         # the item the caller should act on, if one was settled
            "terminates_live": terminal_live if chain else True,  # False means the successor is itself discontinued
            "branch": branch,                           # None when the walk completed; populated when it could not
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


if __name__ == "__main__":                              # only runs when executed directly, not when imported by tests
    mcp.run(transport="stdio")                          # stdio transport, which is what desktop clients expect