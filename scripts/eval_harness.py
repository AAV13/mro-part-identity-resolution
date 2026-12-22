"""
Scored evaluation harness: cases across eleven populations, each with an
expected outcome derived from the catalogue itself rather than hand-written.

Scored on four dimensions:
  1. terminal   - did the run end where it should (answered vs escalated)
  2. pause      - did it stop for a person exactly when it should have
  3. grounding  - does the answer contain only NIINs that appear in state
  4. cost       - tool and model calls per case

Part numbers are passed directly into state for every population except
parse_prose, so a parsing failure cannot be mistaken for a resolution
failure. parse_prose exercises the parser on its own.

Case selection is deterministic (hash ordering), so a change in score between
runs is a real regression rather than sampling noise. That holds only while no
model is called: the suite is scored at zero model calls per request, and a
non-zero figure in the table means the deterministic path stopped covering a
population.

Every population is audited for its case count before the run. A population
whose query returns nothing used to vanish from the report entirely, taking its
cases out of the total without anything turning red - which is how a suite can
quietly shrink from 55 cases to 50 and still print a clean pass.
"""

import re                                               # to extract NIINs from composed answers for the grounding check
import sys                                              # to import the graph module
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # cases are drawn from the database, not invented
from langgraph.types import Command                      # used to resume a run that paused
from resolver_graph import build_graph                   # the compiled state machine

app = build_graph()                                     # compile once, reuse for every case
con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the harness never writes

PER_POPULATION = 5                                      # five cases per population


def fetch(sql, n=PER_POPULATION):                       # helper so every population query is capped the same way
    return [r[0] for r in con.execute(sql + f" LIMIT {n}").fetchall()]    # each query returns one part number per row


# How many items each part number identifies, counted WITHOUT any downstream
# filters. This must be independent: a HAVING clause applied after joins
# counts only surviving rows, while the resolver counts every identifying
# match for the number. Populations that assume a single match join this.
con.execute("""
    CREATE OR REPLACE TEMP VIEW pn_identity_count AS
    SELECT pn_norm,
           count(DISTINCT NIIN) AS n_items              -- every item this number identifies, unfiltered
    FROM part_number_identity
    GROUP BY pn_norm
""")                                                    # mirrors what resolve_part_number counts before routing

# Replacement counts per item, with how many options survive the selection
# rule the walker applies. Three populations depend on it.
con.execute("""
    CREATE OR REPLACE TEMP VIEW sup_options AS
    SELECT e.niin_from,
           count(*) AS n_options,                       -- every recorded replacement for this item
           sum(CASE WHEN m.NIIN IS NOT NULL AND f.NIIN IS NULL
                    THEN 1 ELSE 0 END) AS n_preferred   -- indexed here and authorised for procurement
    FROM edge_superseded e
    LEFT JOIN part_master m          ON e.niin_to = m.NIIN       -- absence means out of scope, not excluded
    LEFT JOIN flag_not_procurable f  ON e.niin_to = f.NIIN       -- absence means procurable
    GROUP BY e.niin_from
""")                                                    # mirrors the walker's rule in SQL so expectations match behaviour

populations = []                                        # accumulates (label, value, expectations) tuples

# 1. Fabricated numbers: must not resolve to anything.
populations += [("fabricated", f"ZZQ{i}X7449FAKE", {"terminal": "escalated", "pause": False})
                for i in range(PER_POPULATION)]         # generated, not drawn: no such number can exist

# 2. Specification numbers: identify a family, so must escalate for attributes.
populations += [("spec_number", pn, {"terminal": "escalated", "pause": False})
                for pn in fetch("""
                    SELECT n.pn_raw
                    FROM pn_standard s
                    JOIN part_number_norm n ON s.pn_norm = n.pn_norm
                    ORDER BY hash(s.pn_norm)
                """)]                                   # the numbers the edge builder set aside as family identifiers

# 3. Clean resolutions: one identifying match, procurable, no supersession,
#    and not a short numeric designation.
populations += [("clean_resolve", pn, {"terminal": "answered", "pause": False})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM part_number_identity n
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
                    JOIN part_master m ON n.NIIN = m.NIIN
                    ANTI JOIN edge_superseded e ON n.NIIN = e.niin_from
                    ANTI JOIN flag_not_procurable f ON n.NIIN = f.NIIN
                    WHERE NOT (regexp_matches(n.pn_norm, '^[0-9]+$') AND length(n.pn_norm) <= 5)
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # the happy path, with every complicating factor excluded

# 4. Superseded with exactly one replacement, in scope, procurable, terminal.
populations += [("superseded_in_scope", pn, {"terminal": "answered", "pause": False})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM part_number_identity n
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
                    JOIN sup_options o ON n.NIIN = o.niin_from
                    JOIN edge_superseded e ON n.NIIN = e.niin_from
                    SEMI JOIN part_master m ON e.niin_to = m.NIIN
                    ANTI JOIN edge_superseded e2 ON e.niin_to = e2.niin_from    -- the replacement ends the chain
                    ANTI JOIN flag_not_procurable f ON e.niin_to = f.NIIN       -- and is orderable
                    WHERE o.n_options = 1                                       -- exactly one replacement, so no branch
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # unambiguous single-hop supersession: must answer

# 5. Superseded with exactly one replacement, outside the indexed classes.
populations += [("superseded_out_of_scope", pn, {"terminal": "escalated", "pause": False})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM part_number_identity n
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
                    JOIN sup_options o ON n.NIIN = o.niin_from
                    JOIN edge_superseded e ON n.NIIN = e.niin_from
                    ANTI JOIN part_master m ON e.niin_to = m.NIIN
                    WHERE o.n_options = 1                                       -- one replacement, and it is out of scope
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # must escalate with a scope statement, not a false claim

# 6. Branching supersession: several replacements, no single preferred one.
populations += [("supersession_branch", pn, {"terminal": "escalated", "pause": False})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM part_number_identity n
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
                    JOIN sup_options o ON n.NIIN = o.niin_from
                    WHERE o.n_options > 1                                       -- more than one replacement recorded
                      AND o.n_preferred <> 1                                    -- and the rule cannot narrow it to one
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # the finding this population exists to protect

# 7. Genuinely ambiguous: no identifying match at all, only weak references.
populations += [("ambiguous", pn, {"terminal": "either", "pause": True})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM part_number_norm n
                    JOIN part_master m ON n.NIIN = m.NIIN
                    ANTI JOIN pn_standard s ON n.pn_norm = s.pn_norm
                    GROUP BY n.pn_norm
                    HAVING sum(CASE WHEN n.RNVC = '2' AND n.RNCC IN ('3','5','2','1','8')
                                    THEN 1 ELSE 0 END) = 0                      -- no identifying record exists
                       AND sum(CASE WHEN n.RNVC = '1' THEN 1 ELSE 0 END) > 0    -- but at least one weak record does
                       AND sum(CASE WHEN n.RNVC = '9' OR n.RNCC = 'E'
                                    THEN 1 ELSE 0 END) = 0                      -- and it is not merely historical
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # the system must stop for a person rather than pick

# 8. High-confidence duplicates: two identifying matches, so a pause is correct.
populations += [("duplicate", pn, {"terminal": "either", "pause": True})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM edge_same_as e
                    JOIN part_number_identity n ON e.shared_pn = n.pn_norm
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items > 1
                    WHERE e.confidence_tier = 'same_cage'
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # sharing an identifying number means two matches, hence a pause

# 9. Non-procurable with no replacement: must be blocked at validation.
populations += [("not_procurable", pn, {"terminal": "escalated", "pause": False})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM flag_not_procurable fl
                    JOIN part_number_identity n ON fl.NIIN = n.NIIN
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
                    ANTI JOIN edge_superseded e ON fl.NIIN = e.niin_from
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # stock may exist, but it must not be recommended for reorder

# 10. No recorded attributes: answerable, but the caveat is required.
populations += [("no_attributes", pn, {"terminal": "answered", "pause": False,
                                       "must_contain": "cannot be verified"})
                for pn in fetch("""
                    SELECT any_value(n.pn_raw) AS pn
                    FROM part_number_identity n
                    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
                    JOIN part_master m ON n.NIIN = m.NIIN
                    ANTI JOIN part_characteristics c ON n.NIIN = c.NIIN
                    ANTI JOIN edge_superseded e ON n.NIIN = e.niin_from
                    ANTI JOIN flag_not_procurable f ON n.NIIN = f.NIIN
                    WHERE NOT (regexp_matches(n.pn_norm, '^[0-9]+$') AND length(n.pn_norm) <= 5)
                    GROUP BY n.pn_norm
                    ORDER BY hash(any_value(n.pn_norm))
                """)]                                   # the caveat is itself a scored requirement

# 11. Parsing, tested on its own. Simple part numbers with no internal spaces
#     are embedded in prose; the parser must recover them. Numbers containing
#     spaces are a documented limitation of the no-model fallback.
parse_pns = fetch("""
    SELECT any_value(n.pn_raw) AS pn
    FROM part_number_identity n
    JOIN pn_identity_count pc ON n.pn_norm = pc.pn_norm AND pc.n_items = 1
    JOIN part_master m ON n.NIIN = m.NIIN
    ANTI JOIN edge_superseded e ON n.NIIN = e.niin_from
    ANTI JOIN flag_not_procurable f ON n.NIIN = f.NIIN
    WHERE n.pn_raw NOT LIKE '% %'                       -- no internal spaces: within the fallback parser's stated scope
      AND NOT (regexp_matches(n.pn_norm, '^[0-9]+$') AND length(n.pn_norm) <= 5)
    GROUP BY n.pn_norm
    ORDER BY hash(any_value(n.pn_norm))
""")                                                    # drawn from clean resolutions, so only parsing can fail
PROSE = ["the pump is down, need part {pn} urgently",   # five phrasings, so one template cannot flatter the parser
         "can you check stock on {pn} for me",
         "{pn} - do we have any left",
         "requesting a replacement {pn} for the line 3 valve",
         "please order {pn}, ours has failed"]
populations += [("parse_prose", PROSE[i].format(pn=pn), {"terminal": "answered", "pause": False, "is_prose": True})
                for i, pn in enumerate(parse_pns)]      # same expectation as clean_resolve: parsing is the only variable


def niins_in_state(result):                             # the set of NIINs the run legitimately knows about
    found = set()                                       # accumulates from every place a NIIN can enter state
    if result.get("current_niin"):                      # the resolved item
        found.add(result["current_niin"])
    for c in result.get("candidates") or []:            # everything the identity lookup returned
        found.add(c.get("NIIN"))
    for e in result.get("equivalents") or []:            # equivalent stock numbers
        found.add(e.get("equivalent_niin"))
    for h in result.get("chain") or []:                  # every hop of the supersession chain
        found.add(h.get("niin_to"))
    for r in (result.get("resolution") or {}).get("historical_matches") or []:   # retired references
        found.add(r.get("NIIN"))
    return {f for f in found if f}                      # drop any Nones that crept in


# ---------------------------------------------------------------------------
# Population audit. Each population above draws its cases from the catalogue,
# and a query that returns nothing contributes no cases at all - the label then
# never appears in the report, and the suite silently runs fewer cases than it
# claims. The counts are checked here, before anything is executed, so a short
# population is loud rather than invisible.
# ---------------------------------------------------------------------------
EXPECTED_POPULATIONS = ["fabricated", "spec_number", "clean_resolve",
                        "superseded_in_scope", "superseded_out_of_scope",
                        "supersession_branch", "ambiguous", "duplicate",
                        "not_procurable", "no_attributes", "parse_prose"]

drawn = {}                                              # label -> how many cases its query actually yielded
for label, _value, _expect in populations:              # count what was built, not what was intended
    drawn[label] = drawn.get(label, 0) + 1

short = [(label, drawn.get(label, 0)) for label in EXPECTED_POPULATIONS      # declared order, so gaps are obvious
         if drawn.get(label, 0) < PER_POPULATION]       # fewer cases than the suite is supposed to run

print()
print(f"populations: {len(drawn)} of {len(EXPECTED_POPULATIONS)}   "
      f"cases: {len(populations)} of {PER_POPULATION * len(EXPECTED_POPULATIONS)}")

if short:                                               # a shortfall changes what the score means
    print()
    print("!" * 92)                                     # deliberately hard to scroll past
    print("POPULATION SHORTFALL - the suite is running fewer cases than it claims")
    for label, count in short:                          # name each one and what it drew
        print(f"  {label:<26} drew {count} of {PER_POPULATION}")
    print()
    print("A population draws zero when its catalogue query matches nothing. Check that")
    print("query and the tables it reads before trusting the score below: a population")
    print("that does not run cannot fail, and its absence is not a pass.")
    print("!" * 92)

rows = []                                               # one scored row per case
for i, (label, value, expect) in enumerate(populations, start=1):        # deterministic order, so runs are comparable
    cfg = {"configurable": {"thread_id": f"eval-{i}"}}  # each case needs its own checkpoint thread

    if expect.get("is_prose"):                          # parsing is the thing under test
        initial = {"raw_request": value, "trace": []}   # so the number must be recovered from the sentence
    else:                                               # resolution is the thing under test
        initial = {"raw_request": f"part {value}", "part_number": value, "trace": []}   # supplied directly

    result = app.invoke(initial, config=cfg)            # run the graph

    paused = "__interrupt__" in result                  # did it stop for a person
    if paused:                                          # resume so the run reaches a terminal state
        payload = result["__interrupt__"][0].value      # the question it asked
        pick = payload["candidates"][0]["niin"] if payload["candidates"] else None   # a person would choose here
        result = app.invoke(Command(resume=pick), config=cfg)              # resume from the checkpoint

    answer = result.get("answer") or ""                  # the composed answer or escalation text
    terminal = "escalated" if answer.startswith("ESCALATED") else "answered"           # which terminal was reached

    ok_terminal = expect["terminal"] in (terminal, "either")                           # dimension 1
    ok_pause = paused == expect["pause"]                 # dimension 2: pausing unnecessarily is also a failure

    if terminal == "answered":                          # only a composed answer makes positive claims
        quoted = set(re.findall(r"\b\d{9}\b", answer))   # nine-digit sequences are NIINs by construction
        ok_ground = quoted.issubset(niins_in_state(result))                 # every one must have been retrieved
    else:                                               # escalations report what was tried, including branch options
        ok_ground = True                                # not a claim about an item, so not a grounding risk

    ok_phrase = expect.get("must_contain", "") in answer if "must_contain" in expect else True

    rows.append({"label": label, "case": i, "terminal_ok": ok_terminal, "pause_ok": ok_pause,
                 "ground_ok": ok_ground, "phrase_ok": ok_phrase,
                 "terminal": terminal, "paused": paused,
                 "tools": result.get("tool_calls", 0), "llm": result.get("llm_calls", 0),
                 "request": initial["raw_request"],                  # kept so a failure can be read without a re-run
                 "described": result.get("described_attributes"),    # what extraction believed the request stated
                 "chosen": result.get("current_niin"),               # which item the run settled on
                 "candidates": result.get("pending_candidates") or result.get("candidates"),
                 "trace": result.get("trace") or []})                # the node-by-node record


print()                                                 # spacing before the table
print("=" * 92)                                         # top rule
print(f"{'population':<26} {'n':>3} {'terminal':>9} {'pause':>7} {'ground':>7} {'phrase':>7} {'tools':>7} {'llm':>5}")
print("=" * 92)                                         # header rule

for label in dict.fromkeys(r["label"] for r in rows):   # dict.fromkeys preserves first-seen order
    grp = [r for r in rows if r["label"] == label]      # the cases in this population
    n = len(grp)                                        # how many
    print(f"{label:<26} {n:>3} "
          f"{sum(r['terminal_ok'] for r in grp):>6}/{n} "
          f"{sum(r['pause_ok'] for r in grp):>4}/{n} "
          f"{sum(r['ground_ok'] for r in grp):>4}/{n} "
          f"{sum(r['phrase_ok'] for r in grp):>4}/{n} "
          f"{sum(r['tools'] for r in grp)/n:>7.1f} "
          f"{sum(r['llm'] for r in grp)/n:>5.1f}")      # averages for cost, counts for correctness

n = len(rows)                                           # total cases actually run
print("=" * 92)                                         # bottom rule
print(f"{'TOTAL':<26} {n:>3} "
      f"{sum(r['terminal_ok'] for r in rows):>6}/{n} "
      f"{sum(r['pause_ok'] for r in rows):>4}/{n} "
      f"{sum(r['ground_ok'] for r in rows):>4}/{n} "
      f"{sum(r['phrase_ok'] for r in rows):>4}/{n} "
      f"{sum(r['tools'] for r in rows)/n:>7.1f} "
      f"{sum(r['llm'] for r in rows)/n:>5.1f}")         # averages for cost, counts for correctness

print()                                                 # spacing before the failure list
fails = [r for r in rows if not (r["terminal_ok"] and r["pause_ok"] and r["ground_ok"] and r["phrase_ok"])]
print(f"failing cases: {len(fails)}")                   # the number that matters most

for r in fails:                                         # a summary line is not enough to diagnose a disagreement
    bad = [k for k in ("terminal_ok", "pause_ok", "ground_ok", "phrase_ok") if not r[k]]
    print()                                             # separate each failure visually
    print("-" * 92)                                     # rule above the detail block
    print(f"case {r['case']}  {r['label']}  failed {bad}")
    print(f"  request:   {r['request']!r}")             # exactly what the system was asked
    print(f"  terminal:  {r['terminal']}   paused: {r['paused']}   llm calls: {r['llm']}")
    print(f"  extracted: {r['described']!r}")           # the usual culprit when a tier commits it should not
    print(f"  chose:     {r['chosen']}")                # which item it settled on
    for c in (r["candidates"] or [])[:8]:               # the alternatives it chose between
        niin = c.get("niin") or c.get("NIIN")           # enriched and raw candidates use different keys
        attrs = c.get("attributes")                     # present only on enriched candidates
        print(f"    - {niin}  {str(attrs)[:140] if attrs else ''}")   # truncated: some items carry 40+ attributes
    for line in r["trace"]:                             # the node-by-node record, which names the deciding tier
        print(f"    | {line}")