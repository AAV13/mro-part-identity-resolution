"""
Derives the graph edges and part-number normalisation from the FLIS subset.

Every equivalence rule here traces to an RNCC or RNVC definition in the
P_HELP dictionary rather than to a tuned similarity threshold. Part numbers
that appear against many items are separated out as specification numbers
rather than dropped, since they identify a family rather than one item.

Writes into data/mro.duckdb. Safe to re-run.
"""

import duckdb                                           # the working database is already built; this script adds derived tables

con = duckdb.connect("data/mro.duckdb")                 # read-write connection, since this script creates tables

# RNCC values whose dictionary definitions mean the number represents the
# same item of supply. C, D, 7, 4, 6 and A are excluded: their definitions
# state either that the number is not item-identifying, or that it refers
# to a different item. RNCC D is excluded by the standard explicitly.
IDENTITY_RNCC = ("3", "5", "2", "1", "8")               # design control, secondary, definitive spec, source control, NATO reproduction
SPEC_THRESHOLD = 20                                     # above this many items, a shared number is a specification, not an identifier

rncc_list = ", ".join([f"'{c}'" for c in IDENTITY_RNCC])  # SQL IN-list built from the tuple so the rule stays in one place


def step(label, sql):                                   # helper so every table creation reports identically
    con.execute(f"CREATE OR REPLACE TABLE {label} AS {sql}")        # CREATE OR REPLACE keeps the script idempotent
    n = con.execute(f"SELECT count(*) FROM {label}").fetchone()[0]  # row count of what was just written
    print(f"  {label:<24} {n:>12,} rows")               # aligned output so table sizes compare at a glance
    return n                                            # returned so the caller can use the count in later messages


print("deriving edges and flags")                       # header for the run
print()                                                 # blank line before the table report

# ---------------------------------------------------------------------------
# 1. Normalisation. Matching cannot work on the raw strings: the same number
#    appears as "UK 60A890216" and "UK60A890216" across different records.
# ---------------------------------------------------------------------------
step("part_number_norm", """
    SELECT NIIN,                                        -- the item this reference number belongs to
           PART_NUMBER                                                  AS pn_raw,
           upper(regexp_replace(PART_NUMBER, '[^A-Za-z0-9]', '', 'g'))  AS pn_norm,
           CAGE_CODE,                                   -- the organisation that owns the number, kept for provenance
           RNCC,                                        -- category code, carried through so every rule stays inspectable
           RNVC                                         -- variation code, same reason
    FROM part_reference
    WHERE PART_NUMBER IS NOT NULL
      AND length(trim(PART_NUMBER)) > 2                 -- drops one and two character junk entries outright
""")                                                    # normalisation strips spaces, dashes and punctuation, then uppercases

# ---------------------------------------------------------------------------
# 2. Frequency. A number carried by thousands of items is a military or
#    industry specification, not a part identifier. Without this guard the
#    self-join below explodes, especially in FSC 5331 where standards such
#    as MS28775 legitimately cover whole families of o-rings.
# ---------------------------------------------------------------------------
step("pn_frequency", """
    SELECT pn_norm,                                     -- the normalised number
           count(DISTINCT NIIN) AS niin_count           -- how many distinct items carry it
    FROM part_number_norm
    GROUP BY pn_norm
""")                                                    # computed once, then reused by the filters below

n_spec = step("pn_standard", f"""
    SELECT pn_norm, niin_count
    FROM pn_frequency
    WHERE niin_count > {SPEC_THRESHOLD}                 -- threshold is explicit and reviewable, not hidden in a WHERE clause
""")                                                    # kept as its own table: these are a real third relationship type

# ---------------------------------------------------------------------------
# 3. The identity-bearing subset. Three exclusions, each written in response
#    to a specific false positive found by inspecting the largest clusters:
#      - specification numbers carried by many items (pn_standard)
#      - short pure-numeric strings, which are bearing type designations
#        such as 5207, 6306 or 1305 rather than unique part numbers
#      - descriptive text typed into the part number field, which the
#        lowered frequency threshold now catches
#    Everything downstream reads from this table, so the rule lives in one
#    place and can be changed and re-measured in isolation.
# ---------------------------------------------------------------------------
step("part_number_identity", f"""
    SELECT n.NIIN,                                      -- the item this reference number belongs to
           n.pn_raw,                                    -- original string, retained as evidence of how records differ
           n.pn_norm,                                   -- normalised form, which is what the join below matches on
           n.CAGE_CODE,                                 -- the organisation that owns the number; drives the confidence tier
           n.RNCC,                                      -- category code, carried through so every edge stays auditable
           n.RNVC                                       -- variation code, same reason
    FROM part_number_norm n
    ANTI JOIN pn_standard s ON n.pn_norm = s.pn_norm    -- ANTI JOIN rather than NOT IN, which misbehaves on nulls
    WHERE n.RNVC = '2'                                  -- RNVC 2: the number is an item-identifying number
      AND n.RNCC IN ({rncc_list})                       -- and its category means it represents the same item of supply
      AND NOT (regexp_matches(n.pn_norm, '^[0-9]+$')
               AND length(n.pn_norm) <= 5)              -- excludes industry type designations shared across manufacturers
""")                                                    # no similarity score anywhere: the catalogue standard decides identity

# ---------------------------------------------------------------------------
# 4. SAME_AS. Two stock numbers sharing an identity-bearing part number are
#    the same physical item catalogued twice.
#
#    Edges are tiered rather than filtered. A manufacturer part number
#    belongs to one company, so a number shared under the SAME CAGE code is
#    strong evidence of a true duplicate. Shared under DIFFERENT CAGE codes
#    it is weaker: several manufacturers may build to the same designation.
#    Tiering lets the agent act differently on each instead of receiving one
#    undifferentiated list.
# ---------------------------------------------------------------------------
step("edge_same_as", """
    SELECT a.NIIN      AS niin_a,                       -- lower NIIN of the pair
           b.NIIN      AS niin_b,                       -- higher NIIN of the pair
           a.pn_norm   AS shared_pn,                    -- the normalised number that links them
           a.pn_raw    AS pn_raw_a,                     -- both raw forms kept: the difference between them shows
           b.pn_raw    AS pn_raw_b,                     -- how the duplicate came about in the first place
           a.CAGE_CODE AS cage_a,                       -- owning organisation on each side
           b.CAGE_CODE AS cage_b,
           a.RNCC      AS rncc_a,                       -- the codes that justified this edge, carried for audit
           b.RNCC      AS rncc_b,
           CASE WHEN a.CAGE_CODE = b.CAGE_CODE
                THEN 'same_cage'                        -- one company, one part number, two stock numbers: strong
                ELSE 'cross_cage' END AS confidence_tier  -- different companies: likely a shared designation, weaker
    FROM part_number_identity a
    JOIN part_number_identity b
      ON a.pn_norm = b.pn_norm                          -- the join condition is a shared normalised part number
     AND a.NIIN < b.NIIN                                -- strict inequality yields each pair once and excludes self-pairs
""")                                                    # confidence comes from provenance, not from a tuned threshold

tiers = con.execute("""
    SELECT confidence_tier, count(*) AS n
    FROM edge_same_as
    GROUP BY confidence_tier
    ORDER BY n DESC
""").fetchall()                                         # report the split immediately, since it determines what is usable
for tier, n in tiers:                                   # one line per tier
    print(f"    {tier:<12} {n:>10,} edges")             # indented under the table report, as a breakdown of the line above
    
# ---------------------------------------------------------------------------
# 5. Ambiguous pairs. RNVC 1 means the source itself states the number
#    cannot identify an item without additional information. These are the
#    cases a naive matcher gets wrong, and the evaluation set for the agent.
# ---------------------------------------------------------------------------
step("edge_ambiguous", """
    SELECT a.NIIN    AS niin_a,                         -- lower NIIN of the pair
           b.NIIN    AS niin_b,                         -- higher NIIN of the pair
           a.pn_norm AS shared_pn,                      -- the number they appear to share
           a.RNVC    AS rnvc_a,                         -- variation codes retained so the ambiguity is traceable
           b.RNVC    AS rnvc_b
    FROM part_number_norm a
    JOIN part_number_norm b
      ON a.pn_norm = b.pn_norm
     AND a.NIIN < b.NIIN
    ANTI JOIN pn_standard s ON a.pn_norm = s.pn_norm    -- specification numbers are excluded here too
    WHERE (a.RNVC = '1' OR b.RNVC = '1')                -- either side being non-identifying makes the pair ambiguous
""")                                                    # the agent must escalate on these rather than pick a side

# ---------------------------------------------------------------------------
# 6. Supersession. Real replacement edges with effective dates, which allows
#    chains to be walked in order and terminal dead ends to be detected.
# ---------------------------------------------------------------------------
step("edge_superseded", """
    SELECT NIIN               AS niin_from,             -- the item being replaced
           CANCELLED_NIIN     AS niin_to,               -- its replacement
           CANCELLED_NIIN_FSC AS replacement_fsc,       -- the replacement may sit in a different supply class
           NIIN_STAT_CD       AS status_code,           -- why the cancellation happened
           EFF_DATE           AS effective_date         -- when, so chains can be ordered
    FROM part_cancelled
    WHERE CANCELLED_NIIN IS NOT NULL
      AND CANCELLED_NIIN <> NIIN                        -- guards against self-referencing rows
""")                                                    # a recursive query over this table yields full chains later

# ---------------------------------------------------------------------------
# 7. Historical reference numbers. Signals that a quoted number is no longer
#    the current one, which is a common real-world request pattern.
# ---------------------------------------------------------------------------
step("flag_historical_pn", """
    SELECT NIIN, pn_raw, pn_norm, CAGE_CODE, RNCC, RNVC
    FROM part_number_norm
    WHERE RNVC = '9'                                    -- was the design control reference, now inactive or superseded
       OR RNCC = 'E'                                    -- replaced reference number from a cancel-use action
""")                                                    # used when a requester quotes a number that has since been retired

# ---------------------------------------------------------------------------
# 8. Non-procurable items. The one usable signal in the standardization
#    segment, which is otherwise almost entirely a single code.
# ---------------------------------------------------------------------------
step("flag_not_procurable", """
    SELECT NIIN, RELATED_NSN, ISC, DT_STDZN_DEC
    FROM part_standardization
    WHERE ISC = '3'                                     -- accepted as not authorized for procurement, per item reduction study
""")                                                    # small, but a legitimate exception class in its own right

# ---------------------------------------------------------------------------
# Summary. The cluster size distribution matters more than the raw edge
# count: a handful of very large clusters would suggest the spec-number
# guard is still letting something through.
# ---------------------------------------------------------------------------
print()                                                 # spacing before the summary block
print(f"specification numbers set aside (>{SPEC_THRESHOLD} items): {n_spec:,}")   # states the guard's effect explicitly

print()                                                 # spacing
print("SAME_AS cluster sizes (items linked to N others):")      # distribution rather than a single aggregate
dist = con.execute("""
    WITH degree AS (                                    -- how many partners each item has in the equivalence graph
        SELECT niin_a AS niin FROM edge_same_as
        UNION ALL
        SELECT niin_b FROM edge_same_as                 -- UNION ALL so both ends of every edge are counted
    ),
    counted AS (
        SELECT niin, count(*) AS n FROM degree GROUP BY niin
    )
    SELECT CASE WHEN n = 1 THEN '1'
                WHEN n = 2 THEN '2'
                WHEN n BETWEEN 3 AND 5   THEN '3-5'
                WHEN n BETWEEN 6 AND 20  THEN '6-20'
                ELSE '21+' END AS bucket,
           count(*) AS niins
    FROM counted
    GROUP BY bucket
    ORDER BY min(n)                                     -- order buckets by their lowest member, not alphabetically
""").fetchall()                                         # a long tail in the 21+ bucket would mean the guard needs tightening
for bucket, niins in dist:                              # one line per bucket
    print(f"  linked to {bucket:<6} {niins:>10,} items")        # reads as a sentence rather than a bare table row

print()                                                 # trailing spacing
print("done")                                           # explicit completion marker