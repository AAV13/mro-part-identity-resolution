"""
One case, end to end, formatted to be pasted into the README.

Prints what a maintenance planner would actually see: the request, the question
the system stops to ask with every candidate and its recorded attributes, the
decision going back in, and the composed answer.

Runs with the model tier enabled and still makes no API call: the request
states nothing beyond the part number, so the first guard stops before
extraction. Reproducible, free, and the reason shown is the system's own.

Run with --trace-check to also print the trace as it stands at suspension,
before any resume. That isolates whether a missing trace entry was lost during
the run or at the resume boundary; leave it off for the transcript itself.
"""

import sys                                              # for argv and the module path
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # to pick a genuinely ambiguous part number
from langgraph.types import Command                      # used to resume a run that paused
import resolver_graph                                    # imported as a module so the model tier can be switched off

# The model tier stays enabled. This case still reaches a person without a
# single API call, because the request carries nothing beyond the part number
# and Guard 1 declines to spend a call guessing. That makes the transcript
# reproducible and free to run, while showing the system's own reason for
# stopping rather than a configuration switch.
from resolver_graph import build_graph                   # the compiled state machine

TRACE_CHECK = "--trace-check" in sys.argv                # diagnostic mode, off by default

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the demo never writes

# A part number identifying more than one item, picked deterministically so the
# transcript in the README can be regenerated exactly.
pn = con.execute("""
    SELECT any_value(pn_raw) AS pn
    FROM part_number_identity
    GROUP BY pn_norm
    HAVING count(DISTINCT NIIN) > 1                     -- the number does not settle which item is meant
    ORDER BY hash(any_value(pn_norm))                   -- deterministic choice across runs
    LIMIT 1
""").fetchone()[0]                                      # one row, one column

request = f"line 3 is down, need part {pn}, please order"          # how a planner would write it

app = build_graph()                                     # compile the graph
cfg = {"configurable": {"thread_id": "demo-1"}}          # one checkpoint thread for this run

print("$ python scripts/demo_interrupt.py")             # so the block reads as a terminal session
print()
print(f"REQUEST: {request}")                            # what went in
print()

result = app.invoke({"raw_request": request, "trace": []}, config=cfg)          # run until it pauses or finishes

if TRACE_CHECK:                                         # diagnostic only; not part of the transcript
    print("TRACE AT SUSPENSION:")                       # what the trace holds before any resume happens
    for line in result.get("trace", []):                # loss here means the run dropped it, not the resume
        print(f"  {line}")
    print(f"  (tool calls so far: {result.get('tool_calls', 0)})")             # cross-check against the entries
    print()

if "__interrupt__" in result:                           # the system stopped to ask
    payload = result["__interrupt__"][0].value          # the question, with candidates attached
    print("--- RUN SUSPENDED ---")                      # the interrupt is real, not a printed prompt
    print(f"QUESTION: {payload['question']}")           # what it needs to know
    print(f"REASON:   {payload['reason']}")             # why no automated tier committed
    print("CANDIDATES:")

    # Most-described first. A planner reads the best-documented candidate first,
    # and it makes the choice below a plausible one rather than an arbitrary
    # pick of whichever row the catalogue happened to return first.
    ranked = sorted(payload["candidates"],              # richest record at the top
                    key=lambda c: c["attribute_count"], reverse=True)

    for c in ranked:                                    # every item the number could mean
        name = c["item_name"] or "no approved item name recorded"
        print(f"  {c['niin']}  {name}  ({c['attribute_count']} attributes recorded)")
        for attr, value in list(c["attributes"].items())[:4]:          # four is enough to show the shape
            print(f"      {attr}: {value}")
    print()

    choice = ranked[0]["niin"]                          # a planner would pick the one they can verify
    print(f"--- PERSON ANSWERS: {choice} ---")          # the decision going back into the same run
    print()
    result = app.invoke(Command(resume=choice), config=cfg)           # resume from the checkpoint

print("ANSWER:")                                        # the sentences the planner reads
for line in (result.get("answer") or "").split("\n"):   # composed from state, one claim per line
    print(f"  {line}")
print()
print("TRACE:")                                         # the node-by-node record, which is auditable
for line in result.get("trace", []):                    # every node and the tool calls it made
    print(f"  {line}")
print()
print(f"tool calls: {result.get('tool_calls', 0)}   model calls: {result.get('llm_calls', 0)}")