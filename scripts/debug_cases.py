"""
Dumps full detail for the populations still failing, so the cause can be read
off the data rather than guessed from aggregate counts.

For each case it prints what the harness selected, what the resolver returned,
every reference-number row behind that part number, and every supersession
row for the resolved item - which together cover each remaining hypothesis.
"""

import sys                                              # to import the tool module
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # to read the tables behind each case
import mro_mcp_server as tools                          # the resolver under inspection

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: inspection only

# The three populations still failing, with the exact queries the harness uses,
# so the cases examined here are the same cases that failed there.
QUERIES = {
    "superseded_in_scope": """
        SELECT any_value(n.pn_raw) AS pn
        FROM edge_superseded e
        JOIN part_number_identity n ON e.niin_from = n.NIIN
        SEMI JOIN part_master m ON e.niin_to = m.NIIN
        ANTI JOIN edge_superseded e2 ON e.niin_to = e2.niin_from
        ANTI JOIN flag_not_procurable f ON e.niin_to = f.NIIN
        GROUP BY n.pn_norm
        HAVING count(DISTINCT n.NIIN) = 1
        ORDER BY hash(any_value(n.pn_norm))
        LIMIT 5
    """,
    "superseded_out_of_scope": """
        SELECT any_value(n.pn_raw) AS pn
        FROM edge_superseded e
        JOIN part_number_identity n ON e.niin_from = n.NIIN
        ANTI JOIN part_master m ON e.niin_to = m.NIIN
        ANTI JOIN edge_superseded e2 ON e.niin_to = e2.niin_from
        GROUP BY n.pn_norm
        HAVING count(DISTINCT n.NIIN) = 1
        ORDER BY hash(any_value(n.pn_norm))
        LIMIT 5
    """,
    "duplicate": """
        SELECT any_value(n.pn_raw) AS pn
        FROM edge_same_as e
        JOIN part_number_identity n ON e.shared_pn = n.pn_norm
        WHERE e.confidence_tier = 'same_cage'
        GROUP BY n.pn_norm
        HAVING count(DISTINCT n.NIIN) > 1
        ORDER BY hash(any_value(n.pn_norm))
        LIMIT 5
    """,
}

for label, sql in QUERIES.items():                      # one block per failing population
    print("=" * 86)                                     # top rule
    print(f"POPULATION: {label}")                       # which population these cases came from
    print("=" * 86)                                     # bottom rule

    for (pn_raw,) in con.execute(sql).fetchall():       # the same five cases the harness ran
        pn_norm = tools.normalise(pn_raw)               # normalisation is where several hypotheses live
        print(f"\n  raw: {pn_raw!r}   normalised: {pn_norm!r}   "
              f"(digits_only={pn_norm.isdigit()}, len={len(pn_norm)})")   # tests the short-numeric guard directly

        res = tools.resolve_part_number(pn_raw)         # what the resolver actually concluded
        print(f"  resolver status: {res['status']}   "
              f"identifying={len(res.get('identifying_matches') or [])}  "
              f"historical={len(res.get('historical_matches') or [])}  "
              f"weak={len(res.get('weak_matches') or [])}")               # the counts that drive routing

        refs = con.execute("""
            SELECT NIIN, RNCC, RNVC, CAGE_CODE
            FROM part_number_norm
            WHERE pn_norm = ?
            ORDER BY NIIN
        """, [pn_norm]).fetchall()                      # every reference row behind this number
        print(f"  reference rows ({len(refs)}):")       # how many items the number touches at all
        for niin, rncc, rnvc, cage in refs[:8]:         # cap the printout; eight is enough to see the pattern
            ident = rnvc == "2" and rncc in ("3", "5", "2", "1", "8")     # the identity rule, recomputed here
            print(f"      {niin}  RNCC={rncc}  RNVC={rnvc}  CAGE={cage}  identifying={ident}")

        resolved = (res.get("identifying_matches") or res.get("historical_matches") or [{}])[0].get("NIIN")
        if resolved:                                    # only meaningful when something resolved
            sup = con.execute("""
                SELECT niin_to, effective_date, status_code
                FROM edge_superseded
                WHERE niin_from = ?
                ORDER BY effective_date DESC
            """, [resolved]).fetchall()                 # ALL rows, since the walker takes the latest-dated one
            print(f"  supersession rows for {resolved} ({len(sup)}):")    # more than one row is the key hypothesis
            for niin_to, eff, st in sup:                # list each candidate replacement
                in_scope = con.execute("SELECT 1 FROM part_master WHERE NIIN = ?", [niin_to]).fetchone()
                onward = con.execute("SELECT 1 FROM edge_superseded WHERE niin_from = ?", [niin_to]).fetchone()
                print(f"      -> {niin_to}  eff={eff}  status={st}  "
                      f"in_scope={bool(in_scope)}  has_further_replacement={bool(onward)}")

            walked = tools.walk_supersession(resolved)  # what the walker actually does, for comparison
            print(f"  walker result: {walked['hops']} hops -> {walked['current_item']}  "
                  f"terminates_live={walked['terminates_live']}")         # the mismatch, if there is one
    print()                                             # spacing between populations