"""Diagnoses why the model path is not activating: missing key, missing
package, or a key that the provider rejects."""

import os                                               # to read the environment variable the resolver checks

key = os.environ.get("GOOGLE_API_KEY")                  # exactly what _get_llm() looks for
print(f"1. GOOGLE_API_KEY visible to Python: {bool(key)}")                # True or False, not the key itself
if key:                                                 # only show a fragment, never the whole value
    print(f"   length {len(key)}, starts with {key[:6]}...")              # enough to confirm it is not an empty string

try:                                                    # the provider package is an optional dependency
    from langchain_google_genai import ChatGoogleGenerativeAI             # the import _get_llm() attempts
    print("2. langchain_google_genai: installed")       # the import succeeded
except ImportError as e:                                # this is the branch that silently returns None
    print(f"2. langchain_google_genai: MISSING -> {e}") # name the actual import error
    raise SystemExit                                    # nothing further can be tested

if not key:                                             # package is fine but the key is not visible
    print("3. skipped: no key to test")                 # say so rather than failing confusingly
    raise SystemExit

llm = ChatGoogleGenerativeAI(model="gemini-3.5-flash-lite", temperature=0)     # the same construction the resolver uses
try:                                                    # a real call is the only way to confirm the key works
    msg = llm.invoke("Reply with the single word OK.")  # minimal prompt, minimal cost
    raw = msg.content                                   # may be a string or a list of content blocks
    reply = raw if isinstance(raw, str) else "".join(
        b.get("text", "") if isinstance(b, dict) else str(b) for b in raw)  # flatten either shape
    print(f"3. live call: {reply.strip()!r}")           # repr so trailing whitespace is visible          # minimal prompt, minimal cost
except Exception as e:                                  # an invalid key or quota problem surfaces here
    print(f"3. live call FAILED -> {type(e).__name__}: {e}")              # the class name usually names the cause