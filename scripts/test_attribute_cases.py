"""
Tests the one task the model is responsible for: choosing between candidate
items on the basis of attributes a requester stated.

Cases are constructed from the catalogue rather than invented. A case exists
where a part number identifies two or more items AND those items record
different values for the same attribute. The request names one of those
values, so the correct answer is known from the data.

Two things are measured, and the second matters more than the first:
  - overall correct / paused / wrong
  - the same breakdown PER RESOLUTION TIER

A tier that resolves many cases correctly is not necessarily safe. A tier
that produces wrong answers is converting honest pauses into confident
errors, which is strictly worse than not having it. Only the per-tier
breakdown distinguishes the two.

Scoring reads disambiguation_choice, not current_niin: enrichment may walk a
supersession chain after the choice is made, and the decision should be
judged on its own terms.
"""

import sys                                              # to import the graph module
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # cases are derived from recorded characteristics
from langgraph.types import Command                      # used to resume if the run pauses
from resolver_graph import build_graph                   # the compiled state machine

app = build_graph()                                     # compile once, reuse across cases
con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the driver never writes

N_CASES = 50                                            # six cases cannot support a rate; fifty can support a rough one

# Attributes a requester might plausibly state, and that the parse prompt is
# written to extract. Keeping these two lists aligned matters: a case built on
# an attribute the prompt never asks about tests nothing.
USABLE_ATTRS = ("MATERIAL", "CONNECTION TYPE", "VALVE OPERATION METHOD",
                "MEDIA FOR WHICH DESIGNED", "BORE SHAPE", "LOAD DIRECTION",
                "STYLE DESIGNATOR", "THREAD SERIES DESIGNATOR")

attr_list = ", ".join(f"'{a}'" for a in USABLE_ATTRS)   # SQL IN-list for the filter below

cases = con.execute(f"""
    WITH multi AS (                                     -- part numbers that identify more than one item
        SELECT pn_norm, NIIN, any_value(pn_raw) OVER (PARTITION BY pn_norm) AS pn_raw
        FROM part_number_identity
        QUALIFY count(DISTINCT NIIN) OVER (PARTITION BY pn_norm) > 1
    ),
    attrs AS (                                          -- every recorded attribute for those items
        SELECT m.pn_norm, m.pn_raw, m.NIIN,
               c.REQUIREMENTS_STATEMENT AS stmt,
               c.CLEAR_TEXT_REPLY       AS val
        FROM multi m
        JOIN part_characteristics c ON m.NIIN = c.NIIN
        WHERE c.REQUIREMENTS_STATEMENT IN ({attr_list})  -- only attributes the parse prompt asks for
          AND length(c.CLEAR_TEXT_REPLY) BETWEEN 3 AND 24  -- short enough to drop into a sentence naturally
          AND c.CLEAR_TEXT_REPLY NOT LIKE '%,%'          -- commas make the generated request read badly
    ),
    discriminating AS (                                 -- attributes on which the candidates genuinely differ
        SELECT pn_norm, stmt
        FROM attrs
        GROUP BY pn_norm, stmt
        HAVING count(DISTINCT NIIN) > 1                 -- at least two items carry this attribute
           AND count(DISTINCT val) = count(DISTINCT NIIN)   -- and each records a different value, so it separates them
    )
    SELECT a.pn_raw,                                    -- the number the requester quotes
           a.NIIN  AS target_niin,                      -- the item whose value the request names: the ground truth
           a.stmt,                                      -- which attribute distinguishes them
           a.val                                        -- the value that identifies the target
    FROM attrs a
    JOIN discriminating d ON a.pn_norm = d.pn_norm AND a.stmt = d.stmt
    QUALIFY row_number() OVER (PARTITION BY a.pn_norm ORDER BY hash(a.NIIN)) = 1   -- one case per part number
    ORDER BY hash(a.pn_norm)
    LIMIT {N_CASES}
""").fetchall()                                         # each row is a fully grounded test case

if not cases:                                           # the data may not support this test at all
    print("No discriminating attribute cases found. The competing items in this")
    print("subset do not record differing values for any request-friendly attribute.")
    raise SystemExit                                    # exit cleanly rather than running an empty loop

print(f"{len(cases)} attribute-discriminating cases\n")  # how many the data yielded

right = 0                                               # picked the ground-truth item
paused = 0                                              # declined and deferred to a person
wrong = 0                                               # picked a different item
by_tier = {}                                            # tier name -> {correct, wrong, paused}
failures = []                                           # full detail on wrong cases, printed at the end


def tier_of(trace):                                     # reads the resolution mechanism back off the trace
    for step in trace:                                  # scan the recorded control flow
        if "-> not_found" in step or "-> specification_number" in step:
            return "parse_or_lookup_failed"             # never reached disambiguate, so not a disambiguation outcome
        if "resolved deterministically by" in step:
            return "tier0_value"                        # a stated value matched a single recorded value
        if "model selected" in step:
            return "tier2_model"                        # the model committed to a choice
        if "human chose" in step:
            return "escalated"                          # deferred to a person
    return "unknown"                                    # no disambiguate step ran at all

for i, (pn, target, stmt, val) in enumerate(cases, start=1):         # one run per case
    clean = " ".join(val.lower().split())               # FLIS pads composite values with double spaces
    request = f"need part {pn}, the {clean} one, for the line 3 overhaul"        # value appears verbatim, as grounding requires

    cfg = {"configurable": {"thread_id": f"attr-{i}"}}  # each run needs its own checkpoint thread
    result = app.invoke({"raw_request": request, "trace": []}, config=cfg)        # parse must extract the attribute

    was_paused = "__interrupt__" in result              # did it decline to choose
    if was_paused:                                      # resume so the run terminates
        payload = result["__interrupt__"][0].value      # the question it asked
        pick = payload["candidates"][0]["niin"] if payload["candidates"] else None
        result = app.invoke(Command(resume=pick), config=cfg)        # a person would choose here

    chosen = result.get("disambiguation_choice")        # what settled the case, before enrichment moved on
    trace = result.get("trace", [])                     # the control flow for this run
    tier = tier_of(trace)                               # which mechanism produced the outcome

    if was_paused:                                      # deferring is conservative, not incorrect
        paused += 1
        verdict, bucket = "PAUSED", "paused"
    elif chosen == target:                              # picked the item the attribute identifies
        right += 1
        verdict, bucket = "CORRECT", "correct"
    else:                                               # picked a different item
        wrong += 1
        verdict, bucket = "WRONG", "wrong"
        failures.append((i, request, stmt, val, target, chosen, tier, trace))    # kept for detail below

    by_tier.setdefault(tier, {"correct": 0, "wrong": 0, "paused": 0})            # one record per tier
    by_tier[tier][bucket] += 1                          # tally this case against its tier

    # One line per case. Fifty full traces would be unreadable; the traces that
    # matter are the failures, printed in full at the end.
    print(f"  {i:>3}. {verdict:<8} {tier:<14} llm={result.get('llm_calls', 0)}  {clean[:28]:<28} -> {chosen}")

n = len(cases)                                          # total cases run
print()                                                 # spacing before the summary
print("=" * 78)                                         # top rule
print(f"correct: {right}/{n} ({100*right/n:.0f}%)   "
      f"paused: {paused}/{n} ({100*paused/n:.0f}%)   "
      f"wrong: {wrong}/{n} ({100*wrong/n:.0f}%)")       # the three numbers, as rates
print("=" * 78)                                         # bottom rule

print("\nby resolution tier:")                          # the breakdown that decides whether a tier is safe
print(f"{'tier':<16} {'correct':>8} {'wrong':>7} {'paused':>8} {'error rate':>12}")
for t in sorted(by_tier):                               # one row per mechanism
    c = by_tier[t]                                      # its record across the run
    decided = c["correct"] + c["wrong"]                 # cases where this tier committed to an answer
    rate = f"{100*c['wrong']/decided:.0f}%" if decided else "-"          # error rate among its own decisions
    print(f"{t:<16} {c['correct']:>8} {c['wrong']:>7} {c['paused']:>8} {rate:>12}")

print("\nA tier with a non-zero error rate is converting pauses into confident")
print("mistakes. That is strictly worse than not having the tier, because a")
print("pause costs a person two minutes and a wrong pick ships the wrong part.")

if failures:                                            # detail on every wrong case
    print("\n" + "=" * 78)
    print(f"FAILURES ({len(failures)})")                # how many, so the section is scannable
    print("=" * 78)
    for i, request, stmt, val, target, chosen, tier, trace in failures:  # one block each
        print(f"\ncase {i}  [{tier}]")                  # which case and which tier produced it
        print(f"  request:   {request}")                # exactly what the graph received
        print(f"  attribute: {stmt} = {val}")           # the attribute that should have settled it
        print(f"  expected:  {target}")                 # ground truth
        print(f"  chose:     {chosen}")                 # what it picked instead
        for step in trace:                              # full control flow for diagnosis
            print(f"    - {step}")