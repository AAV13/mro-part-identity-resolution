"""
Part-number resolution agent as an explicit LangGraph state machine.

Design principle: the model never decides identity and never produces a
number. Identity comes from the catalogue standard's reference-number codes,
executed in SQL. The model is used only where the task is genuinely
linguistic - reading a free-text request, and weighing recorded attributes
against what a requester described.

The graph runs with no LLM configured. In that mode the parse and
disambiguate nodes degrade to deterministic behaviour and the run escalates
rather than guessing, which is the correct failure mode.

Tools are imported directly rather than called over MCP: the MCP server
exists for external clients, while the agent and the tools are one process.
"""

import os                                               # to look for an API key without requiring one
import re                                               # part number extraction in the no-LLM parse path
import sys                                              # to put the tool module on the import path
from typing import TypedDict, Optional                  # typed state is the point of using LangGraph over ad-hoc code

sys.path.insert(0, "scripts")                           # so the MCP server module can be imported as a library
import mro_mcp_server as tools                          # the read-only tool layer built in session 2
import logging                                          # the Google SDK and httpx log every call at INFO by default
import logging                                          # the Google SDK configures a root handler at INFO
logging.getLogger().setLevel(logging.WARNING)           # raise the root level, which the SDK's handler inherits
for _noisy in ("httpx", "google_genai", "google.genai", "httpcore"):     # belt and braces across SDK versions
    logging.getLogger(_noisy).setLevel(logging.WARNING) # each one logs a line per request at INFO              # suppresses one HTTP line per model call
from langgraph.graph import StateGraph, START, END       # the graph primitives
from langgraph.checkpoint.memory import InMemorySaver    # durable-enough state for development; swap for Sqlite in production
from langgraph.types import interrupt                    # pauses the run so a person can answer

INDEXED = "4820, 3110, 5331"                            # the supply classes this system indexes in detail


# ---------------------------------------------------------------------------
# State. Everything the run accumulates, declared up front. This is the
# difference between a graph and a pile of functions: at any checkpoint the
# entire run is one inspectable dict.
# ---------------------------------------------------------------------------
class ResolveState(TypedDict, total=False):
    raw_request: str                                    # what the requester actually wrote
    part_number: Optional[str]                          # the number extracted from it
    described_attributes: dict                          # any attributes the requester mentioned, for disambiguation

    resolution: dict                                    # the full return from resolve_part_number
    status: Optional[str]                               # its status field, lifted out for routing
    candidates: list                                    # items the number could refer to

    chain: list                                         # supersession hops, if any
    current_niin: Optional[str]                         # the live item at the end of the chain
    equivalents: list                                   # other stock numbers for the same item
    stock: dict                                         # simulated inventory for the resolved item

    validation: dict                                    # deterministic checks and their results
    answer: Optional[str]                               # the composed response
    escalation_reason: Optional[str]                    # set when the run cannot safely conclude
    paused: bool                                        # True when the run needed a human decision

    trace: list                                         # ordered log of every node and tool call
    tool_calls: int                                     # counted so cost and latency can be attributed
    llm_calls: int                                      # counted separately: this is the number the benchmark compares
    disambiguation_choice: Optional[str]                # what disambiguate selected, before enrichment moves on

def _log(state: ResolveState, message: str) -> list:    # helper so every node logs in the same shape
    return state.get("trace", []) + [message]           # returns a new list rather than mutating, keeping state immutable


def _get_llm():                                         # lazy loader so the module imports with no provider installed
    if not os.environ.get("GOOGLE_API_KEY"):            # no key means no model, which is a supported mode
        return None                                     # callers branch on None rather than catching an exception
    try:                                                # the provider package is optional
        from langchain_google_genai import ChatGoogleGenerativeAI       # imported here, not at module level
        return ChatGoogleGenerativeAI(model="gemini-3.5-flash-lite")    # temperature omitted: this family ignores it
    except ImportError:                                 # key present but package missing
        return None                                     # degrade rather than crash

def _text(message) -> str:                              # normalises a model reply to plain text
    """Recent LangChain versions return .content as a list of content blocks
    rather than a string. Both forms occur across providers and versions, so
    every call site goes through here instead of assuming one shape."""
    content = message.content                           # may be a string or a list
    if isinstance(content, str):                        # the older, simpler shape
        return content                                  # nothing to flatten
    parts = []                                          # accumulate the text of each block
    for block in content:                               # blocks may be plain strings or dicts
        if isinstance(block, str):                      # some providers emit bare strings
            parts.append(block)
        elif isinstance(block, dict):                   # the usual shape: {"type": "text", "text": ...}
            parts.append(block.get("text") or block.get("content") or "")   # tolerate either key
    return "".join(parts)                               # one string, which is what the callers expect

# ---------------------------------------------------------------------------
# Node 1: parse. With a model, pull the part number and any attributes out of
# free text. Without one, fall back to a token heuristic that requires a
# digit, because English words would otherwise win on length alone.
# ---------------------------------------------------------------------------
# Words that can out-length a real part number in a short request. Checked
# as whole tokens rather than stripped as prefixes, which is what broke the
# previous attempt: "Need part X" lost only "Need" and kept "part X".
STOPWORDS = {"NEED", "PART", "PARTS", "FOR", "THE", "AND", "WITH", "PLEASE",
             "URGENT", "SEND", "LOOKING", "REPLACEMENT", "SPARE", "ORDER"}


def parse_request(state: ResolveState) -> dict:
    if state.get("part_number"):                        # caller supplied it directly, so parsing is unnecessary
        return {"described_attributes": state.get("described_attributes") or {},
                "trace": _log(state, f"parse_request: supplied directly -> {state['part_number']}"),
                "llm_calls": state.get("llm_calls", 0)} # no model call, and no heuristic either

    raw = state["raw_request"]                          # the requester's text

    # Build candidate spans of one to three consecutive tokens, then test each
    # against the catalogue. A regex cannot know where a part number ends -
    # "114 3/4IN" is one number and a token-splitting pattern yields "3/4IN" -
    # but the catalogue can decide: the longest span it recognises is correct.
    # Catalogue lookups are cheap, so this also removes the model from the
    # common path entirely.
    words = raw.split()                                 # token order matters, so split on whitespace
    spans = []                                          # (length_in_chars, span_text)
    for start in range(len(words)):                     # every starting position
        for size in (3, 2, 1):                          # three-token spans down to one
            if start + size > len(words):               # span would run past the end of the request
                continue
            span = " ".join(words[start:start + size]).strip(".,;:")      # strip sentence punctuation
            if len(span) < 3:                           # too short to be a part number
                continue
            if not any(c.isdigit() for c in span):      # a part number contains a digit; prose does not
                continue
            if span.upper() in STOPWORDS:               # a request word that happens to contain a digit
                continue
            spans.append((len(span), span))             # keep it as a candidate

    spans = sorted(set(spans), reverse=True)[:12]       # dedupe, longest first, and cap the lookups
    pn = None                                           # the first span the catalogue recognises
    for _, span in spans:                               # longest candidate tried first
        if tools.resolve_part_number(span)["status"] != "not_found":
            pn = span                                   # the catalogue recognises this span
            break                                       # longest match wins, so stop

    if pn:                                              # a span resolved, so no model is needed
        return {"part_number": pn,
                "described_attributes": {},             # extracted lazily in disambiguate, only if required
                "trace": _log(state, f"parse_request: span match -> {pn} ({len(spans)} spans tested)"),
                "tool_calls": state.get("tool_calls", 0) + len(spans),       # catalogue lookups, not model calls
                "llm_calls": state.get("llm_calls", 0)} # unchanged: nothing was called

    llm = _get_llm()                                    # only now is a model worth paying for
    if llm is None:                                     # no model available and nothing resolved
        return {"part_number": None,
                "described_attributes": {},
                "trace": _log(state, f"parse_request: no span resolved ({len(spans)} tested), no model configured"),
                "tool_calls": state.get("tool_calls", 0) + len(spans),
                "llm_calls": state.get("llm_calls", 0)}

    prompt = (                                          # extraction only; the model is told not to interpret
        "Extract the part number from this maintenance request. Reply as JSON "
        "with the key 'part_number'. The number must appear verbatim in the "
        "text; if none is present, use null.\n\n"
        "Part numbers in this catalogue may contain spaces, slashes and dots, "
        "and often carry a size suffix. Capture the complete number exactly as "
        "written - '114 3/4IN' is one part number, not '114'. Do not stop at "
        "the first space.\n\n"
        f"Request: {raw}"
    )
    reply = _text(llm.invoke(prompt))                   # a single call, on the minority path
    import json                                         # imported locally since it is only needed here
    start, end = reply.find("{"), reply.rfind("}")      # locate the JSON object in the reply
    try:                                                # model output is untrusted and may not be valid JSON
        parsed = json.loads(reply[start:end + 1]) if start >= 0 and end > start else {}
        pn = parsed.get("part_number")                  # may legitimately be null
    except Exception:                                   # malformed JSON is a parse failure, not a crash
        pn = None                                       # fall through to escalation downstream

    if pn and pn.lower() not in raw.lower():            # a number not present in the text was invented
        pn = None                                       # grounding check, same principle as elsewhere

    return {"part_number": pn,
            "described_attributes": {},                 # extracted lazily in disambiguate, only if required
            "trace": _log(state, f"parse_request: llm fallback -> {pn}"),
            "tool_calls": state.get("tool_calls", 0) + len(spans),
            "llm_calls": state.get("llm_calls", 0) + 1} # one call, and only because no span resolved

# ---------------------------------------------------------------------------
# Node 2: resolve. Pure lookup against the identity rules. No model.
# ---------------------------------------------------------------------------
def resolve_identity(state: ResolveState) -> dict:
    pn = state.get("part_number")                       # may be None if parsing found nothing

    if not pn:                                          # nothing to look up
        return {"status": "no_part_number",
                "resolution": {},
                "candidates": [],
                "trace": _log(state, "resolve_identity: no part number in request")}

    res = tools.resolve_part_number(pn)                 # the deterministic classifier built in session 2
    return {"resolution": res,
            "status": res["status"],                    # lifted out so the router reads one field
            "candidates": res.get("identifying_matches", []) or res.get("weak_matches", []),
            "trace": _log(state, f"resolve_identity: {pn} -> {res['status']}"),
            "tool_calls": state.get("tool_calls", 0) + 1}


# ---------------------------------------------------------------------------
# Router. Conditional edges, not a node: it only reads state and names the
# next step, so the branching logic stays visible in the graph definition.
# ---------------------------------------------------------------------------
def route_after_resolve(state: ResolveState) -> str:
    status = state.get("status")                        # set by resolve_identity

    if status == "resolved":                            # exactly one item identified
        return "enrich"                                 # the clean path
    if status == "historical_only":                     # the number is retired; the chain is the answer
        return "enrich"                                 # same path: enrich walks the chain
    if status in ("ambiguous", "multiple_matches"):     # the number cannot settle which item is meant
        return "disambiguate"                           # attempt attribute-based narrowing
    return "escalate"                                   # not_found, specification_number, no_part_number


# ---------------------------------------------------------------------------
# Node 3: enrich. Walks the supersession chain, finds equivalents, checks
# stock. Three deterministic tool calls, no model.
# ---------------------------------------------------------------------------
def enrich(state: ResolveState) -> dict:
    chosen = state.get("current_niin")                  # set when disambiguate already picked an item
    cands = state.get("candidates") or []               # the items identified upstream
    hist = state.get("resolution", {}).get("historical_matches") or []   # retired references, used when nothing current matched
    niin = chosen or (cands[0]["NIIN"] if cands else
                      hist[0]["NIIN"] if hist else None)        # prefer an explicit choice, then current, then historical

    if not niin:                                        # nothing to enrich against
        return {"trace": _log(state, "enrich: no NIIN to enrich"),
                "escalation_reason": "no item to enrich"}

    chain = tools.walk_supersession(niin)               # follow replacements to the current item
    if chain.get("branch"):                             # several replacements recorded and no single preferred one
        b = chain["branch"]                             # the undecided hop
        opts = ", ".join(f"{o['niin_to']} ({'indexed' if o['in_scope'] else 'other class'}, "
                         f"{'procurable' if o['procurable'] else 'not procurable'})" for o in b["options"][:6])
        return {"chain": chain["chain"],                # whatever was followed before the branch
                "current_niin": b["from"],              # the item the decision concerns
                "escalation_reason": (f"item {b['from']} has {b['option_count']} recorded replacements and no single "
                                      f"preferred one: {opts}. A person must choose."),
                "trace": _log(state, f"enrich: branch at {b['from']} with {b['option_count']} options - cannot decide"),
                "tool_calls": state.get("tool_calls", 0) + 1}

    current = chain["current_item"]                     # what the requester should actually order
    equivalents = tools.find_equivalents(current)       # other stock numbers for the same physical item
    stock = tools.check_stock(current)                  # simulated inventory for it

    return {"chain": chain["chain"],
            "current_niin": current,
            "equivalents": equivalents["equivalents"],
            "stock": stock,
            "trace": _log(state, f"enrich: {niin} -> {current} "
                                 f"({chain['hops']} hops, {equivalents['equivalent_count']} equivalents, "
                                 f"{stock['total_on_hand']} on hand)"),
            "tool_calls": state.get("tool_calls", 0) + 3}       # three tool calls attributed to this node


# ---------------------------------------------------------------------------
# Node 4: disambiguate. The one place a model earns its cost - weighing
# recorded attributes against what a requester described. Without a model, or
# when the attributes do not separate the candidates, the run pauses for a
# person rather than picking.
# ---------------------------------------------------------------------------
def _deterministic_match(raw_request: str, enriched: list):
    """Try to settle a disambiguation without the model.

    Matches RECORDED values against the REQUEST TEXT, not stated values
    against the records. The direction matters: the request is ground truth,
    while the model's extraction is an interpretation that was observed
    decomposing composite values - "OVERALL  STEEL" arriving as a bare
    "steel" - which then matched unrelated attributes on the wrong item.
    Matching this way removes the model from the decision entirely.

    Where several candidates match, the longest matching recorded value wins,
    because a longer phrase present verbatim in the request is more specific
    evidence. A tie means neither is more specific, so the case is handed on
    rather than guessed.

    An earlier version matched the model's extracted values against records,
    and a token-overlap tier sat beneath it. Both produced confident wrong
    answers and were removed.

    Returns (niin, reason) when one candidate is identified, else (None, None).
    """
    text = " ".join(raw_request.lower().split())        # normalised request: one space between tokens

    best = []                                           # (length, niin, value) for every recorded value found in the request
    for c in enriched:                                  # check each candidate independently
        for recorded in c["attributes"].values():       # against each recorded value separately
            value = " ".join(str(recorded).strip().lower().split())       # collapse FLIS double spacing
            if len(value) < 4:                          # very short values collide with ordinary words
                continue                                # not enough signal to be evidence
            if value in text:                           # the requester wrote this recorded value verbatim
                best.append((len(value), c["niin"], value))               # record it with its specificity

    if not best:                                        # nothing recorded was stated
        return None, None                               # hand it on

    best.sort(reverse=True)                             # longest matching value first: most specific evidence
    top_len = best[0][0]                                # the length of the most specific match
    leaders = {niin for ln, niin, _ in best if ln == top_len}             # every candidate tied at that length

    if len(leaders) == 1:                               # one candidate holds the most specific match
        return best[0][1], f"request states '{best[0][2]}', recorded on this item"

    return None, None                                   # tied on specificity: not ours to break

def disambiguate(state: ResolveState) -> dict:
    cands = state.get("candidates") or []               # the competing items

    enriched = []                                       # candidates with their recorded attributes attached
    for c in cands[:8]:                                 # cap at eight: beyond that, a person should decide anyway
        part = tools.get_part(c["NIIN"])                # pull the master record and attributes
        enriched.append({"niin": c["NIIN"],
                         "item_name": c.get("ITEM_NAME"),
                         "attribute_count": part.get("attribute_count", 0),
                         "attributes": {a["attribute"]: a["value"] for a in part.get("attributes", [])}})

    # Deterministic matching runs first and reads the raw request directly, so
    # it needs no extraction. Attributes are pulled only if this fails, which
    # puts the model cost on the minority of cases that actually need it.
    picked, why = _deterministic_match(state["raw_request"], enriched)
    if picked:                                          # a rule settled it: no model call and no pause
        return {"candidates": [c for c in cands if c["NIIN"] == picked],
                "current_niin": picked,
                "disambiguation_choice": picked,
                "paused": False,                        # no human was interrupted
                "trace": _log(state, f"disambiguate: resolved deterministically by {why} -> {picked}"),
                "tool_calls": state.get("tool_calls", 0) + len(enriched)}

    llm = _get_llm()                                    # may be None

    if llm is None:                                     # nothing deterministic worked and no model available
        choice = interrupt({                            # pause the run and surface the decision to a person
            "question": "Which item does this request refer to?",
            "request": state["raw_request"],
            "candidates": enriched,
            "reason": "no deterministic match and no model configured",
        })
        return {"current_niin": choice,
                "disambiguation_choice": choice,
                "candidates": [c for c in cands if c["NIIN"] == choice],
                "paused": True,
                "trace": _log(state, f"disambiguate: escalated to human -> {choice}"),
                "tool_calls": state.get("tool_calls", 0) + len(enriched)}

    described = state.get("described_attributes") or {} # may be present if a caller supplied it
    extraction_calls = 0                                # counted separately, since this call is conditional
    dropped = 0                                         # fabricated values caught by the grounding check

    if not described:                                   # extract now, on the minority path that needs it
        ex_prompt = (                                   # same grounding discipline as the parse node
            "List the technical attributes this maintenance request states "
            "about the part - material, dimensions, pressure or temperature "
            "rating, media, thread or connection type, load direction, shape "
            "or style. Reply as JSON mapping attribute name to value. Every "
            "value must appear verbatim in the text. If the request states no "
            "attributes, reply with an empty object.\n\n"
            f"Request: {state['raw_request']}"
        )
        import json                                     # local import, as elsewhere
        raw_reply = ""                                  # kept for the drop count below
        try:                                            # untrusted output
            raw_reply = _text(llm.invoke(ex_prompt))    # one call
            s, e = raw_reply.find("{"), raw_reply.rfind("}")             # locate the JSON object
            described = json.loads(raw_reply[s:e + 1]) if s >= 0 and e > s else {}
        except Exception:                               # malformed output means no attributes, not a crash
            described = {}
        extraction_calls = 1                            # one model call attributable to this node

        # Grounding check. The model was observed fabricating attributes from a
        # request stating none, which diverts control flow. Drops are counted
        # rather than silent, so the rate of false rejection can be measured
        # against the rate of fabrication instead of assumed.
        low = state["raw_request"].lower()              # one lowercase copy for substring checks
        before = len(described)                         # how many the model returned
        described = {k: v for k, v in described.items()
                     if v and str(v).lower() in low}    # keep only values present in the source text
        dropped = before - len(described)               # the figure worth watching

    if not described:                                   # nothing stated, so there is nothing to compare on
        choice = interrupt({                            # pause rather than let the model guess
            "question": "Which item does this request refer to?",
            "request": state["raw_request"],
            "candidates": enriched,
            "reason": "no deterministic match and no attributes stated in the request",
        })
        return {"current_niin": choice,
                "disambiguation_choice": choice,
                "candidates": [c for c in cands if c["NIIN"] == choice],
                "paused": True,
                "trace": _log(state, f"disambiguate: no attributes to match on"
                                     + (f" ({dropped} dropped as ungrounded)" if dropped else "")
                                     + f" -> human chose {choice}"),
                "llm_calls": state.get("llm_calls", 0) + extraction_calls,
                "tool_calls": state.get("tool_calls", 0) + len(enriched)}

    prompt = (                                          # the model compares, it does not invent
        "A maintenance requester described a part. Below are catalogue items "
        "that share the quoted part number, with their recorded attributes. "
        "Decide which item the request refers to. Reply with the NIIN alone, "
        "or the word UNCERTAIN if the recorded attributes do not settle it. "
        "Do not choose on the basis of anything not recorded below.\n\n"
        "Note on the catalogue: material values are often scoped to a "
        "sub-component rather than the whole item, so 'SEAT  ALUMINUM' means "
        "the seat is aluminium. Judge accordingly.\n\n"
        f"Requester described: {described}\n\n"
        f"Candidates: {enriched}"
    )
    reply = _text(llm.invoke(prompt)).strip()           # a single comparison call
    valid = {c["niin"] for c in enriched}               # the model may only return a NIIN that was offered

    if reply not in valid:                              # covers both UNCERTAIN and any hallucinated value
        choice = interrupt({                            # same pause as the paths above
            "question": "Which item does this request refer to?",
            "request": state["raw_request"],
            "candidates": enriched,
            "reason": f"model returned '{reply}', which did not resolve to a candidate",
        })
        return {"current_niin": choice,
                "disambiguation_choice": choice,
                "candidates": [c for c in cands if c["NIIN"] == choice],
                "paused": True,
                "trace": _log(state, f"disambiguate: model uncertain -> human chose {choice}"),
                "llm_calls": state.get("llm_calls", 0) + 1 + extraction_calls,
                "tool_calls": state.get("tool_calls", 0) + len(enriched)}

    return {"candidates": [c for c in cands if c["NIIN"] == reply],      # narrow to the chosen item
            "current_niin": reply,
            "disambiguation_choice": reply,
            "paused": False,                            # the model settled it without human input
            "trace": _log(state, f"disambiguate: model selected {reply}"),
            "llm_calls": state.get("llm_calls", 0) + 1 + extraction_calls,
            "tool_calls": state.get("tool_calls", 0) + len(enriched)}

# ---------------------------------------------------------------------------
# Node 5: validate. Entirely deterministic. Every claim the answer will make
# is checked against a tool return here, so the composer cannot assert
# anything the data does not support.
#
# Out-of-scope is distinguished from non-existent. Collapsing the two would
# report a subsetting decision as a data gap, and would also let a default
# False on 'procurable' become a false claim about an item nothing is known
# about.
# ---------------------------------------------------------------------------
def validate(state: ResolveState) -> dict:
    niin = state.get("current_niin")                    # the item the answer will name
    checks = {}                                         # each check records pass or fail

    if not niin:                                        # nothing to validate
        return {"validation": {"item_identified": False},
                "escalation_reason": "no item identified",
                "trace": _log(state, "validate: no item to validate")}
    
    if state.get("escalation_reason"):                  # enrich already decided this cannot be concluded
        return {"validation": {"branch_unresolved": True},
                "escalation_reason": state["escalation_reason"],          # preserve the reason enrich set
                "trace": _log(state, "validate: skipped, enrich escalated")}
    
    part = tools.get_part(niin)                         # the authoritative record for the named item
    status = part.get("status")                         # 'found', 'out_of_scope' or 'not_found'
    checks["item_in_scope"] = status == "found"         # only a fully indexed item can be checked further

    if status == "out_of_scope":                        # real item, outside the indexed classes
        m = part.get("master", {})                      # the three-column record still gives name and class
        name = m.get("ITEM_NAME") or "no approved item name recorded"
        return {"validation": checks,
                "escalation_reason": (f"replacement item {niin} is {name} (FSC {m.get('FSC')}), which exists in the "
                                      f"federal catalogue but outside the classes this system indexes ({INDEXED}). "
                                      f"Attributes and stock are not available for it."),
                "trace": _log(state, f"validate: {niin} out of scope (FSC {m.get('FSC')}) - cannot verify"),
                "tool_calls": state.get("tool_calls", 0) + 1}

    if status != "found":                               # genuinely absent from the catalogue
        return {"validation": checks,
                "escalation_reason": f"item {niin} does not exist in the federal catalogue",
                "trace": _log(state, f"validate: {niin} not found in catalogue"),
                "tool_calls": state.get("tool_calls", 0) + 1}

    checks["procurable"] = part.get("procurable", False)                # not item-reduced out of procurement
    checks["has_attributes"] = part.get("attribute_count", 0) > 0       # anything can be verified about it
    checks["chain_terminates_live"] = not bool(                         # the named item has no further replacement
        tools.walk_supersession(niin)["chain"]
    )

    stock = state.get("stock") or {}                    # inventory, if enrich ran
    checks["stock_checked"] = bool(stock)               # distinguishes "no stock" from "not looked up"
    checks["stock_source_simulated"] = stock.get("data_source") == "SIMULATED"   # provenance travels into the answer

    blocking = [k for k in ("item_in_scope", "procurable") if not checks.get(k, False)]   # only these two stop an answer

    return {"validation": checks,
            "escalation_reason": (f"item {niin} is recorded as not authorised for procurement"
                                  if "procurable" in blocking else None),
            "trace": _log(state, f"validate: {sum(1 for v in checks.values() if v)}/{len(checks)} checks passed"
                                 + (f" - BLOCKING: {blocking}" if blocking else "")),
            "tool_calls": state.get("tool_calls", 0) + 2}


def route_after_validate(state: ResolveState) -> str:
    return "escalate" if state.get("escalation_reason") else "compose"   # one blocking failure sends the run to a person


# ---------------------------------------------------------------------------
# Node 6: compose. Assembles the answer from state only. No model, and nothing
# here may introduce a value that is not already in state.
# ---------------------------------------------------------------------------
def compose_answer(state: ResolveState) -> dict:
    niin = state["current_niin"]                        # the item to report
    part = tools.get_part(niin)                         # one lookup for the display name
    name = part["master"]["ITEM_NAME"]                  # the approved item name, which may be a placeholder
    chain = state.get("chain") or []                    # supersession hops, if the original was retired
    equivalents = state.get("equivalents") or []        # other stock numbers for the same item
    stock = state.get("stock") or {}                    # simulated inventory

    named = bool(name) and name != "UNKNOWN"            # UNKNOWN is the catalogue's placeholder, not a description
    label = f"NIIN {niin} - {name}" if named else f"NIIN {niin} (no approved item name recorded)"

    lines = []                                          # built as a list, joined at the end
    via_historical = state.get("status") == "historical_only"           # the quoted number was a retired reference
    if chain:                                           # the item itself was replaced
        lines.append(f"The number you quoted is superseded. Current item: {label} "
                     f"(after {len(chain)} replacement step{'s' if len(chain) > 1 else ''}).")
    elif via_historical:                                # the item is current but the number is not
        lines.append(f"{label}. The item is current, but the number you quoted is a retired reference "
                     f"for it - use the NIIN or a current part number in future requests.")
    else:                                               # both the number and the item are current
        lines.append(f"{label}. This is the current item.")

    if equivalents:                                     # duplicates matter because stock may sit under the other number
        strong = [e for e in equivalents if e["confidence_tier"] == "same_cage"]
        if strong:                                      # only the high-confidence tier is stated as fact
            lines.append(f"Also catalogued as {', '.join(e['equivalent_niin'] for e in strong[:3])} "
                         f"(same manufacturer part number - check stock under those too).")
        weak = [e for e in equivalents if e["confidence_tier"] == "cross_cage"]
        if weak and not strong:                         # weaker evidence is reported as possible, not as fact
            lines.append(f"Possibly also {', '.join(e['equivalent_niin'] for e in weak[:3])}, "
                         f"but under a different manufacturer code - verify before treating as the same part.")

    if stock.get("lines"):                              # inventory was looked up and returned rows
        held = [l for l in stock["lines"] if l["qty_on_hand"] > 0]       # only sites with stock are worth naming
        if held:                                        # at least one site holds it
            where = ", ".join(f"{l['plant_name']} ({l['qty_on_hand']} in {l['bin']})" for l in held)
            lines.append(f"In stock: {where}. [inventory figures are SIMULATED]")
        else:                                           # stocked as a line item but at zero
            lines.append("No stock on hand at any plant. [inventory figures are SIMULATED]")

    if not state.get("validation", {}).get("has_attributes"):   # the honest caveat when nothing can be verified
        lines.append("Note: no technical attributes are recorded against this item, "
                     "so its specifications cannot be verified from the catalogue.")

    return {"answer": "\n".join(lines),
            "trace": _log(state, "compose_answer: built from state"),
            "tool_calls": state.get("tool_calls", 0) + 1}


# ---------------------------------------------------------------------------
# Node 7: escalate. The terminal node for everything that cannot be concluded
# safely. It states what was tried, which is what makes an escalation useful
# to the person receiving it.
# ---------------------------------------------------------------------------
def escalate(state: ResolveState) -> dict:
    reason = state.get("escalation_reason") or f"unresolved status: {state.get('status')}"
    detail = {                                          # everything a person needs to pick up where the run stopped
        "request": state.get("raw_request"),
        "part_number": state.get("part_number"),
        "resolution_status": state.get("status"),
        "candidates_considered": len(state.get("candidates") or []),
        "steps_taken": state.get("trace", []),
    }
    return {"answer": f"ESCALATED: {reason}",
            "escalation_reason": reason,
            "validation": {**(state.get("validation") or {}), "escalation_detail": detail},
            "trace": _log(state, f"escalate: {reason}")}


# ---------------------------------------------------------------------------
# Graph assembly. The shape of the control flow is declared here in one place,
# which is the reason for using a state machine rather than nested functions.
# ---------------------------------------------------------------------------
def build_graph():
    g = StateGraph(ResolveState)                        # typed state is enforced by the graph

    g.add_node("parse", parse_request)                  # free text in, part number out
    g.add_node("resolve", resolve_identity)             # identity rules
    g.add_node("disambiguate", disambiguate)            # the only node that may pause for a person
    g.add_node("enrich", enrich)                        # chain, equivalents, stock
    g.add_node("validate", validate)                     # deterministic checks
    g.add_node("compose", compose_answer)               # answer assembly
    g.add_node("escalate", escalate)                     # terminal failure path

    g.add_edge(START, "parse")                          # every run begins by parsing the request
    g.add_edge("parse", "resolve")                      # then applies the identity rules

    g.add_conditional_edges("resolve", route_after_resolve, {           # branch on resolution status
        "enrich": "enrich",
        "disambiguate": "disambiguate",
        "escalate": "escalate",
    })

    g.add_edge("disambiguate", "enrich")                # once an item is chosen, enrich it like any other
    g.add_edge("enrich", "validate")                    # enrichment always precedes validation

    g.add_conditional_edges("validate", route_after_validate, {          # a blocking check sends the run to a person
        "compose": "compose",
        "escalate": "escalate",
    })

    g.add_edge("compose", END)                          # successful terminal
    g.add_edge("escalate", END)                         # escalated terminal

    return g.compile(checkpointer=InMemorySaver())      # checkpointing is what makes interrupt and resume possible