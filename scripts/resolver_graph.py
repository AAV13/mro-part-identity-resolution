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
# Measurement status of the model tier, recorded here because it decides how
# much weight the tier is given.
#
# The deterministic tier (tier 0) was measured over 65 decisions on
# paraphrased requests: 62 correct, 3 wrong, 5% error, reproduced across two
# independent runs.
#
# The model tier is exercised and works end to end, but its error rate is not
# established at scale. One observed failure matters more than the sample
# size: given a request stating nothing but a part number, extraction returned
# the part number itself as though it were a specification, the value passed
# the grounding check because it did appear in the text, and the comparison
# model then committed to an item on no evidence. Three guards now sit in
# front of that path - _request_has_content, _usable_value and
# _candidates_differ.
#
# That failure appeared in one harness run and not the next, with no code
# change between them. A model in the control path makes the suite
# non-deterministic: a green run is weaker evidence than a red one. temperature
# is pinned to 0 for that reason, but the extraction model ignores the setting,
# so the guards above are what actually hold - not the sampling parameter.
#
# Measured on 20 cases whose wording shares no substantive token with the
# recorded value, so a string match scores zero by construction: the tier
# committed on 5 and then 7 of 20 across two runs and was correct on all 12.
# The commit rate is not reproducible; the wrong-commit rate was zero in both.
import os                                               # to look for an API key without requiring one
import sys                                              # to put the tool module on the import path
from typing import TypedDict, Optional                  # typed state is the point of using LangGraph over ad-hoc code

sys.path.insert(0, "scripts")                           # so the MCP server module can be imported as a library
import mro_mcp_server as tools                          # the read-only tool layer built in session 2
import logging                                          # the Google SDK configures a root handler at INFO
logging.getLogger().setLevel(logging.WARNING)           # raise the root level, which the SDK's handler inherits
for _noisy in ("httpx", "google_genai", "google.genai", "httpcore"):     # belt and braces across SDK versions
    logging.getLogger(_noisy).setLevel(logging.WARNING) # each one logs a line per request at INFO
from langgraph.graph import StateGraph, START, END       # the graph primitives
from langgraph.checkpoint.memory import InMemorySaver    # durable-enough state for development; swap for Sqlite in production
from langgraph.types import interrupt                    # pauses the run so a person can answer

INDEXED = "4820, 3110, 5331"                            # the supply classes this system indexes in detail
USE_MODEL_FOR_DISAMBIGUATION = True                     # set False to measure the rules-and-human arm in isolation
USE_SPAN_MATCHING = True                                # parse tier 0: catalogue lookup before any model call
USE_DETERMINISTIC_MATCH = True                          # disambiguate tier 0: rules before any model call
                                                        # The last two exist so the benchmark can disable each
                                                        # tier and measure what the ordering actually buys.
EXTRACT_MODEL = "gemini-3.5-flash-lite"                 # mechanical extraction: the cheap tier is sufficient
COMPARE_MODEL = "gemini-3.5-flash"                      # judgement task, so the stronger tier; free-tier quota is
                                                        # metered per project per model, so this bucket is separate
_PROVIDER_ERROR_SHOWN = False                           # set once the first provider failure has been reported
FIXED_SAMPLING_MODELS = {"gemini-3.5-flash-lite"}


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
    selection_basis: Optional[str]                      # 'rules', 'model' or 'person': how the item was chosen,
                                                        # so the answer can describe its own provenance honestly
    rejected_candidates: list                           # items sharing the part number that were not chosen

    needs_human: bool                                   # set by disambiguate when no tier could commit
    pending_candidates: list                            # enriched candidates, carried to the pause node
    pending_reason: str                                 # why the pause happened, shown to the person


def _log(state: ResolveState, message: str) -> list:    # helper so every node logs in the same shape
    return state.get("trace", []) + [message]           # returns a new list rather than mutating, keeping state immutable


def _get_llm(task: str = "extract"):                    # lazy loader; returns None when no provider is configured
    """Return a model sized to the task.

    Extraction is near-mechanical and the cheapest tier handles it. Comparing
    recorded attributes against a requester's description is the harder job and
    gets the stronger tier.

    temperature is pinned to 0 where the model accepts it, because an
    evaluation of a control path should be reproducible. A case was observed
    failing on one run and passing the next with no code change between them.
    Greedy decoding does not guarantee reproducibility - no provider promises
    that - and the extraction model discards the setting entirely, so the three
    guards in disambiguate are what actually hold.

    timeout bounds a stuck socket. Retries cover transient 503s, but each retry
    spends quota, so three is the ceiling: during one congested hour, five
    retries per call exhausted a day's free-tier allowance without completing a
    single comparison.
    """
    if not os.environ.get("GOOGLE_API_KEY"):            # no key means no model, which is a supported mode
        return None                                     # callers branch on None rather than catching an exception
    try:                                                # the provider package is optional
        from langchain_google_genai import ChatGoogleGenerativeAI       # imported here, not at module level
        model = EXTRACT_MODEL if task == "extract" else COMPARE_MODEL   # one constant per task, easy to repoint
        kwargs = {"model": model,                       # built as a dict so temperature can be omitted
                  "max_retries": 3,                     # bounded, because each retry spends quota
                  "timeout": 30}                        # bounded, because a stuck read hangs the whole run
        if model not in FIXED_SAMPLING_MODELS:          # only where the model will actually honour it
            kwargs["temperature"] = 0                   # greedy decoding, for a reproducible evaluation
        return ChatGoogleGenerativeAI(**kwargs)         # one construction path for both tasks
    except ImportError:                                 # key present but package missing
        return None         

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


def _safe_invoke(llm, prompt):
    """Return the model's text, or None if the provider could not be reached.

    Quota exhaustion and transient outages are operating conditions, not bugs,
    so the graph escalates to a person rather than raising. The exception is
    still reported once per process: a silent fallback that cannot be
    distinguished from a wrong model name costs more in debugging than it saves.
    """
    global _PROVIDER_ERROR_SHOWN                        # module-level flag, declared above
    try:                                                # the provider may rate-limit, 404, time out, or be down
        return _text(llm.invoke(prompt))                # normal path: the reply, normalised to plain text
    except Exception as e:                              # any provider failure is handled the same way
        if not _PROVIDER_ERROR_SHOWN:                   # report the first one only, to avoid flooding a 100-case run
            print(f"[provider unavailable] {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
            _PROVIDER_ERROR_SHOWN = True                # subsequent failures degrade quietly
        return None                                     # callers fall back to the human path


def _json_object(reply: str) -> dict:
    """Parse the first JSON object out of a model reply, or return an empty dict.

    Model output is untrusted twice over: it may not be valid JSON, and it may
    be valid JSON that is not an object. An earlier version sliced from the
    first '{' to the end of the string, which produced a parse error whenever
    the model added a closing remark; and a list reply would have crashed the
    caller on .items().
    """
    import json                                         # only needed here, so imported locally
    start, end = reply.find("{"), reply.rfind("}")      # the outermost brace pair bounds the object
    if start < 0 or end <= start:                       # no object present at all
        return {}                                       # treat as "the model said nothing usable"
    try:                                                # the slice may still not parse
        parsed = json.loads(reply[start:end + 1])       # decode just the object
    except Exception:                                   # malformed output is a parse failure, not a crash
        return {}
    return parsed if isinstance(parsed, dict) else {}   # a list or scalar is not an attribute mapping


# ---------------------------------------------------------------------------
# Node 1: parse. With a model, pull the part number out of free text. Without
# one, fall back to span matching against the catalogue, which requires a
# digit because English words would otherwise win on length alone.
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
    pn = None                                           # the number, once something recognises it
    spans = []                                          # candidate spans, empty when span matching is disabled
    tool_cost = 0                                       # lookups this node performs

    if USE_SPAN_MATCHING:                               # tier 0 of parsing; disabled in the model-first arm
        # Build candidate spans of one to three consecutive tokens. A pattern
        # match cannot know where a part number ends - "114 3/4IN" is one
        # number, and a token-splitting regex yields "3/4IN" - but the
        # catalogue can decide. The longest span it recognises is the answer.
        words = raw.split()                             # token order matters, so split on whitespace
        for start in range(len(words)):                 # every starting position in the sentence
            for size in (3, 2, 1):                      # three-token spans down to one
                if start + size > len(words):           # span would run past the end of the request
                    continue
                span = " ".join(words[start:start + size]).strip(".,;:")      # strip sentence punctuation
                if len(span) < 3:                       # too short to be a part number
                    continue
                if not any(c.isdigit() for c in span):  # a part number contains a digit; prose words do not
                    continue
                if span.upper() in STOPWORDS:           # a request word that happens to contain a digit
                    continue
                spans.append((len(span), span))         # keep it as a candidate

        spans = sorted(set(spans), reverse=True)[:12]   # dedupe, longest first, and cap the candidates

        # Test every span in one query. Asking the catalogue twelve separate
        # times per request, each opening its own connection, made this slow.
        if spans:                                       # nothing to test if no candidate survived the filters
            norm_map = {tools.normalise(s): s for _, s in spans}          # normalised form -> original span text
            placeholders = ", ".join("?" for _ in norm_map)               # one bind parameter per candidate
            found = tools.q(f"""
                SELECT DISTINCT pn_norm
                FROM part_number_norm
                WHERE pn_norm IN ({placeholders})
            """, list(norm_map.keys()))                 # a single scan answers all twelve at once
            recognised = {r["pn_norm"] for r in found}  # the subset the catalogue knows
            tool_cost = 1                               # one lookup covered every span
            for _, span in spans:                       # longest candidate first, so the longest match wins
                if tools.normalise(span) in recognised: # the catalogue recognises this span
                    pn = span                           # take it
                    break                               # stop at the longest

    if pn:                                              # a span resolved, so no model is needed
        return {"part_number": pn,
                "described_attributes": {},             # extracted lazily in disambiguate, only if required
                "trace": _log(state, f"parse_request: span match -> {pn} ({len(spans)} spans tested)"),
                "tool_calls": state.get("tool_calls", 0) + tool_cost,
                "llm_calls": state.get("llm_calls", 0)} # unchanged: nothing was called

    llm = _get_llm("extract")                           # only now is a model worth paying for, and the cheap one suffices
    if llm is None:                                     # no model available and nothing resolved
        return {"part_number": None,
                "described_attributes": {},
                "trace": _log(state, f"parse_request: no span resolved ({len(spans)} tested), no model configured"),
                "tool_calls": state.get("tool_calls", 0) + tool_cost,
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
    reply = _safe_invoke(llm, prompt)                   # None when the provider is unreachable

    if reply is None:                                   # degrade to escalation rather than raising
        return {"part_number": None,
                "described_attributes": {},
                "trace": _log(state, "parse_request: model unavailable, no span resolved"),
                "tool_calls": state.get("tool_calls", 0) + tool_cost,
                "llm_calls": state.get("llm_calls", 0)} # no call completed, so none is counted

    pn = _json_object(reply).get("part_number")         # may legitimately be null

    if pn and str(pn).lower() not in raw.lower():       # a number not present in the text was invented
        pn = None                                       # grounding check, same principle as elsewhere

    return {"part_number": pn,
            "described_attributes": {},                 # extracted lazily in disambiguate, only if required
            "trace": _log(state, f"parse_request: llm fallback -> {pn}"),
            "tool_calls": state.get("tool_calls", 0) + tool_cost,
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
# Routers. Conditional edges, not nodes: they only read state and name the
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


def route_after_disambiguate(state: ResolveState) -> str:
    """Send the run to a person only when no automated tier committed.

    The pause is a separate node because interrupt() replays its entire node on
    resume. With the pause inside disambiguate, every escalated case re-ran its
    extraction and comparison calls and paid for them twice.
    """
    return "human_choice" if state.get("needs_human") else "enrich"   # disambiguate sets the flag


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
#
# Three guards sit in front of the model, each closing a way the tier was
# observed to commit on evidence it did not have. They run in increasing order
# of cost: a text check before extraction, a value filter after it, and a
# discrimination test before the comparison call.
# ---------------------------------------------------------------------------
def _deterministic_match(raw_request: str, enriched: list):
    """Try to settle a disambiguation without the model.

    Matches on TOKEN SETS, not substrings. An earlier version asked whether a
    recorded value appeared inside the request text, which is order-sensitive:
    a request saying "steel overall" does not contain "overall steel", so the
    correct item failed to match while another candidate carrying the shorter
    value "STEEL" matched and won. That made the tier systematically prefer
    the less specific candidate whenever word order differed.

    A recorded value qualifies when every one of its tokens appears in the
    request. Among qualifying values the one with the most tokens wins, since
    matching more of a value is more specific evidence. A tie means neither is
    more specific, so the case is handed on rather than guessed.

    Returns (niin, reason) when one candidate is identified, else (None, None).
    """
    request_tokens = set(" ".join(raw_request.lower().split()).replace(",", " ").split())

    scored = []                                         # (token_count, niin, value) for every qualifying value
    for c in enriched:                                  # check each candidate independently
        for recorded in c["attributes"].values():       # against each recorded value separately
            value = " ".join(str(recorded).strip().lower().split())       # collapse FLIS double spacing
            tokens = {t for t in value.split() if len(t) > 2}             # drop very short tokens, which match noise
            if not tokens:                              # nothing substantive to match on
                continue
            if tokens <= request_tokens:                # every token of this value appears in the request
                scored.append((len(tokens), c["niin"], value))            # record it with its specificity

    if not scored:                                      # nothing recorded was stated
        return None, None                               # hand it on

    scored.sort(reverse=True)                           # most tokens matched first: most specific evidence
    top = scored[0][0]                                  # the specificity of the best match
    leaders = {niin for n, niin, _ in scored if n == top}             # every candidate tied at that level

    if len(leaders) == 1 and top >= 2:                  # one candidate, and the match is more than a single word
        return scored[0][1], f"request states all of '{scored[0][2]}'"

    return None, None                                   # tied on specificity, or too thin to be certain


def _request_has_content(raw_request: str, part_number: str) -> bool:
    """True when the request says anything beyond the part number and scaffolding.

    Checked before extraction. A request of 'part 532185-5' cannot describe an
    item, so calling a model to find out spends money and creates an
    opportunity to invent something. This guard is the cheapest of the three
    and removes the whole failure path rather than filtering its output.
    """
    pn = tools.normalise(part_number or "")             # the quoted number in normalised form
    residue = set()                                     # tokens that are neither the number nor scaffolding
    for token in raw_request.lower().replace(",", " ").split():
        clean = token.strip(".,;:")                     # drop sentence punctuation
        if len(clean) <= 2:                             # too short to carry meaning
            continue
        if clean.upper() in STOPWORDS:                  # request scaffolding, not a description
            continue
        normalised = tools.normalise(clean)             # compare like with like
        if normalised and pn and normalised in pn:      # part of the quoted number, so not a description of it
            continue
        residue.add(clean)                              # survives every filter, so it may describe the item
    return bool(residue)


def _usable_value(value, part_number: str) -> bool:
    """Reject extracted values that carry no specification content.

    The grounding check asks only whether a value appears in the request. The
    part number itself always does, and so does scaffolding like 'part'. Both
    pass grounding while telling the comparison model nothing, which is how an
    underdetermined request was observed reaching a commit.
    """
    v = " ".join(str(value).strip().lower().split())    # normalise whitespace before judging
    if not v:                                           # empty values carry nothing
        return False
    if tools.normalise(v) == tools.normalise(part_number or ""):   # the quoted number is not a specification
        return False
    tokens = {t for t in v.replace(",", " ").split() if len(t) > 2}        # short tokens are noise
    tokens -= {s.lower() for s in STOPWORDS}            # request scaffolding is not a specification either
    return bool(tokens)                                 # something of substance has to survive


def _candidates_differ(enriched: list) -> bool:
    """True when the candidates do not record identical attributes.

    This is the real precondition for asking the model. If every candidate
    records exactly the same attributes with the same values, no description
    can separate them and a person must decide. If they differ anywhere, there
    is something to reason about.

    An earlier version asked whether a described value literally appeared in a
    candidate's record. That was a string test standing in front of the one
    tier that exists to beat string matching: a requester writing 'seawater'
    against a record of 'SALT WATER' would have been escalated without the
    model being consulted, and the tier's value would never have appeared in
    any measurement.
    """
    fingerprints = {                                    # one comparable signature per candidate
        tuple(sorted((attr, " ".join(str(value).strip().lower().split()))
                     for attr, value in c["attributes"].items()))
        for c in enriched
    }
    return len(fingerprints) > 1                        # more than one signature means they are distinguishable


def disambiguate(state: ResolveState) -> dict:
    cands = state.get("candidates") or []               # the competing items

    enriched = []                                       # candidates with their recorded attributes attached
    for c in cands[:8]:                                 # cap at eight: beyond that, a person should decide anyway
        part = tools.get_part(c["NIIN"])                # pull the master record and attributes
        enriched.append({"niin": c["NIIN"],
                         "item_name": c.get("ITEM_NAME"),
                         "attribute_count": part.get("attribute_count", 0),
                         # Null replies are recorded against some characteristics. They
                         # tell a reader nothing and they reach the comparison prompt as
                         # the literal word None, so they are dropped here rather than
                         # filtered at each point of use.
                         "attributes": {a["attribute"]: a["value"]
                                        for a in part.get("attributes", [])
                                        if a["value"] is not None}})

    base = {"pending_candidates": enriched,             # carried forward so the pause node needs no tool calls
            "tool_calls": state.get("tool_calls", 0) + len(enriched)}

    # Tier 0. Deterministic matching reads the raw request directly, so it
    # needs no extraction and costs no model call. Measured at 5% error over
    # 65 decisions, reproduced across two separate runs.
    picked, why = (_deterministic_match(state["raw_request"], enriched)
                   if USE_DETERMINISTIC_MATCH else (None, None))       # disabled in the model-first arm
    if picked:                                          # a rule settled it: no model call and no pause
        return {**base,
                "candidates": [c for c in cands if c["NIIN"] == picked],
                "current_niin": picked,
                "disambiguation_choice": picked,
                "rejected_candidates": [c for c in cands if c["NIIN"] != picked],
                "needs_human": False,                   # routes straight on to enrich
                "selection_basis": "rules",             # a recorded value appeared in the request text
                "paused": False,
                "trace": _log(state, f"disambiguate: resolved deterministically by {why} -> {picked}")}

    extractor = _get_llm("extract")                     # cheap model; also serves as the availability check

    if extractor is None or not USE_MODEL_FOR_DISAMBIGUATION:
        reason = ("no deterministic match and no model configured" if extractor is None
                  else "no deterministic match; model tier disabled by configuration")
        return {**base, "needs_human": True, "pending_reason": reason,
                "trace": _log(state, f"disambiguate: no tier could commit ({reason})")}

    # Guard 1, before any model call. If the request carries nothing beyond the
    # part number, there is nothing to extract and no question worth asking.
    if not _request_has_content(state["raw_request"], state.get("part_number") or ""):
        note = "request states nothing beyond the part number"
        return {**base, "needs_human": True, "pending_reason": note,
                "trace": _log(state, "disambiguate: nothing to extract, skipped the model")}

    described = state.get("described_attributes") or {} # may be present if a caller supplied it
    extraction_calls = 0                                # counted separately, since this call is conditional
    dropped = 0                                         # values removed by grounding or usability

    if not described:                                   # extract now, on the path that actually needs it
        ex_prompt = (                                   # same grounding discipline as the parse node
            "List the technical attributes this maintenance request states "
            "about the part - material, dimensions, pressure or temperature "
            "rating, media, thread or connection type, load direction, shape "
            "or style. Reply as JSON mapping attribute name to value. Every "
            "value must appear verbatim in the text. If the request states no "
            "attributes, reply with an empty object.\n\n"
            # Requesters rarely name the attribute, only its value: "the manual
            # one" is a complete specification to a maintenance planner. Without
            # this instruction the model returned an empty object for exactly
            # those requests, which sent a resolvable case to a human. The cost
            # of the instruction is a pull toward treating anything at all as a
            # value, which is what guard 2 below exists to catch.
            "A bare adjective or noun describing the part is itself a value, "
            "even when the request does not name the attribute it belongs to. "
            "'The angular one' states a load direction of ANGULAR; 'the manual "
            "one' states a valve operation method of MANUAL; 'the hydraulic "
            "one' states HYDRAULIC. Supply the attribute name you judge the "
            "value to belong to, and the value exactly as written.\n\n"
            "The part number is not an attribute. Never return it as a value.\n\n"
            f"Request: {state['raw_request']}"
        )
        r = _safe_invoke(extractor, ex_prompt)          # None when the provider is unreachable

        if r is None:                                   # treat as "no attributes", which escalates below
            described = {}
        else:                                           # a reply arrived, so parse, ground and filter it
            described = _json_object(r)                 # tolerates malformed output and non-object replies
            extraction_calls = 1                        # only counted when a call actually completed

            # Guard 2. Grounding alone was not enough. The model was seen
            # fabricating five attributes from a request stating none, which
            # grounding caught; it was later seen returning the part number
            # itself, which grounding passed because the number does appear in
            # the text. Both are now filtered: a value must be present in the
            # request AND carry specification content.
            low = state["raw_request"].lower()          # one lowercase copy for substring checks
            before = len(described)                     # how many the model returned
            described = {k: v for k, v in described.items()
                         if v and str(v).lower() in low                     # present in the source text
                         and _usable_value(v, state.get("part_number"))}    # and not the number or scaffolding
            dropped = before - len(described)           # the figure worth watching

    base["llm_calls"] = state.get("llm_calls", 0) + extraction_calls   # banked before any further branch

    if not described:                                   # nothing stated, so there is nothing to compare on
        note = "no deterministic match and no attributes stated in the request"
        return {**base, "needs_human": True, "pending_reason": note,
                "described_attributes": described,      # written to state so a replay never re-extracts
                "trace": _log(state, "disambiguate: no attributes to match on"
                                     + (f" ({dropped} dropped as ungrounded or unusable)" if dropped else ""))}

    # Guard 3, before the more expensive call. Attributes that every candidate
    # shares, or that none records, cannot decide between them.
    if not _candidates_differ(enriched):                # nothing recorded separates these items
        note = "candidates record identical attributes; nothing can separate them"
        return {**base, "needs_human": True, "pending_reason": note,
                "described_attributes": described,      # written to state so a replay never re-extracts
                "trace": _log(state, "disambiguate: candidates indistinguishable, skipped the model")}

    comparer = _get_llm("compare")                      # the harder task gets the stronger model
    prompt = (                                          # the model compares, it does not invent
        "A maintenance requester described a part. Below are catalogue items "
        "that share the quoted part number, with their recorded attributes. "
        "Decide which item the request refers to. Reply with the NIIN alone, "
        "or the word UNCERTAIN if the recorded attributes do not settle it. "
        "Do not choose on the basis of anything not recorded below.\n\n"
        "Note on the catalogue: material values are often scoped to a "
        "sub-component rather than the whole item, so 'SEAT  ALUMINUM' means "
        "the seat is aluminium, and word order in the request may differ from "
        "the recorded value. Judge accordingly.\n\n"
        f"Requester described: {described}\n\n"
        f"Candidates: {enriched}"
    )
    reply = _safe_invoke(comparer, prompt)              # None when the provider is unreachable
    base["llm_calls"] += 1 if reply is not None else 0  # only count a call that completed
    base["described_attributes"] = described            # state now holds it, so a replay re-extracts nothing
    reply = reply.strip() if reply else "UNAVAILABLE"   # an unreachable model is as good as an uncertain one

    valid = {c["niin"] for c in enriched}               # the model may only return a NIIN that was offered

    if reply not in valid:                              # covers UNCERTAIN, UNAVAILABLE, and any invented value
        note = f"model returned '{reply}', which did not resolve to a candidate"
        return {**base, "needs_human": True, "pending_reason": note,
                "trace": _log(state, f"disambiguate: model uncertain ({reply})")}

    return {**base,                                     # the model committed, so no pause is needed
            "candidates": [c for c in cands if c["NIIN"] == reply],
            "current_niin": reply,
            "disambiguation_choice": reply,
            "rejected_candidates": [c for c in cands if c["NIIN"] != reply],
            "needs_human": False,
            "selection_basis": "model",                 # the model read the request against recorded attributes
            "paused": False,
            "trace": _log(state, f"disambiguate: model selected {reply}")}


def human_choice(state: ResolveState) -> dict:
    """Suspend the run and let a person pick the item.

    This exists as a separate node because interrupt() replays its whole node
    on resume. With the pause inside disambiguate, every escalated case paid
    for its extraction and comparison calls twice. Everything expensive now
    happens upstream and is written to state; replaying this node costs nothing
    but a dictionary lookup.
    """
    enriched = state.get("pending_candidates") or []    # computed in disambiguate, not recomputed here
    cands = state.get("candidates") or []               # the original candidate rows

    choice = interrupt({                                # the graph suspends here until Command(resume=...)
        "question": "Which item does this request refer to?",
        "request": state["raw_request"],                # the planner sees the request they sent
        "candidates": enriched,                         # and every candidate with its recorded attributes
        "reason": state.get("pending_reason", "no tier could commit"),
    })                                                  # on resume, returns whatever the caller passed back

    return {"current_niin": choice,                     # the person's decision becomes the resolved item
            "disambiguation_choice": choice,
            "candidates": [c for c in cands if c["NIIN"] == choice],
            "rejected_candidates": [c for c in cands if c["NIIN"] != choice],
            "paused": True,                             # recorded so the harness can check pause correctness
            "selection_basis": "person",                # a human chose, and the answer must not claim otherwise
            "trace": _log(state, f"human_choice: human chose {choice}")}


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

    rejected = state.get("rejected_candidates") or []   # other items that shared the quoted part number
    if rejected:                                        # a choice was made, so the user should be able to check it
        # An item can appear both as a possible equivalent and as a rejected
        # candidate: the number is ambiguous between them AND an equivalence
        # edge exists. Naming it twice with opposite hedges reads as
        # contradictory advice about one item, so the overlap is stated once.
        named_above = {e["equivalent_niin"] for e in equivalents}          # already mentioned as equivalents
        unnamed = [r["NIIN"] for r in rejected if r["NIIN"] not in named_above]
        others = ", ".join(unnamed[:3]) if unnamed else ", ".join(r["NIIN"] for r in rejected[:3])
        basis = state.get("selection_basis")            # set by whichever tier actually decided
        if basis == "person":                           # a human picked from the candidate list
            how = "A person selected this item from those candidates"
        elif basis == "model":                          # chosen by weighing the request against recorded attributes
            how = "This item was selected on the attributes you stated"
        elif basis == "rules":                          # a recorded value appeared verbatim in the request
            how = "This item was selected because your request matched its recorded attributes"
        else:                                           # provenance unknown, so claim nothing about it
            how = "This item was selected from those candidates"
        if unnamed:                                     # genuinely separate items the number also identifies
            lines.append(f"Note: part number also appears against {others}. {how} - "
                         f"confirm if your request is for a different assembly.")
        else:                                           # the only other candidate is the equivalent named above
            lines.append(f"Note: the quoted part number is ambiguous between this item and {others}, "
                         f"already noted above. {how}.")
            
    if stock.get("lines"):                              # inventory was looked up and returned rows
        held = [l for l in stock["lines"] if l["qty_on_hand"] > 0]       # only sites with stock are worth naming
        if held:                                        # at least one site holds it
            where = ", ".join(f"{l['plant_name']} ({l['qty_on_hand']} in {l['bin']})" for l in held)
            lines.append(f"In stock: {where}. [inventory figures are SIMULATED]")
        else:                                           # stocked as a line item but at zero
            lines.append("No stock on hand at any plant. [inventory figures are SIMULATED]")

    if not state.get("validation", {}).get("has_attributes"):   # the honest caveat when nothing can be verified
        # Name the subject when supersession moved the answer to a different
        # item. The candidate list may have shown a well-described item while
        # the replacement has nothing recorded, and an unqualified "this item"
        # reads as a contradiction of what the planner just chose.
        subject = f"the replacement item (NIIN {niin})" if chain else "this item"
        lines.append(f"Note: no technical attributes are recorded against {subject}, "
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
    g.add_node("disambiguate", disambiguate)            # tiered selection: rules, then model, then neither
    g.add_node("human_choice", human_choice)            # the only node that pauses, and the only cheap one to replay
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

    g.add_conditional_edges("disambiguate", route_after_disambiguate, {  # a committed tier skips the pause entirely
        "human_choice": "human_choice",
        "enrich": "enrich",
    })

    g.add_edge("human_choice", "enrich")                # once a person has chosen, enrich it like any other item
    g.add_edge("enrich", "validate")                    # enrichment always precedes validation

    g.add_conditional_edges("validate", route_after_validate, {          # a blocking check sends the run to a person
        "compose": "compose",
        "escalate": "escalate",
    })

    g.add_edge("compose", END)                          # successful terminal
    g.add_edge("escalate", END)                         # escalated terminal

    return g.compile(checkpointer=InMemorySaver())      # checkpointing is what makes interrupt and resume possible
