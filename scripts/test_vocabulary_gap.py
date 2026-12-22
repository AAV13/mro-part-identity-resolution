"""
Does the model tier earn its place?

Every measurement so far has been won by string matching. The attribute cases
state the catalogue's recorded value verbatim - "the angular one" against a
record of ANGULAR - so a grep would score as well as a model, and the only
reason tier 0 does not claim them is its two-token minimum. That measures
plumbing, not judgement.

This test measures the gap string matching cannot cross: requests phrased the
way a maintenance planner would phrase them, using words that do not appear in
the catalogue record at all. "Seawater" against SALT WATER. "Stainless"
against STEEL CORROSION RESISTANT.

The test validates its own premise rather than assuming it. For every case it
runs the deterministic matcher directly and discards the case if the matcher
could have won - because a case tier 0 can solve proves nothing about the
model. That check exists because an earlier measurement in this project
reported 97% accuracy that turned out to be the test finding a string it had
inserted itself.

Run with --discover to list the recorded values available for each attribute,
which is how the synonym table below gets extended.
"""

import sys                                              # for argv and the module path
sys.path.insert(0, "scripts")                           # same path convention as the other scripts

import duckdb                                           # cases are drawn from the catalogue, not invented
from langgraph.types import Command                      # used to resume a run that paused
import resolver_graph                                    # imported as a module so internals can be reused
from resolver_graph import build_graph, _deterministic_match, USE_MODEL_FOR_DISAMBIGUATION

N_CASES = 20                                            # 20 cases, two model calls each: about 40 requests

# The synonym table and the attributes to draw from live in their own module,
# shared with the three-arm benchmark so the two measurements are
# commensurable. Run `python scripts/vocabulary.py` to verify the table.
from vocabulary import SYNONYMS, ATTRIBUTES              # single source of truth for both measurements

con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: the test never writes


def discover():
    """Print the recorded values available per attribute, so SYNONYMS can grow.

    The synonym table is guesswork until it is checked against the catalogue.
    Any key that does not match a stored value contributes no cases and fails
    silently, which would quietly shrink the test.
    """
    placeholders = ", ".join("?" for _ in ATTRIBUTES)   # one bind parameter per attribute
    rows = con.execute(f"""
        SELECT REQUIREMENTS_STATEMENT AS stmt,
               CLEAR_TEXT_REPLY       AS val,
               count(*)               AS n              -- how many items record this exact value
        FROM part_characteristics
        WHERE REQUIREMENTS_STATEMENT IN ({placeholders})
        GROUP BY 1, 2
        HAVING count(*) > 500                           -- only values common enough to yield cases
        ORDER BY stmt, n DESC
    """, list(ATTRIBUTES)).fetchall()

    current = None                                      # tracks the attribute being printed
    for stmt, val, n in rows:                           # grouped output, one block per attribute
        if stmt != current:                             # a new attribute begins
            print(f"\n{stmt}")                          # header
            current = stmt
        mark = "*" if val in SYNONYMS else " "          # star marks values the synonym table covers
        print(f"  {mark} {val!r:<48} {n:>8}")           # value and how many items carry it
    print(f"\n* = covered by SYNONYMS ({len(SYNONYMS)} entries)")
    sys.exit(0)                                         # discovery mode does nothing else


if "--discover" in sys.argv:                            # a reporting mode, not a test run
    discover()

print(f"model disambiguation tier: {'ENABLED' if USE_MODEL_FOR_DISAMBIGUATION else 'DISABLED'}")
if not USE_MODEL_FOR_DISAMBIGUATION:                    # the test measures the model, so it must be on
    print("set USE_MODEL_FOR_DISAMBIGUATION = True to run this test")
    sys.exit(1)

# Part numbers identifying several items, where those items record DIFFERENT
# values for one of the chosen attributes, and where the value is one the
# synonym table can paraphrase. One case per part number.
value_list = ", ".join("?" for _ in SYNONYMS)           # bind parameters for the synonym keys
attr_list = ", ".join("?" for _ in ATTRIBUTES)          # and for the attribute names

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
    ORDER BY hash(a.pn_norm)                            -- deterministic, so runs are comparable
    LIMIT {N_CASES}
""", list(ATTRIBUTES) + list(SYNONYMS.keys())).fetchall()

if not cases:                                           # the synonym table matched nothing in the catalogue
    print("no cases found - run with --discover and extend SYNONYMS to match stored values")
    sys.exit(1)

print(f"{len(cases)} candidate cases drawn from the catalogue")
print("each states the attribute in a planner's words, not the catalogue's\n")

app = build_graph()                                     # compile once, reuse for every case

decided = correct = wrong = declined = errored = 0      # outcome counters
invalid = 0                                             # cases tier 0 could have won, so discarded

for i, (pn_raw, target, stmt, val) in enumerate(cases, start=1):
    phrase = SYNONYMS[val]                              # how a planner would say it
    request = f"need part {pn_raw}, {phrase}, for the line 3 overhaul"    # one template, varied only by phrase

    print("=" * 74)                                     # separator between cases
    print(f"CASE {i}  {stmt} = {val!r}")                # what the catalogue records
    print(f"  phrased as: {phrase!r}")                  # and what the request says instead
    print(f"  request:  {request}")
    print(f"  expected: {target}")

    # Validity check 1, before spending a call. A synonym sharing a substantive
    # token with the recorded value is not a vocabulary gap at all.
    val_tokens = {t for t in val.lower().replace(",", " ").split() if len(t) > 2}
    phrase_tokens = {t for t in phrase.lower().replace(",", " ").split() if len(t) > 2}
    leaked = val_tokens & phrase_tokens                 # any overlap means string matching could win
    if leaked:                                          # the case does not test what it claims to
        print(f"  DISCARDED: synonym shares {sorted(leaked)} with the recorded value")
        invalid += 1
        continue

    cfg = {"configurable": {"thread_id": f"vocab-{i}"}} # each case needs its own checkpoint thread

    try:                                                # one bad case must not end the run
        result = app.invoke({"raw_request": request, "trace": []}, config=cfg)

        if "__interrupt__" in result:                   # the system asked for a person
            payload = result["__interrupt__"][0].value  # the question, with every candidate attached

            # Validity check 2, on real data. If the deterministic matcher could
            # have settled this case, it says nothing about the model.
            picked, why = _deterministic_match(request, payload["candidates"])
            if picked:                                  # tier 0 could have won after all
                print(f"  DISCARDED: tier 0 resolves this case ({why})")
                invalid += 1
                continue

            print(f"  DECLINED: {payload['reason']}")   # the model refused, or a guard stopped it
            declined += 1
            result = app.invoke(Command(resume=target), config=cfg)    # resume so the run terminates
        else:                                           # a tier committed without asking
            chose = result.get("disambiguation_choice")
            if chose == target:                         # the model read the planner's wording correctly
                print(f"  CORRECT:  model chose {chose}")
                correct += 1
            else:                                       # a commit on the wrong item: the only real failure
                print(f"  WRONG:    model chose {chose}, expected {target}")
                wrong += 1
            decided += 1

        print(f"  llm calls: {result.get('llm_calls', 0)}")           # what the case cost
        for line in result.get("trace", []):            # the node-by-node record
            print(f"    - {line}")

    except Exception as e:                              # provider failures are reported, not fatal
        print(f"  ERROR: {type(e).__name__}: {str(e)[:160]}")
        errored += 1

valid = len(cases) - invalid                            # cases that actually tested the model
print()
print("=" * 74)
print(f"valid cases: {valid} of {len(cases)}   discarded as winnable by tier 0: {invalid}")
print(f"model decided: {decided}   correct: {correct}   wrong: {wrong}   "
      f"declined: {declined}   api errors: {errored}")
if decided:                                             # a rate is only meaningful if something was decided
    print(f"commit accuracy: {correct}/{decided} = {100 * correct / decided:.0f}%")
print()
print("Tier 0 scores zero on every valid case by construction, so any correct")
print("commit here is value the deterministic tier cannot deliver. A decline is")
print("not a failure - it escalates to a person, which is the designed outcome")
print("when the model cannot read the request with confidence.")
