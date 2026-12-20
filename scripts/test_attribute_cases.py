"""
Tests the one task the model is responsible for: choosing between candidate
items on the basis of attributes a requester stated.

Cases are constructed from the catalogue rather than invented. A case exists
where a part number identifies two or more items AND those items record
different values for the same attribute.

IMPORTANT - the recorded value is PARAPHRASED before being placed in the
request. An earlier version pasted it verbatim, which meant the deterministic
matcher was searching for a string the test itself inserted. That measured
string retrieval, not resolution, and inflated its apparent accuracy.
Single-word values cannot be paraphrased and are reported separately so they
are not counted as clean wins.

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

N_CASES = 40                                            # free-tier quota is 500 calls/day; this leaves headroom

USABLE_ATTRS = ("MATERIAL", "CONNECTION TYPE", "VALVE OPERATION METHOD",
                "MEDIA FOR WHICH DESIGNED", "BORE SHAPE", "LOAD DIRECTION",
                "STYLE DESIGNATOR", "THREAD SERIES DESIGNATOR")

attr_list = ", ".join(f"'{a}'" for a in USABLE_ATTRS)   # SQL IN-list for the filter below


def paraphrase(value: str):
    """Reword a recorded value so it does not appear verbatim in the request.

    Returns (text, was_paraphrased). Reversing token order keeps every content
    word, so the request stays comprehensible to a human, while removing the
    literal string the matcher would otherwise simply find. Single-word values
    cannot be reworded; the caller reports those separately rather than
    treating them as a fair test.
    """
    words = value.lower().split()                       # FLIS values are space-separated composites
    if len(words) < 2:                                  # nothing to reorder
        return words[0] if words else "", False         # unavoidable verbatim match, flagged as such
    return " ".join(reversed(words)), True              # "BODY  STEEL" becomes "steel body"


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
        WHERE c.REQUIREMENTS_STATEMENT IN ({attr_list})  -- only attributes the extraction prompt asks for
          AND length(c.CLEAR_TEXT_REPLY) BETWEEN 3 AND 24  -- short enough to drop into a sentence naturally
          AND c.CLEAR_TEXT_REPLY NOT LIKE '%,%'          -- commas make the generated request read badly
    ),
    discriminating AS (                                 -- attributes on which the candidates genuinely differ
        SELECT pn_norm, stmt
        FROM attrs
        GROUP BY pn_norm, stmt
        HAVING count(DISTINCT NIIN) > 1                 -- at least two items carry this attribute
           AND count(DISTINCT val) = count(DISTINCT NIIN)   -- and each records a different value
    )
    SELECT a.pn_raw, a.NIIN AS target_niin, a.stmt, a.val
    FROM attrs a
    JOIN discriminating d ON a.pn_norm = d.pn_norm AND a.stmt = d.stmt
    QUALIFY row_number() OVER (PARTITION BY a.pn_norm ORDER BY hash(a.NIIN)) = 1   -- one case per part number
    ORDER BY hash(a.pn_norm)
    LIMIT {N_CASES}
""").fetchall()                                         # each row is a fully grounded test case

if not cases:                                           # the data may not support this test at all
    print("No discriminating attribute cases found.")
    raise SystemExit                                    # exit cleanly rather than running an empty loop

print(f"{len(cases)} attribute-discriminating cases\n")  # how many the data yielded

right = paused = wrong = 0                              # overall tallies
by_tier = {}                                            # tier name -> {correct, wrong, paused}
verbatim_cases = []                                     # single-word values, which could not be paraphrased
failures = []                                           # full detail on wrong cases, printed at the end


def tier_of(trace):                                     # reads the resolution mechanism back off the trace
    for step in trace:                                  # scan the recorded control flow
        if "-> not_found" in step or "-> specification_number" in step:
            return "lookup_failed"                      # never reached disambiguate
        if "resolved deterministically by" in step:
            return "tier0_value"                        # a recorded value was found in the request
        if "model selected" in step:
            return "tier2_model"                        # the model committed to a choice
        if "human chose" in step:
            return "escalated"                          # deferred to a person
    return "unknown"                                    # no disambiguate step ran at all


for i, (pn, target, stmt, val) in enumerate(cases, start=1):         # one run per case
    phrase, reworded = paraphrase(val)                  # paraphrased where possible
    request = f"need part {pn}, the {phrase} one, for the line 3 overhaul"
    if not reworded:                                    # single word: the matcher gets a literal copy
        verbatim_cases.append(i)                        # tracked so it is not counted as a clean win

    cfg = {"configurable": {"thread_id": f"attr-{i}"}}  # each run needs its own checkpoint thread
    result = app.invoke({"raw_request": request, "trace": []}, config=cfg)

    was_paused = "__interrupt__" in result              # did it decline to choose
    if was_paused:                                      # resume so the run terminates
        payload = result["__interrupt__"][0].value      # the question it asked
        pick = payload["candidates"][0]["niin"] if payload["candidates"] else None
        result = app.invoke(Command(resume=pick), config=cfg)

    chosen = result.get("disambiguation_choice")        # what settled the case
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
        failures.append((i, request, stmt, val, target, chosen, tier, trace))

    by_tier.setdefault(tier, {"correct": 0, "wrong": 0, "paused": 0})
    by_tier[tier][bucket] += 1                          # tally this case against its tier

    mark = " " if reworded else "*"                     # asterisk marks an unavoidable verbatim case
    print(f"  {i:>3}.{mark}{verdict:<8} {tier:<14} llm={result.get('llm_calls', 0)}  "
          f"{phrase[:26]:<26} -> {chosen}")

n = len(cases)                                          # total cases run
print()                                                 # spacing before the summary
print("=" * 78)
print(f"correct: {right}/{n} ({100*right/n:.0f}%)   "
      f"paused: {paused}/{n} ({100*paused/n:.0f}%)   "
      f"wrong: {wrong}/{n} ({100*wrong/n:.0f}%)")
print("=" * 78)

print("\nby resolution tier:")                          # the breakdown that decides whether a tier is safe
print(f"{'tier':<16} {'correct':>8} {'wrong':>7} {'paused':>8} {'error rate':>12}")
for t in sorted(by_tier):                               # one row per mechanism
    c = by_tier[t]
    decided = c["correct"] + c["wrong"]                 # cases where this tier committed
    rate = f"{100*c['wrong']/decided:.0f}%" if decided else "-"
    print(f"{t:<16} {c['correct']:>8} {c['wrong']:>7} {c['paused']:>8} {rate:>12}")

print(f"\n* {len(verbatim_cases)} of {n} cases had single-word values that could not be")
print("  paraphrased, so the recorded value appears verbatim in the request.")
print("  Those are not a fair test of matching and should be discounted.")

if failures:                                            # detail on every wrong case
    print("\n" + "=" * 78)
    print(f"FAILURES ({len(failures)})")
    print("=" * 78)
    for i, request, stmt, val, target, chosen, tier, trace in failures:
        print(f"\ncase {i}  [{tier}]")
        print(f"  request:   {request}")
        print(f"  attribute: {stmt} = {val}")
        print(f"  expected:  {target}")
        print(f"  chose:     {chosen}")
        for step in trace:
            print(f"    - {step}")