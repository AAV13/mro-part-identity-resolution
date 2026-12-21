# MRO Part Identity Resolution

An agentic system that answers a maintenance planner's question — *"can I still buy
this part, and if not, what replaces it?"* — against a real defence logistics
catalogue of 17 million catalogued items.

The system resolves a quoted part number to a catalogue item, detects when that
number is historical or the item has been superseded, walks the supersession chain
to something currently procurable, and escalates to a human when the catalogue
genuinely does not settle the question. It is built on a deterministic-first
architecture: rules decide what rules can decide, a language model is called only
on the residue, and a person is interrupted when neither is sufficient.

---

## The problem

Industrial maintenance teams hold spare parts under vendor part numbers. The same
physical item is catalogued under many such numbers, numbers get retired, and items
get superseded — often by several replacements at once. A planner holding a part
number from a ten-year-old drawing has no cheap way to know whether it is still
current.

The public catalogue used here makes that concrete:

| Finding | Figure |
|---|---|
| Catalogued items (NIINs) | 17,046,108 |
| Items with no approved item name | 9,007,325 (52.8%) |
| Part numbers that identify more than one item | 21,808 |
| Part numbers that are historical only | 312,682 (38% of part numbers in scope) |

The last row is the centre of the project. Within the three Federal Supply Classes
indexed here, **38% of part numbers no longer identify a currently-approved item.**
A planner quoting one of them is quoting a dead reference.

### A hypothesis that did not survive

The project began on the assumption that the catalogue would be full of duplicate
items — the same part catalogued twice under different numbers. It is not. Of 6,924
apparent duplicates, only **507** survived the identity rules as high-confidence
same-item pairs: roughly **0.1%**. The agency's own item-reduction programme works.

That result moved the project's centre from deduplication to obsolescence and
currency, which is where the real signal was. It is recorded here rather than
quietly dropped because a negative finding that redirects a project is a finding.

---

## Data provenance

This matters more than anything else in the repository, so it is stated plainly.

**Real data — US Defense Logistics Agency PUB LOG / FLIS public extract.** Item
identification, decoded characteristics, part-number cross-references with
documented semantics, supersession records with dates, and Federal Supply Class
assignment. Nothing in the identity, attribute, or supersession layers is invented.

**Simulated data — the operational layer only.** No public dataset carries plant
inventory, consumption, or demand history, so plants, stock levels, and on-hand
quantities are generated. Every simulated table carries a `sim_` prefix, every tool
that reads one labels its output `SIMULATED`, and the composed answer says so to the
user. The system never presents a simulated stock figure as a real one.

The distinction, in plain terms: the catalogue is a **reference book** and it is
real; the stock figures are a **logbook** and they are not.

### Scope

Three Federal Supply Classes were indexed, chosen for attribute coverage:

| FSC | Class | Items in scope |
|---|---|---|
| 4820 | Valves, nonpowered | 272,294 |
| 3110 | Bearings, antifriction | 137,879 |
| 5331 | O-rings, gaskets, packings | 59,311 |

Loaded tables: 469,484 master records, 1,233,373 decoded attributes, 819,414
part-number references, 39,471 supersession records. A three-column index over all
17,046,108 items is loaded separately so that supersession chains leaving the
indexed classes can still be named rather than reported as missing.

---

## Identity rules

Part-number equivalence is decided by FLIS reference codes, not by string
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

Three classes of false positive were found and excluded, each costing real edges:

1. **Descriptive text in part-number fields.** A single value of
   `NSNSPECIFICV22AE1107CENGINE` produced 351 spurious equivalence edges.
2. **Short pure-numeric bearing designations.** `5207` and `6306` are size
   designations shared across manufacturers, not identities.
3. **Specification numbers covering families.** A spec number names a family of
   items, not one item; any number appearing against more than 20 items is treated
   as a specification rather than an identity.

Resulting edges: 3,236 same-as (507 same-CAGE, 2,729 cross-CAGE), 48,254 ambiguous,
39,471 superseded, 312,682 historical-only part numbers, 3,560 not-procurable.

Cluster sizes after the guards: 3,264 items linked to one other, 666 to two, 295 to
three-to-five, 100 to six-to-twenty, and **none above twenty** — the signature of
rules that are no longer collapsing unrelated items together.

**One code is deliberately unused.** `CRIT_CD` has no entry in the catalogue's own
dictionary. Its values are usable as a feature but cannot justify a rule, so no rule
reads it.

---

## Architecture

```
request text
     |
   parse  ──── catalogue-oracle span matching; model fallback only if no span resolves
     |
  resolve  ─── reference codes decide: resolved / multiple / historical / ambiguous
     |
     ├── multiple ──> disambiguate ── tier 0: deterministic attribute match
     |                              ── tier 1: language model comparison
     |                              ── tier 2: interrupt(), a human decides
     |
   enrich  ──── supersession walk, equivalents, stock (simulated)
     |
  validate  ─── six checks; two of them block
     |
     ├── fail ──> escalate (named reason)
     └── pass ──> compose answer
```

Built as a LangGraph `StateGraph` with typed state, conditional edges, and
`InMemorySaver` checkpointing. The human pause is a real `interrupt()` — the graph
suspends, the decision is surfaced with all candidates and their recorded
attributes, and `Command(resume=...)` continues the same run.

Catalogue access is an MCP server exposing six read-only tools: `resolve_part_number`,
`get_part`, `find_equivalents`, `walk_supersession`, `check_stock`, `search_parts`.
Read-only is enforced at the connection, not by convention.

### Why deterministic-first

Three tiers, cheapest first. The deterministic tier matches recorded attribute
values against the request text — order-insensitive, two-token minimum — and costs
no model call. Measured over 65 decisions it resolved correctly in all but three
cases: **5% error, reproduced across two independent runs.**

The model tier is called only when no rule fires. The human tier is reached only
when neither rule nor model commits.

Consequence, measured on the 55-case harness: **0.0 model calls per request** across
the evaluation set. The model is a residue handler, not the engine.

---

## Evaluation

`scripts/eval_harness.py` — 55 cases across 11 populations, with expectations
derived from the catalogue rather than written by hand:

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

### What the evaluation found

The harness exists to find bugs, and it found four that code review had not.

1. **Supersession was modelled as a chain when the catalogue records a branching
   set.** Items carry up to ten replacements with identical dates. The walker was
   silently picking one. It now fetches all replacements per hop, annotates each
   with scope and procurability, follows only when exactly one is both, and
   otherwise returns a branch with every option and stops.

2. **The resolver and the edge builder used different identity rules.** The tool
   judged on RNVC alone while the builder also required an approved RNCC. The same
   part number could be identifying in one layer and not the other.

3. **Reference rows were counted instead of distinct items.** Two CAGE references to
   one item read as two items, which interrupted a human to disambiguate an item
   from itself.

4. **Out-of-scope was conflated with not-found.** A default of `False` on
   `procurable` became a confident false claim about an item the system had never
   indexed. The two are now distinct statuses, and an out-of-scope item is named
   with its item name and class rather than denied.

A fifth was found in the model tier: **the model fabricated five attributes from a
request that stated none**, which diverted control flow away from a human pause.
Fixed with an explicit prompt constraint plus a grounding check that drops any
value not present in the source text.

### A measurement that was wrong

An earlier run of the attribute-discrimination test reported 97% accuracy on the
deterministic tier. That figure was an artifact and is retracted.

The test constructed each request by pasting the catalogue's recorded attribute
value **verbatim** into the request text. The matcher was therefore finding a string
the test itself had inserted. Fixed by paraphrasing — reversing token order — so the
matcher has to survive wording it has not seen. The real figure is the 5% error
above.

A conclusion drawn from that run — that the language model was the weakest
component — is retracted with it, because the comparison was against a matcher
measured on rigged inputs.

This is recorded rather than deleted because the error is the most instructive thing
in the repository.

---

## Known limitations

- **The operational layer is simulated.** Plants, inventory, and on-hand quantities
  are generated. Labelled throughout, but not real.
- **Three Federal Supply Classes of 643.** The rules are general; the index is not.
- **`CRIT_CD` is undecoded** and therefore unused.
- **52.8% of the catalogue has no approved item name.** The system says so rather
  than guessing a name.
- **Cross-CAGE equivalence is stated as possible, not certain.** Only same-CAGE
  pairs are asserted as fact.
- **The deterministic tier requires a two-token attribute match**, so single-word
  attribute values always fall through to the model or a human.
- **Model-tier accuracy is not yet measured at scale.** Free-tier quota limits made
  repeated hundred-case runs impractical; the tier is exercised and proven to
  function, but its error rate is not established.

---

## Running it

```bash
python -m venv .venv && .venv\Scripts\activate       # Python 3.12
pip install -r requirements.txt

python scripts/build_subset.py                       # load the indexed classes
python scripts/build_master_full.py                  # three-column index over all items
python scripts/build_edges.py                        # derive identity edges
python scripts/build_sim_layer.py                    # generate the simulated operational layer

python scripts/eval_harness.py                       # 55-case evaluation
python scripts/test_attribute_cases.py               # deterministic-tier measurement
```

A `GOOGLE_API_KEY` enables the model tier. Without one the system still runs: it
escalates to a human wherever a model would have been called.

---

## Sources

- US Defense Logistics Agency, PUB LOG / FLIS public data extract
- FLIS Procedures Manual, DLM 4000.25 series — reference number category and
  variation code semantics
