"""
Proof of concept for the model disambiguation tier, at minimum API cost.

Only cases that actually reach the model are run. Single-word attribute values
cannot be paraphrased and cannot satisfy the deterministic tier's two-token
requirement, so every case here falls through to the model - which makes this
a direct test of the comparison step rather than of the pipeline around it.

Roughly two calls per case, so eight cases cost about sixteen. The full suite
costs 250 and answers a different question.
"""

import sys                                              # to import the graph module
import time                                             # light pacing between cases
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # cases are derived from recorded characteristics
from langgraph.types import Command                      # used to resume if the run pauses
from resolver_graph import build_graph, USE_MODEL_FOR_DISAMBIGUATION   # flag is reported, not assumed

app = build_graph()                                     # compile once, reuse across cases
con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the driver never writes

N_CASES = 8                                             # enough to demonstrate the path without burning quota

print(f"model disambiguation tier: {'ENABLED' if USE_MODEL_FOR_DISAMBIGUATION else 'DISABLED'}")
if not USE_MODEL_FOR_DISAMBIGUATION:                    # the flag would make this test meaningless
    print("Set USE_MODEL_FOR_DISAMBIGUATION = True in resolver_graph.py to run this.")
    raise SystemExit                                    # exit rather than reporting a misleading result

# Single-word discriminating values only. These cannot reach the deterministic
# tier, so the model decides every one of them.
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
        WHERE c.REQUIREMENTS_STATEMENT IN ('MATERIAL', 'VALVE OPERATION METHOD',
                                           'LOAD DIRECTION', 'BORE SHAPE')
          AND length(c.CLEAR_TEXT_REPLY) BETWEEN 4 AND 14   -- short values, which tend to be single words
          AND c.CLEAR_TEXT_REPLY NOT LIKE '% %'             -- one word: cannot satisfy the two-token rule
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
    ORDER BY hash(a.pn_norm)                            -- deterministic, so runs are comparable
    LIMIT {N_CASES}
""").fetchall()                                         # each row is a fully grounded test case

if not cases:                                           # the filter may be too narrow
    print("No single-word discriminating cases found. Widen the length filter.")
    raise SystemExit

print(f"{len(cases)} cases, all of which bypass the deterministic tier\n")

right = wrong = declined = errored = 0                  # the four outcomes worth distinguishing

for i, (pn, target, stmt, val) in enumerate(cases, start=1):
    request = f"need part {pn}, the {val.lower()} one, for the line 3 overhaul"

    print("=" * 74)
    print(f"CASE {i}  {stmt} = {val}")                  # the attribute that should settle it
    print(f"  request:  {request}")                     # exactly what the graph receives
    print(f"  expected: {target}")                      # ground truth, from the characteristics table

    cfg = {"configurable": {"thread_id": f"mt-{i}"}}    # each run needs its own checkpoint thread
    try:                                                # a provider failure costs one case, not the run
        result = app.invoke({"raw_request": request, "trace": []}, config=cfg)
        if "__interrupt__" in result:                   # the model declined and asked for a person
            payload = result["__interrupt__"][0].value
            print(f"  DECLINED: {payload['reason']}")   # why it would not commit
            pick = payload["candidates"][0]["niin"] if payload["candidates"] else None
            result = app.invoke(Command(resume=pick), config=cfg)
            declined += 1
        else:                                           # the model committed to a choice
            chosen = result.get("disambiguation_choice")
            if chosen == target:
                right += 1
                print(f"  CORRECT:  model chose {chosen}")
            else:
                wrong += 1
                print(f"  WRONG:    model chose {chosen}")
    except Exception as exc:                            # provider unavailable
        errored += 1
        print(f"  ERROR:    {type(exc).__name__}")
        time.sleep(2)                                   # back off before the next case
        continue

    print(f"  llm calls: {result.get('llm_calls', 0)}") # cost attributable to this case
    for step in result.get("trace", []):                # the control flow, which shows where the decision happened
        print(f"    - {step}")
    time.sleep(0.5)                                     # light pacing

print("\n" + "=" * 74)
print(f"model decided: {right + wrong}   correct: {right}   wrong: {wrong}   "
      f"declined: {declined}   api errors: {errored}")
print("A decline is the model refusing to commit, which escalates to a person.")
print("Only a wrong commit is a failure; this tier exists to be judged on that.")