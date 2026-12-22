import os                                               # to read the API key from the environment
from langchain_google_genai import ChatGoogleGenerativeAI   # the provider wrapper the graph uses

if not os.environ.get("GOOGLE_API_KEY"):                # the graph degrades silently without a key
    raise SystemExit("GOOGLE_API_KEY is not set in this shell")   # fail loudly instead

for name in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):        # the two models the graph splits work across
    try:                                                # each name is tested independently
        llm = ChatGoogleGenerativeAI(model=name, max_retries=0)    # no retries: we want the first error verbatim
        reply = llm.invoke("Reply with the single word OK.")       # smallest possible billable call
        print(f"{name}: OK -> {reply.content!r}")        # the model answered, so the name is valid and in quota
    except Exception as e:                              # print the real exception instead of swallowing it
        print(f"{name}: FAILED -> {type(e).__name__}: {str(e)[:300]}")   # truncated, since these are verbose