# MRO Part-Identity Resolution

Given a part number from a maintenance request, determine whether it is current,
which catalogue item it actually refers to, what replaced it if it has been
superseded, and whether it can still be procured — checking every claim against
recorded data and escalating to a person when the evidence does not support a
conclusion.

Built on the US Defense Logistics Agency's public FLIS catalogue: 17,046,108 real
items, with identity decided by the Federal Catalog System's own published
reference-number semantics rather than by string similarity.

---

## The problem

Industrial maintenance organisations hold tens of thousands of spare parts whose
records are, almost universally, a mess. Three facts from the catalogue this
system runs on:

| Finding | Figure |
|---|---|
| Items with no approved item name — the field literally reads `UNKNOWN` | **9,007,325 (52.8%)** |
| Part numbers that are no longer the current reference for their item | **312,682 of 818,513 (38%)** |
| Part numbers the catalogue itself flags as unable to identify an item | **48,254 pairs** |

The consequence is familiar: you order a part that was discontinued two years
ago, and you find out when a machine is already down. Or you buy something you
already hold under a different stock number.

The hard question is not *where do I buy this*. It is **"is this number still
valid, and what does it actually refer to?"**

### Why string matching fails

This system indexes three Federal Supply Classes, chosen because they represent
three genuinely different matching regimes:

| FSC | Family | Items | Why this class |
|---|---|---|---|
| 4820 | Valves, nonpowered | 272,294 | 5,775 distinct item names — text-rich, descriptive |
| 3110 | Bearings, antifriction | 137,879 | Dimensional matching: bore, OD, width, tolerance class |
| 5331 | O-rings | 59,311 | **93 distinct names across 59,311 items** |

That last row is the point. Fifty-nine thousand items sharing ninety-three names
means description similarity provably cannot separate them — only recorded
characteristics can. A system that works on valves and fails on O-rings has not
solved the problem.

---

## Data provenance

**This matters more than anything else in the README, so it is here rather than
at the bottom.**

### Real — US Federal Logistics Information System (PUB LOG, public release)

| Table | Rows | Source segment |
|---|---|---|
| `part_master` | 469,484 | Identification — FSC, NIIN, item name, cancellation |
| `part_master_full` | 17,046,108 | Identification — three-column index over the whole catalogue |
| `part_characteristics` | 1,233,373 | Characteristics — decoded attribute/value pairs |
| `part_reference` | 819,414 | Reference — part number, CAGE code, reference codes |
| `part_flags` | 469,484 | Identification — criticality, hazmat, source of supply |
| `edge_superseded` | 39,471 | Cancelled NIIN — replacements with effective dates |
| `ref_codes` | 36,497 | P_HELP — the code dictionary |

### Simulated — generated, and labelled as such in every response

| Table | Rows | Note |
|---|---|---|
| `sim_plant` | 3 | Three sites |
| `sim_stocked_part` | 3,594 | Seeded so every failure mode appears in stock |
| `sim_inventory` | 5,850 | Quantities, bins, lead times |

No public source publishes inventory or consumption history — that is proprietary
by definition. Every simulated table carries a `sim_` prefix so the boundary is
visible in any query, and `check_stock` returns `"data_source": "SIMULATED"` on
every call so provenance travels with the data into the answer.

**No demand forecasting layer was built.** Forecasting invented demand would
measure nothing.

### Scope boundary

Attributes and inventory are indexed for 469,484 of 17,046,108 items (2.8%).
Supersession chains frequently point outside that subset. The system reports this
explicitly — *"replacement item X is GASKET (FSC 5330), which exists in the
federal catalogue but outside the classes this system indexes"* — rather than
reporting an unknown item.

---

## How identity is decided

Not by a tuned similarity threshold. By the reference-number semantics the
Federal Catalog System publishes, decoded from the catalogue's own dictionary:

| Rule | Condition | Source definition |
|---|---|---|
| **Same item** | `RNVC = 2` and `RNCC ∈ {3,5,2,1,8}` | RNCC 5: *"represents the same item of production or supply to which the NSN has been assigned"* |
| **Ambiguous** | `RNVC = 1` | *"does not identify an item of production without the use of additional information"* |
| **Historical** | `RNVC = 9` or `RNCC = E` | *"was the design control reference… now inactive, superseded, cancelled, obsolete or discontinued"* |
| **Excluded** | `RNCC ∈ {C,D,7,4,6,A}` | RNCC D: *"will not be used in item-of-supply determination"*. RNCC 7: *"not item identifying"* |

Three classes of false positive were found by inspecting the largest clusters and
excluded by a rule each:

1. **Descriptive text in part-number fields.** `NSNSPECIFICV22AE1107CENGINE`
   generated 351 spurious edges — 5% of the initial graph — from one string.
2. **Industry type designations.** `5207`, `6306`, `1305` — SKF's 6306 and FAG's
   6306 are different stock items sharing a designation.
3. **Specification numbers.** 183 numbers covering families of parts rather than
   single items, retained as a separate relationship type.

Surviving equivalences are tiered by owning organisation, because a manufacturer
part number belongs to one company:

| Tier | Edges | Interpretation |
|---|---|---|
| `same_cage` | 507 | Same company, same number, two stock numbers — a real duplicate |
| `cross_cage` | 2,729 | Different companies — likely a shared designation; reported as unverified |

**6,924 apparent duplicates → 507 high-confidence. A 0.1% duplicate rate**, which
confirms that DLA's item-reduction process works as designed. The finding
contradicted the project's starting hypothesis.

---

## Architecture

Deterministic core, model at the edges. **The model never decides identity and
never produces a number.**

```
request
   ↓
parse ─────────────── model (free text only) or token heuristic
   ↓
resolve ───────────── SQL: reference-number rules
   ↓
   ├── resolved / historical ──→ enrich
   ├── ambiguous / multiple ───→ disambiguate ──→ enrich
   └── not found / spec ───────→ escalate
                                    ↑
enrich ────────────── SQL: supersession, equivalents, stock
   ↓
validate ──────────── SQL: existence, scope, procurability, grounding
   ↓
   ├── pass ──→ compose ──→ END
   └── fail ──→ escalate ──→ END
```

Implemented as a LangGraph `StateGraph` with typed state, checkpointing, and
`interrupt()` for human decisions — a run pauses on an uncertain equivalence and
resumes from that exact checkpoint once a person answers.

Tools are exposed through an **MCP server** (`mro_mcp_server.py`, six read-only
tools), so the same catalogue is callable from any MCP client. Nothing writes.

### Where the model is used, and where it is not

| Task | Handled by |
|---|---|
| Deciding whether two part numbers mean the same item | **SQL** — published reference codes |
| Comparing dimensions and pressure ratings | **SQL** — arithmetic |
| Walking supersession chains | **SQL** — recursive lookup with cycle detection |
| Checking procurability, existence, scope | **SQL** — deterministic validator |
| Reading a part number out of free-form prose | Model |
| Weighing recorded attributes against a requester's description | Model |

---

## Evaluation

55 cases across 11 populations, with expected outcomes **derived from the
catalogue rather than hand-written**. Case selection is hash-ordered, so a score
change between runs is a regression rather than sampling noise.

```
population                   n  terminal   pause  ground  phrase   tools   llm
fabricated                   5      5/5    5/5    5/5    5/5     1.0   0.0
spec_number                  5      5/5    5/5    5/5    5/5     1.0   0.0
clean_resolve                5      5/5    5/5    5/5    5/5     7.0   0.0
superseded_in_scope          5      5/5    5/5    5/5    5/5     7.0   0.0
superseded_out_of_scope      5      5/5    5/5    5/5    5/5     5.0   0.0
supersession_branch          5      5/5    5/5    5/5    5/5     2.0   0.0
ambiguous                    5      5/5    5/5    5/5    5/5     8.0   0.0
duplicate                    5      5/5    5/5    5/5    5/5     9.4   0.0
not_procurable               5      5/5    5/5    5/5    5/5     6.0   0.0
no_attributes                5      5/5    5/5    5/5    5/5     7.0   0.0
parse_prose                  5      5/5    5/5    5/5    5/5     7.0   0.0
TOTAL                       55    55/55  55/55  55/55  55/55     5.5   0.0
```

Four scored dimensions:

- **terminal** — did the run end where the catalogue says it should
- **pause** — did it stop for a person *exactly* when it should have. Pausing
  unnecessarily counts as a failure, since needless interruption is the cost a
  system like this is supposed to avoid
- **grounding** — every NIIN quoted in an answer must be one the run actually
  retrieved. A nine-digit number appearing in output that was never fetched is a
  fabrication
- **cost** — tool and model calls per case

**Headline: 55/55 at 0.0 model calls.** The reference-number rules and the
deterministic validator handle every case in the suite. The model is reserved for
the two tasks that are genuinely linguistic.

---

## What the evaluation found

The harness exists to find defects, and it found four real ones:

1. **Supersession was modelled as a chain when it is a branching set.** Items
   carry up to **ten** recorded replacements, frequently with identical effective
   dates. The walker was silently picking one and presenting it as the answer. It
   now follows a branch only when exactly one option is both indexed and
   procurable, and otherwise escalates with every option listed.

2. **The resolver and the edge builder used different identity rules.** The tool
   judged on `RNVC` alone while the edge builder also required an approved
   `RNCC`. Two components disagreeing about the same concept.

3. **Reference rows were counted instead of distinct items.** Two manufacturer
   references to the same part read as two parts, so the system interrupted a
   person to disambiguate an item from itself.

4. **Out-of-scope was conflated with non-existent**, which let a default `False`
   become a false claim that an item was not procurable when nothing was known
   about it either way.

Two of my own test expectations were also wrong — about multi-hop chains, and
about what "ambiguous" means when an identifying record sits alongside a weak
one. Both corrected against the data.

---

## Known limitations

Stated plainly, because a reviewer will find them anyway:

- **The model path has been written but not executed.** `parse_request` and
  `disambiguate` contain model code that has never run; all results above are
  from the deterministic path. The three-arm cost benchmark (rules-only /
  all-LLM / hybrid) is therefore incomplete — only the hybrid arm has numbers.
- **No hybrid retrieval layer.** `search_parts` is a labelled lexical baseline
  that fails by construction on FSC 5331. Dense and reranked retrieval over
  characteristics is designed but not built.
- **The fallback parser cannot handle part numbers containing spaces** —
  `32813 143 1/2XR PC 3 3.00IN` is one real item. Separating prose from a
  space-containing part number is the model's job, and the harness scores parsing
  separately so this limitation is visible rather than hidden.
- **Inventory is simulated.** See provenance above.
- **Criticality codes are undecoded.** `CRIT_CD` is populated on 44% of items but
  has no entry in the catalogue's code dictionary, so it can serve as a model
  feature but cannot drive a rule.
- **Observability is an in-state trace**, not an external tracing backend.

---

## Running it

```bash
python -m venv .venv && .venv/Scripts/activate     # Python 3.12
pip install -r requirements.txt

# FLIS extracts from the DLA FOIA Reading Room go in data/raw/flis/
python scripts/build_subset.py          # filter to the three target classes
python scripts/build_master_full.py     # full-catalogue index
python scripts/build_edges.py           # identity rules and derived edges
python scripts/build_sim_layer.py       # simulated plants and inventory

python scripts/run_resolver.py          # eight illustrative cases
python scripts/eval_harness.py          # the scored suite
```

FLIS data is not redistributed here. Download it from the
[DLA PUB LOG FOIA Reading Room](https://www.dla.mil/Information-Operations/Services/Applications/PUB-LOG/):
Identification, Characteristics, Reference, Management, H-Series.

---

## Sources

- Federal Logistics Information System (FLIS), Defense Logistics Agency — PUB LOG
  public release
- Reference number category and variation code definitions — `P_HELP` dictionary,
  PUB LOG Identification extract
- Ryabinin et al., *Automating Information Extraction and Retrieval for
  Industrial Spare Parts Pooling* — arXiv:2606.03367, prior art for spare-parts
  retrieval
