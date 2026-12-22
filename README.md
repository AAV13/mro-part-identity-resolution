# MRO Part Identity Resolution

An agentic system that answers a maintenance planner's question — *"can I still
buy this part, and if not, what replaces it?"* — against a public defence
logistics catalogue of 17 million catalogued items.

The system resolves a quoted part number to a catalogue item, detects when the
number is historical or the item has been superseded, walks the supersession
record to something currently procurable, and stops to ask a person when the
catalogue genuinely does not settle the question.

It is built deterministic-first: rules decide what rules can decide, a language
model is called only on the residue, and a person is interrupted when neither is
sufficient. That ordering is not asserted here — it is measured, in a three-arm
benchmark against the alternatives.

---

## The problem

Maintenance teams hold spare parts under vendor part numbers. The same physical
item is catalogued under many such numbers, numbers get retired, and items get
superseded — often by several replacements at once. A planner holding a part
number from a ten-year-old drawing has no cheap way to know whether it is still
current.

The catalogue makes that concrete:

| Finding | Figure |
|---|---|
| Catalogued items (NIINs) | 17,046,108 |
| Items with no approved item name | 9,007,325 (52.8%) |
| Part numbers identifying more than one item | 21,808 |
| Part numbers that are historical only | 312,682 (38% of part numbers in scope) |

That last row is the centre of the project. Within the three Federal Supply
Classes indexed here, **38% of part numbers no longer identify a
currently-approved item.** A planner quoting one is quoting a dead reference.

### A hypothesis that did not survive

The project began on the assumption that the catalogue would be full of
duplicates — the same part catalogued twice under different numbers. It is not.
Of 6,924 apparent duplicates, **507** survived the identity rules as
high-confidence same-item pairs: roughly **0.1%**. The agency's own
item-reduction programme works.

That moved the project's centre from deduplication to obsolescence and currency,
which is where the signal actually was. It is recorded here rather than quietly
dropped, because a negative finding that redirects a project is a finding.

---

## Data provenance

This matters more than anything else in the repository, so it is stated plainly.

**Real — US Defense Logistics Agency PUB LOG / FLIS public extract.** Item
identification, decoded characteristics, part-number cross-references with
documented semantics, supersession records with dates, Federal Supply Class
assignment. Nothing in the identity, attribute or supersession layers is
invented.

**Simulated — the operational layer only.** No public dataset carries plant
inventory, consumption or demand history, so plants, stock levels and on-hand
quantities are generated. Every simulated table carries a `sim_` prefix, every
tool that reads one labels its output `SIMULATED`, and the composed answer says
so to the user. The system never presents a simulated stock figure as a real
one.

In plain terms: the catalogue is a **reference book** and it is real; the stock
figures are a **logbook** and they are not.

### Scope

Three Federal Supply Classes, chosen for attribute coverage:

| FSC | Class | Items in scope |
|---|---|---|
| 4820 | Valves, nonpowered | 272,294 |
| 3110 | Bearings, antifriction | 137,879 |
| 5331 | O-rings, gaskets, packings | 59,311 |

Loaded: 469,484 master records, 1,233,373 decoded attributes, 819,414
part-number references, 39,471 supersession records. A three-column index over
all 17,046,108 items is loaded separately, so supersession chains leaving the
indexed classes can still be named rather than reported as missing.

---

## Identity rules

Part-number equivalence is decided by FLIS reference codes, not string
similarity. The codes were decoded against the catalogue's own dictionary:

| Code | Meaning | Treatment |
|---|---|---|
| RNCC 3 | Design control reference — the primary number | Identifying |
| RNCC 5 | Secondary reference — represents the same item | Identifying |
| RNCC C | Advisory — not part of the item-of-supply concept | Not identifying |
| RNCC D | Drawing number — not used in item-of-supply determination | Not identifying |
| RNVC 2 | An item-identifying number | Identifying |
| RNVC 1 | Does not identify without additional information | Not identifying |
| RNVC 9 | Was the design control reference | Historical |

Three classes of false positive were found and excluded, each costing real
edges:

1. **Descriptive text in part-number fields.** A single value of
   `NSNSPECIFICV22AE1107CENGINE` produced 351 spurious equivalence edges.
2. **Short pure-numeric bearing designations.** `5207` and `6306` are size
   designations shared across manufacturers, not identities.
3. **Specification numbers covering families.** A spec number names a family,
   not an item; any number appearing against more than 20 items is treated as a
   specification rather than an identity.

Resulting edges: 3,236 same-as (507 same-CAGE, 2,729 cross-CAGE), 48,254
ambiguous, 39,471 superseded, 312,682 historical-only part numbers, 3,560
not-procurable.

Cluster sizes after the guards: 3,264 items linked to one other, 666 to two, 295
to three-to-five, 100 to six-to-twenty, and **none above twenty** — the
signature of rules that have stopped collapsing unrelated items together.

**One code is deliberately unused.** `CRIT_CD` has no entry in the catalogue's
own dictionary. Its values are usable as a feature but cannot justify a rule, so
no rule reads it.

---

## Architecture

```
request text
     |
   parse  ──── catalogue span matching; model fallback only if no span resolves
     |
  resolve  ─── reference codes decide: resolved / multiple / historical / ambiguous
     |
     ├── multiple ──> disambiguate ── tier 0: deterministic attribute match
     |                   |          ── tier 1: language model comparison
     |                   └──────────── neither commits
     |                                      |
     |                              human_choice ── interrupt(), a person decides
     |
   enrich  ──── supersession walk, equivalents, stock (simulated)
     |
  validate  ─── six checks; two of them block
     |
     ├── fail ──> escalate (named reason)
     └── pass ──> compose answer
```

OUTPUT:

### One run, end to end

The model tier is switched off for this transcript so it reproduces without an
API key and without sampling variance. The pause shown is therefore the
deterministic path: the reference codes identify two items, no recorded value
appears in the request, and nothing is left to decide on. With the tier enabled
the same case either reaches a commit or pauses with the model's own reason in
place of the configuration note.

```text
$ python scripts/demo_interrupt.py

REQUEST: line 3 is down, need part 077960199, please order

--- RUN SUSPENDED ---
QUESTION: Which item does this request refer to?
REASON:   no deterministic match; model tier disabled by configuration
CANDIDATES:
  008851346  VALVE,ANGLE  (14 attributes recorded)
      BONNET ATTACHMENT METHOD: THREADED
      BONNET TYPE: INSIDE SCREW
      CONNECTION TYPE: ALL ENDS  THREADED INTERNAL PIPE
      FLOW CONTROL DEVICE: POPPET
  015792485  VALVE,LIQUID OXYGEN DRAIN  (0 attributes recorded)

--- PERSON ANSWERS: 008851346 ---

ANSWER:
  The number you quoted is superseded. Current item: NIIN 011789609 (no approved item name recorded) (after 1 replacement step).
  Note: part number also appears against 015792485. A person selected this item from those candidates - confirm if your request is for a different assembly.
  Note: no technical attributes are recorded against the replacement item (NIIN 011789609), so its specifications cannot be verified from the catalogue.

TRACE:
  parse_request: span match -> 077960199 (10 spans tested)
  resolve_identity: 077960199 -> multiple_matches
  disambiguate: no tier could commit (no deterministic match; model tier disabled by configuration)
  human_choice: human chose 008851346
  enrich: 008851346 -> 011789609 (1 hops, 0 equivalents, 0 on hand)
  validate: 5/6 checks passed
  compose_answer: built from state

tool calls: 10   model calls: 0
```

A LangGraph `StateGraph` with typed state, conditional routers and
`InMemorySaver` checkpointing. The human pause is a real `interrupt()` — the
graph suspends, the decision is surfaced with every candidate and its recorded
attributes, and `Command(resume=...)` continues the same run.

Catalogue access is an MCP server exposing six read-only tools:
`resolve_part_number`, `get_part`, `find_equivalents`, `walk_supersession`,
`check_stock`, `search_parts`. Read-only is enforced at the connection, not by
convention.

**The pause has its own node, and that is not cosmetic.** `interrupt()` replays
its whole node on resume. With the pause inside `disambiguate`, every escalated
case re-ran its extraction and comparison calls and paid for them twice.

### Three guards in front of the model

Each closes a way the model tier was observed to commit on evidence it did not
have. They run in increasing order of cost.

1. **Before extraction** — if the request says nothing beyond the part number,
   there is nothing to extract and no question worth asking.
2. **After extraction** — a value must appear in the request *and* carry
   specification content. Grounding alone passed the part number itself as
   though it were a specification.
3. **Before comparison** — if every candidate records identical attributes, no
   description can separate them, so a person decides.

---

## Evaluation

### Terminal correctness — 55 cases, 11 populations

Expectations derived from the catalogue rather than hand-written.

| Dimension | Result |
|---|---|
| Terminal state correct | 55 / 55 |
| Pause correctness (paused exactly when it should) | 55 / 55 |
| Grounding (no claim absent from the source) | 55 / 55 |
| Required phrase present | 55 / 55 |
| Tool calls per request | 5.5 |
| Model calls per request | 0.0 |

Populations: fabricated numbers, specification numbers, clean resolution,
supersession in and out of scope, branching supersession, ambiguous numbers,
duplicates, not-procurable items, items with no attributes, and prose requests.

**This suite is deterministic and resolves every case without a model call.**
That is a property of the case set, not a claim about the model: these are cases
rules and escalation can settle. The model tier is measured separately, below,
because a model in the control path makes a suite non-reproducible.

### Deterministic tier — 65 decisions

62 correct, 3 wrong: **5% error, reproduced across two independent runs**, on
requests paraphrased so the matcher has to survive wording it has not seen.

### Model tier, vocabulary gap — 20 cases, two runs

Cases where the requester's wording shares **no substantive token** with the
catalogue's recorded value, so string matching scores zero by construction. The
test validates that premise twice: it discards any case whose paraphrase leaks a
token, and runs the deterministic matcher against the live candidates to discard
any case tier 0 could have won. Zero of 20 were discarded.

| Run | Committed | Correct | Wrong | Escalated |
|---|---|---|---|---|
| 1 | 5 | 5 | 0 | 15 |
| 2 | 7 | 7 | 0 | 13 |

The commit rate is **not reproducible** — the extraction model ignores the
temperature setting, so extraction samples. The wrong-commit rate was **zero in
both runs**. The model committed on tight trade-name equivalences in both runs
(nitrile/NBR, fluoroelastomer/FPM, stainless/corrosion-resisting) and varied
only on the loosest paraphrase in the set.

### Three-arm benchmark — does the tiering earn its place?

The same 20 vocabulary-gap cases through three configurations of the same
system. `model_first` is named carefully: identity still comes from SQL in every
arm, because no configuration lets a model decide identity.

| Arm | Correct | Wrong | Escalated | Tools/req | Model calls/req | Seconds/req |
|---|---|---|---|---|---|---|
| rules_only | 0 | 0 | 20 | 9.8 | 0.00 | 0.54 |
| hybrid | 7 | 0 | 13 | 9.8 | 2.00 | 5.84 |
| model_first | 8 | 0 | 12 | 8.8 | 3.00 | 6.63 |

**Hybrid matches model-first on correctness within measurement noise, at
two-thirds the model calls and 12% less latency.** The one-case difference is
the same loose paraphrase that flipped between the two vocabulary runs; observed
run-to-run variance on identical config is ±2 cases.

Two precisions:

On this case set the call saving is the **parse** tier, not the disambiguation
tier — tier 0 of disambiguation cannot fire when the synonyms are built to
defeat it. The disambiguation tier's saving appears in the 55-case suite at 0.0
calls per request. Together the two measurements bracket it: **cost runs from
0.0 to 2.0 model calls per request depending entirely on case mix.**

Latency is the less obvious argument. Rules-only answers in **0.54 seconds**
against hybrid's 5.84 — roughly eleven times — which is an argument for
rules-first that has nothing to do with cost.

Across every model-tier measurement recorded here the model committed **27 times
and was correct 27 times**. No confidently-wrong part number has been observed.

---

## What the evaluation found

The harness exists to find bugs, and it found five that code review had not.

1. **Supersession was modelled as a chain when the catalogue records a branching
   set.** Items carry up to ten replacements with identical dates. The walker was
   silently picking one. It now fetches all replacements per hop, annotates each
   with scope and procurability, follows only when exactly one is both, and
   otherwise returns a branch with every option and stops.

2. **The resolver and the edge builder used different identity rules.** The tool
   judged on RNVC alone while the builder also required an approved RNCC. The
   same number could be identifying in one layer and not the other.

3. **Reference rows were counted instead of distinct items.** Two CAGE
   references to one item read as two items, which interrupted a human to
   disambiguate an item from itself.

4. **Out-of-scope was conflated with not-found.** A default of `False` on
   `procurable` became a confident false claim about an item the system had never
   indexed.

5. **The model fabricated five attributes from a request stating none**, which
   diverted control flow away from a human pause — and later returned the part
   number itself as a specification, which the grounding check passed because the
   number does appear in the request. Both are now caught by the guards above.

### Two measurements that were wrong

**A 97% figure, retracted.** An earlier attribute-discrimination test pasted the
catalogue's recorded value **verbatim** into the request, so the matcher was
finding a string the test itself had inserted. Fixed by paraphrasing. The real
figure is the 5% error above. A conclusion drawn from that run — that the model
was the weakest component — is retracted with it, because the comparison was
against a matcher measured on rigged inputs.

**A green test run that meant nothing.** A failing case passed on re-run with no
code change between them. Putting a model in the control path made the suite
non-deterministic: a green run became weaker evidence than a red one. The guards
are what actually fixed it; pinning temperature did not, because the extraction
model ignores the setting.

Both are recorded rather than deleted. They are the most instructive things in
the repository.

---

## Known limitations

- **The operational layer is simulated.** Plants, inventory and on-hand
  quantities are generated. Labelled throughout, but not real. No claim about
  time saved, cost saved or stockouts avoided is made, because none can be
  measured here.
- **No baseline.** How long a planner currently takes, and how often they quote
  a dead number, are both unmeasured. Any ROI figure would be invented.
- **Three Federal Supply Classes of 643.** The rules are general; the index is
  not.
- **`CRIT_CD` is undecoded** and therefore unused.
- **52.8% of the catalogue has no approved item name.** The system says so
  rather than guessing.
- **Cross-CAGE equivalence is stated as possible, not certain.** Only same-CAGE
  pairs are asserted as fact.
- **The deterministic tier requires a two-token attribute match**, so
  single-word values always fall through to the model or a person.
- **Model-tier commit rate is not reproducible** (see above). The wrong-commit
  rate has been zero in every run, over 27 commits.
- **Not deployed.** It runs in a container or a local venv, not as a service.

---

## Running it

With Docker, which needs only the raw extract on disk:

```bash
docker compose build
docker compose run --rm mro python scripts/build_subset.py        # load the indexed classes
docker compose run --rm mro python scripts/build_master_full.py   # index over all items
docker compose run --rm mro python scripts/build_edges.py         # derive identity edges
docker compose run --rm mro python scripts/build_sim_layer.py     # simulated operational layer
docker compose run --rm mro python scripts/eval_harness.py        # 55-case evaluation
```

Without Docker:

```bash
python -m venv .venv && .venv\Scripts\activate       # Python 3.12
pip install -r requirements.txt
python scripts/build_subset.py
python scripts/build_master_full.py
python scripts/build_edges.py
python scripts/build_sim_layer.py
python scripts/eval_harness.py
```

Model-tier measurements need a `GOOGLE_API_KEY`:

```bash
python scripts/test_vocabulary_gap.py --discover      # no API calls; lists catalogue values
python scripts/test_vocabulary_gap.py                 # ~40 calls
python scripts/benchmark_arms.py                      # ~100 calls
```

Without a key the system still runs: it escalates to a person wherever a model
would have been called. That is the designed failure mode, and the 55-case suite
passes in it.

---

## Sources

- US Defense Logistics Agency, PUB LOG / FLIS public data extract
- FLIS Procedures Manual, DLM 4000.25 series — reference number category and
  variation code semantics
