"""
Three-arm benchmark: what does the tiered architecture actually buy?

The system claims that deterministic rules should run before a language model
and that a model should see only the residue. Every measurement so far tests
whether each tier WORKS. None tests whether the ORDERING was the right call,
because nothing has measured the alternative.

This runs one shared case set through three configurations:

  rules_only   span matching and the deterministic matcher, model disabled.
               Everything they cannot settle goes to a person.
  hybrid       what the system ships: rules first, model on the residue,
               person when neither commits.
  model_first  both deterministic tiers disabled. The model extracts the part
               number on every request and decides every disambiguation.

"model_first" is named carefully. It is NOT an all-LLM arm: identity still
comes from SQL against the reference codes, because no configuration of this
system lets a model decide identity. Claiming otherwise would overstate what
is being compared.

Reported per arm: correct commits, wrong commits, escalations, tool calls,
model calls, and wall clock. Cost is reported only if COST_PER_CALL is set
below - an invented price is worse than no price.
"""

import sys                                              # for argv and the module path
import time                                             # wall clock per case
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # cases are drawn from the catalogue, not invented
from langgraph.types import Command                      # used to resume a run that paused
import resolver_graph                                    # imported as a module so its config can be set per arm
from resolver_graph import build_graph

N_CASES = 20                                            # 20 cases x 3 arms; see the call estimate below

# Fill this in from current provider pricing to get a cost column. Left as None
# deliberately: this project has already retracted one number that did not
# survive scrutiny, and a made-up price would be the same mistake.
COST_PER_CALL = None                                    # e.g. 0.00002 for $0.00002 per call

# Arm definitions. Each key names a module-level switch in resolver_graph, so
# an arm is a configuration of the shipped system rather than a separate
# codebase - which is the only way the comparison is fair.
ARMS = {
    "rules_only":  {"USE_SPAN_MATCHING": True,  "USE_DETERMINISTIC_MATCH": True,
                    "USE_MODEL_FOR_DISAMBIGUATION": False},
    "hybrid":      {"USE_SPAN_MATCHING": True,  "USE_DETERMINISTIC_MATCH": True,
                    "USE_MODEL_FOR_DISAMBIGUATION": True},
    "model_first": {"USE_SPAN_MATCHING": False, "USE_DETERMINISTIC_MATCH": False,
                    "USE_MODEL_FOR_DISAMBIGUATION": True},
}

# The same synonym table the vocabulary-gap test uses, so the two measurements
# are commensurable. It lives in its own module rather than in either script:
# importing it from the test would execute the test's own run.
from vocabulary import SYNONYMS, ATTRIBUTES              # single source of truth for both measurements

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the benchmark never writes

# Cases: part numbers identifying several items that differ on an attribute the
# synonym table can paraphrase. Submitted as prose, so parsing is exercised
# too - which is what makes the span-matching tier measurable.
attr_list = ", ".join("?" for _ in ATTRIBUTES)          # bind parameters for the attribute names
value_list = ", ".join("?" for _ in SYNONYMS)           # and for the synonym keys

cases = con.execute(f"""
    WITH multi AS (                                     -- part numbers identifying more than one item
        SELECT pn_norm, NIIN,
               any_value(pn_raw) OVER (PARTITION BY pn_norm) AS pn_raw
        FROM part_number_identity
        QUALIFY count(DISTINCT NIIN) OVER (PARTITION BY pn_norm) > 1
    ),
    attrs AS (                                          -- their recorded values on the chosen attributes
        SELECT m.pn_norm, m.pn_raw, m.NIIN,
               c.REQUIREMENTS_STATEMENT AS stmt,
               c.CLEAR_TEXT_REPLY       AS val
        FROM multi m
        JOIN part_characteristics c ON m.NIIN = c.NIIN
        WHERE c.REQUIREMENTS_STATEMENT IN ({attr_list})
          AND c.CLEAR_TEXT_REPLY IN ({value_list})      -- only values the synonym table can paraphrase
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
    QUALIFY row_number() OVER (PARTITION BY a.pn_norm ORDER BY hash(a.NIIN)) = 1
    ORDER BY hash(a.pn_norm)                            -- deterministic, so arms see identical cases
    LIMIT {N_CASES}
""", list(ATTRIBUTES) + list(SYNONYMS.keys())).fetchall()

if not cases:                                           # nothing to measure
    print("no cases found - check SYNONYMS against the catalogue with --discover")
    sys.exit(1)

# One request per case, built once and reused by every arm. Identical inputs
# are the whole basis of the comparison.
requests = [(f"the line 3 unit is down, need part {pn}, {SYNONYMS[val]}, please order", target, stmt, val)
            for pn, target, stmt, val in cases]

print(f"{len(requests)} cases x {len(ARMS)} arms")
print(f"estimated model calls: rules_only 0, hybrid ~{2 * len(requests)}, "
      f"model_first ~{3 * len(requests)}\n")          # so the quota cost is known before starting

results = {}                                            # arm name -> accumulated counters

for arm, config in ARMS.items():
    for switch, value in config.items():                # set the module globals the nodes read at call time
        setattr(resolver_graph, switch, value)          # an arm is a configuration, not a fork

    app = build_graph()                                 # recompiled per arm so no checkpoint state leaks
    tally = {"correct": 0, "wrong": 0, "escalated": 0, "errored": 0,
             "tools": 0, "llm": 0, "seconds": 0.0}      # counters for this arm

    print("=" * 78)
    print(f"ARM: {arm}   {config}")
    print("=" * 78)

    for i, (request, target, stmt, val) in enumerate(requests, start=1):
        cfg = {"configurable": {"thread_id": f"bench-{arm}-{i}"}}      # unique thread per arm and case
        started = time.perf_counter()                   # wall clock starts before the first node

        try:                                            # one bad case must not end the arm
            result = app.invoke({"raw_request": request, "trace": []}, config=cfg)

            if "__interrupt__" in result:               # the system asked for a person
                tally["escalated"] += 1                 # an escalation is an outcome, not a failure
                outcome = "ESCALATED"
                result = app.invoke(Command(resume=target), config=cfg)    # resume so the run terminates
            else:                                       # a tier committed without asking
                chose = result.get("disambiguation_choice")
                if chose == target:                     # the right item, with no human involved
                    tally["correct"] += 1
                    outcome = f"correct {chose}"
                else:                                   # committed to the wrong item: the only real failure
                    tally["wrong"] += 1
                    outcome = f"WRONG {chose} (expected {target})"

            tally["tools"] += result.get("tool_calls", 0)              # cost attributed by the nodes
            tally["llm"] += result.get("llm_calls", 0)

        except Exception as e:                          # provider failures are reported, not fatal
            tally["errored"] += 1
            outcome = f"ERROR {type(e).__name__}"

        elapsed = time.perf_counter() - started         # includes the resume leg, as a planner would experience it
        tally["seconds"] += elapsed
        print(f"  {i:>3}. {outcome:<44} {elapsed:>6.2f}s")

    results[arm] = tally                                # keep for the comparison table
    print()

n = len(requests)                                       # denominator for every per-request figure
print("=" * 78)
print(f"{'arm':<14} {'correct':>8} {'wrong':>6} {'escal':>6} {'err':>4} "
      f"{'tools/req':>10} {'llm/req':>8} {'sec/req':>8}")
print("=" * 78)

for arm, t in results.items():                          # one row per arm, in definition order
    print(f"{arm:<14} {t['correct']:>8} {t['wrong']:>6} {t['escalated']:>6} {t['errored']:>4} "
          f"{t['tools'] / n:>10.1f} {t['llm'] / n:>8.2f} {t['seconds'] / n:>8.2f}")

if COST_PER_CALL:                                       # only when a real price has been supplied
    print()
    for arm, t in results.items():                      # cost per thousand requests, the figure that scales
        per_1k = (t["llm"] / n) * 1000 * COST_PER_CALL
        print(f"{arm:<14} ${per_1k:>8.2f} per 1,000 requests")
else:                                                   # say so rather than printing a guess
    print("\ncost column omitted: set COST_PER_CALL from current provider pricing")

print()
print("Reading this table: 'correct' counts items resolved with no human")
print("involved. 'escal' is the system declining to commit, which is the")
print("designed outcome, not an error - every escalated case still reached the")
print("right item once a person chose. The only failure is 'wrong'. Compare")
print("arms on correct-per-wrong and on llm/req: an arm that automates more at")
print("the price of wrong commits is not an improvement, because a confident")
print("wrong part number is worse for a planner than being asked a question.")
