"""
Runs the resolver against cases drawn from the seeded inventory, plus two
targeted cases that force specific branches.

Note on labels: seed_reason describes the population a part came from, not
the branch its request will take. A part seeded as not_procurable may still
resolve cleanly and fail only at validation - which is itself the behaviour
being tested.
"""

import sys                                              # to import the graph module from scripts/
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # to pull real test cases from the database
from langgraph.types import Command                      # used to resume a run that paused for a person
from resolver_graph import build_graph                   # the compiled state machine

app = build_graph()                                     # compile once and reuse across cases
con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the driver never writes

# One case per seeded population, with a part number that genuinely belongs
# to the seeded item rather than an arbitrary one from the same group.
cases = con.execute("""
    SELECT seed_reason, pn_raw, NIIN
    FROM (
        SELECT s.seed_reason,
               n.pn_raw,                                -- a part number that belongs to this item
               s.NIIN,
               row_number() OVER (PARTITION BY s.seed_reason
                                  ORDER BY hash(s.NIIN)) AS rk   -- hash, not random: the same cases every run
        FROM sim_stocked_part s
        JOIN part_number_norm n ON s.NIIN = n.NIIN       -- the join guarantees the number maps to the seeded item
        WHERE length(n.pn_norm) > 3                      -- skip very short numbers, which are type designations
    )
    WHERE rk = 1                                         -- one representative per population
    ORDER BY seed_reason
""").fetchall()                                          # deterministic, so regressions are visible between runs

# Targeted case: an item known to have a high-confidence duplicate, so the
# equivalents branch of the composer is definitely exercised.
dup = con.execute("""
    SELECT 'TARGET duplicate' AS seed_reason, n.pn_raw, e.niin_a
    FROM edge_same_as e
    JOIN part_number_norm n ON e.niin_a = n.NIIN AND n.pn_norm = e.shared_pn
    WHERE e.confidence_tier = 'same_cage'
    ORDER BY hash(e.niin_a)                              -- deterministic row selection, so runs stay comparable
    LIMIT 1
""").fetchall()                                          # may be empty if no such row exists

# Targeted case: an item that cannot be procured, so the blocking validation
# check is definitely exercised.
blocked = con.execute("""
    SELECT 'TARGET not_procurable' AS seed_reason, n.pn_raw, f.NIIN
    FROM flag_not_procurable f
    JOIN part_number_norm n ON f.NIIN = n.NIIN
    WHERE n.RNVC = '2' AND length(n.pn_norm) > 3
    ORDER BY hash(f.NIIN)
    LIMIT 1
""").fetchall()                                          # may be empty if no such row exists

for i, (reason, pn, niin) in enumerate(cases + dup + blocked, start=1):   # numbered so output is easy to refer back to
    print("=" * 74)                                     # separator per case
    print(f"CASE {i}: {reason}   part number: {pn}   (seeded item {niin})")   # label, input, and the item it came from
    print("=" * 74)                                     # closing separator

    cfg = {"configurable": {"thread_id": f"case-{i}"}}  # each run needs its own thread id for checkpointing
    result = app.invoke({"raw_request": f"Need part {pn}", "trace": []}, config=cfg)   # kick off the run

    if "__interrupt__" in result:                       # the run paused for a person
        payload = result["__interrupt__"][0].value      # the question the graph asked
        print(f"  PAUSED: {payload['question']}")       # show what it wanted to know
        print(f"  reason: {payload['reason']}")         # and why it could not proceed alone
        print(f"  candidates: {len(payload['candidates'])}")                  # how many options it surfaced
        pick = payload["candidates"][0]["niin"]         # a person would choose here; the driver takes the first
        print(f"  resuming with human choice: {pick}")  # state the simulated decision explicitly
        result = app.invoke(Command(resume=pick), config=cfg)               # resume from the checkpoint

    print()                                             # blank line before the answer
    print("  ANSWER:")                                  # the composed response or the escalation
    for line in (result.get("answer") or "(none)").split("\n"):             # answers are multi-line
        print(f"    {line}")                            # indented under the heading

    print()                                             # spacing before the trace
    print(f"  tool calls: {result.get('tool_calls', 0)}   llm calls: {result.get('llm_calls', 0)}")   # benchmark numbers
    print("  TRACE:")                                   # the control-flow evidence
    for step in result.get("trace", []):                # one line per node
        print(f"    - {step}")                          # indented, in execution order
    print()                                             # spacing between cases