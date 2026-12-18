"""
Profiling pass over the QTE industrial MRO catalog export.

Purpose: decide, before any modelling work begins, whether this export
actually contains (a) noisy free-text part descriptions, (b) structured
spec attributes, (c) cross-reference fields, and (d) existing
classification codes. The answers determine the Week 1 schema.

This is a diagnostic script. It reads only; it writes nothing.
"""

import sys                                              # used to read the data file path from the command line
import duckdb                                           # embedded analytical DB; reads CSVs without loading them into memory

DATA_GLOB = sys.argv[1] if len(sys.argv) > 1 else "data/raw/qte/*.csv"   # default location, overridable so a single snapshot is easy to target
SAMPLE_N = 5                                            # how many example values to print per column; small on purpose, this is a skim not a dump

con = duckdb.connect()                                  # in-memory connection: nothing is persisted during profiling

# union_by_name=true lets files with slightly different column orders or
# extra columns be read together, which is common in multi-file vendor exports.
# all_varchar=true defers type inference, so a dirty numeric column cannot
# abort the scan before we have seen what is in it.
con.execute(f"""
    CREATE VIEW catalog AS
    SELECT * FROM read_csv_auto('{DATA_GLOB}', union_by_name=true, all_varchar=true)
""")                                                    # a view, not a table: DuckDB scans the file lazily on each query

print("=" * 70)                                         # visual separator so the seven answers are easy to find in terminal output
print("Q1  SHAPE AND COLUMNS")                          # question 1: how big is it and what fields exist
print("=" * 70)                                         # closing separator for the header

rows = con.execute("SELECT count(*) FROM catalog").fetchone()[0]   # full row count for the file(s) matched by the glob
print(f"total rows: {rows:,}")                          # thousands separator because a raw 7-digit number is hard to read

cols = [c[0] for c in con.execute("DESCRIBE catalog").fetchall()]  # DESCRIBE returns (name, type, ...); we only need the names here
print(f"total columns: {len(cols)}")                    # column count tells you immediately whether this is a thin or rich export
for c in cols:                                          # iterate so each column name gets its own line, easier to scan than a list dump
    print(f"  - {c}")                                   # two-space indent to visually nest under the header

# Heuristic column matching. Vendor exports rarely use predictable names,
# so instead of guessing exact fields we flag anything whose name contains
# a telling substring, then inspect those by hand.
PATTERNS = {                                            # dict maps a question label to the substrings that would answer it
    "description-like": ["desc", "name", "title", "product"],                 # Q2: free-text we can do retrieval over
    "spec-like":        ["spec", "attr", "material", "size", "dim",
                         "pressure", "temp", "thread", "rating", "model"],    # Q3: structured attributes for compatibility checking
    "crossref-like":    ["supersede", "replace", "alternate", "equiv",
                         "cross", "substitut", "oem"],                        # Q6: seeds for real SUPERSEDED_BY / ALTERNATE_FOR edges
    "classification":   ["unspsc", "eclass", "hs_code", "hscode",
                         "category", "class", "segment", "taxonom"],          # Q7: existing taxonomy codes, possibly partial
}                                                       # closing brace of the pattern dictionary

print()                                                 # blank line to separate question blocks
print("=" * 70)                                         # header separator
print("Q2/Q3/Q6/Q7  CANDIDATE COLUMNS BY TYPE")         # these four questions are all answered by which columns exist
print("=" * 70)                                         # closing separator

candidates = {}                                         # will hold label -> list of matching column names, reused further down
for label, keys in PATTERNS.items():                    # walk each category of interest
    hits = [c for c in cols if any(k in c.lower() for k in keys)]   # case-insensitive substring match against every column name
    candidates[label] = hits                            # store so the profiling loop below can reuse it
    print(f"{label}: {hits if hits else 'NONE FOUND'}") # explicit 'NONE FOUND' so an empty list is not mistaken for an error

print()                                                 # spacing before the detailed per-column profile
print("=" * 70)                                         # header separator
print("PER-COLUMN PROFILE (candidates only)")           # profiling every column of a wide export is noise; only candidates matter
print("=" * 70)                                         # closing separator

to_profile = sorted({c for hits in candidates.values() for c in hits})   # flatten and dedupe: one column can match two patterns
for c in to_profile:                                    # profile each candidate column in turn
    q = f'''
        SELECT count("{c}")                      AS non_null,
               count(DISTINCT "{c}")             AS distinct_vals,
               round(avg(length("{c}")), 1)      AS avg_len
        FROM catalog
    '''                                                 # double-quoted identifier survives spaces and mixed case in vendor headers
    non_null, distinct_vals, avg_len = con.execute(q).fetchone()        # single pass computes all three statistics
    fill = 100 * non_null / rows if rows else 0         # fill rate matters more than raw count; a 2% populated column is unusable
    print(f"\n{c}")                                     # leading newline gives each column its own visual block
    print(f"  fill: {fill:.1f}%  |  distinct: {distinct_vals:,}  |  avg length: {avg_len}")   # the three numbers that decide usability

    samples = con.execute(f'''
        SELECT DISTINCT "{c}" FROM catalog
        WHERE "{c}" IS NOT NULL AND length("{c}") > 0
        LIMIT {SAMPLE_N}
    ''').fetchall()                                     # DISTINCT plus the length filter avoids printing five empty strings
    for s in samples:                                   # print each sample on its own line
        print(f"    | {s[0][:110]}")                    # truncate at 110 chars so long spec strings do not wrap and ruin the layout

# Language check. Proper detection is overkill for a go/no-go decision:
# the source is a Vietnamese vendor, so the practical question is simply
# what share of the main description field is plain ASCII. Comparing
# character length to byte length is the cheapest reliable test.
desc_cols = candidates["description-like"]              # reuse the description candidates found above
if desc_cols:                                           # only run this block if there is something to measure
    main_desc = desc_cols[0]                            # take the first match; adjust by hand once you have seen the fill rates
    print()                                             # spacing before the block
    print("=" * 70)                                     # header separator
    print(f"Q4  LANGUAGE CHECK on '{main_desc}'")       # name the column being measured so the number is interpretable
    print("=" * 70)                                     # closing separator
    ascii_share = con.execute(f'''
        SELECT round(100.0 * sum(CASE WHEN length("{main_desc}") = octet_length("{main_desc}")
                                      THEN 1 ELSE 0 END) / count("{main_desc}"), 1)
        FROM catalog WHERE "{main_desc}" IS NOT NULL
    ''').fetchone()[0]                                  # char count equals byte count only when every character is single-byte ASCII
    print(f"rows that are pure ASCII: {ascii_share}%")  # a low value means the English export is not actually English

    # Part-family coverage. The project only needs 300-500 parts, but they
    # must be concentrated in families where compatibility rules are real.
    print()                                             # spacing before the block
    print("=" * 70)                                     # header separator
    print("Q5  PART FAMILY COVERAGE")                   # question 5: is there enough of the right kind of part
    print("=" * 70)                                     # closing separator
    for family in ["valve", "pump", "seal", "bearing", "gasket", "impeller"]:   # four target families plus two adjacent ones as backup
        n = con.execute(f'''
            SELECT count(*) FROM catalog
            WHERE lower("{main_desc}") LIKE '%{family}%'
        ''').fetchone()[0]                              # simple substring match is sufficient for a coverage estimate
        print(f"  {family:10s} {n:>8,}")                # left-pad the label and right-align the count so the column reads cleanly
else:                                                    # branch taken when no description-like column was found at all
    print("\nNo description-like column found. This is a go/no-go failure.")   # flag it loudly rather than failing silently

print()                                                  # trailing blank line so the shell prompt does not butt against output
print("profiling complete")                              # explicit completion marker, useful when output is long enough to scroll