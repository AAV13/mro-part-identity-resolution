"""
Builds the simulated operational layer: three plants and their inventory.

This is the only invented data in the project. Every table it creates is
prefixed sim_ so the distinction is visible in any query, screenshot or
README section.

Parts are not sampled uniformly. The stocked set is deliberately seeded
with items that exercise each case the resolver must handle - superseded
numbers, ambiguous numbers, duplicates, non-procurable items, and items
with no recorded attributes - and each row records which case it seeds.
"""

import duckdb                                           # the working database already holds the real catalogue tables

con = duckdb.connect("data/mro.duckdb")                 # read-write: this script adds the sim_ tables
con.execute("SELECT setseed(0.42)")                     # fixed seed so the simulated layer is reproducible across rebuilds

print("building simulated plant layer")                 # header for the run
print()                                                 # blank line before the table report

# ---------------------------------------------------------------------------
# Three plants. Kept deliberately generic: the point is that stock sits in
# more than one place, not that any particular site is modelled.
# ---------------------------------------------------------------------------
con.execute("""
    CREATE OR REPLACE TABLE sim_plant AS
    SELECT * FROM (VALUES
        ('P01', 'North Works',   'maintenance stores'),  -- each row is plant code, name, and what the storeroom serves
        ('P02', 'Harbour Plant', 'maintenance stores'),
        ('P03', 'Central Depot', 'consolidated spares')
    ) AS t(plant_code, plant_name, store_type)
""")                                                    # a VALUES list rather than a CSV: three rows do not need a file
print(f"  sim_plant                {con.execute('SELECT count(*) FROM sim_plant').fetchone()[0]:>10,} rows")

# ---------------------------------------------------------------------------
# The stocked set. Built as a union of targeted samples so that each case
# the resolver must handle is present in inventory, with seed_reason naming
# which case the part was chosen to exercise.
# ---------------------------------------------------------------------------
con.execute("""
    CREATE OR REPLACE TABLE sim_stocked_part AS

    -- Items that have been superseded. The primary case: someone quotes a
    -- number for a part that has since been replaced.
    SELECT DISTINCT niin_from AS NIIN, 'superseded' AS seed_reason
    FROM (SELECT niin_from FROM edge_superseded ORDER BY random() LIMIT 600)

    UNION

    -- Items on the receiving end of a supersession, so chains have somewhere
    -- to land rather than terminating outside the stocked set.
    SELECT DISTINCT e.niin_to, 'replacement'
    FROM edge_superseded e
    SEMI JOIN part_master m ON e.niin_to = m.NIIN        -- only replacements that exist inside the three target classes
    WHERE e.niin_to IN (SELECT niin_to FROM edge_superseded ORDER BY random() LIMIT 600)

    UNION

    -- Both sides of high-confidence duplicate pairs, so cross-number
    -- equivalence lookups have real answers to find.
    SELECT DISTINCT niin_a, 'duplicate_pair' FROM edge_same_as WHERE confidence_tier = 'same_cage'
    UNION
    SELECT DISTINCT niin_b, 'duplicate_pair' FROM edge_same_as WHERE confidence_tier = 'same_cage'

    UNION

    -- Items whose part numbers the source itself flags as insufficient to
    -- identify them. These are the cases the agent must escalate on.
    SELECT DISTINCT niin_a, 'ambiguous'
    FROM (SELECT niin_a FROM edge_ambiguous ORDER BY random() LIMIT 400)

    UNION

    -- Items that cannot be procured, per a formal item reduction study.
    SELECT DISTINCT NIIN, 'not_procurable'
    FROM (SELECT NIIN FROM flag_not_procurable ORDER BY random() LIMIT 300)

    UNION

    -- Well-described items: the clean path, and the population the
    -- compatibility checks can actually operate on.
    SELECT DISTINCT NIIN, 'well_described'
    FROM (
        SELECT c.NIIN
        FROM part_characteristics c
        GROUP BY c.NIIN
        HAVING count(*) >= 5                            -- five or more recorded attributes
        ORDER BY random()
        LIMIT 700
    )

    UNION

    -- Items with no recorded attributes at all, where the honest answer is
    -- that nothing can be verified.
    SELECT DISTINCT m.NIIN, 'no_attributes'
    FROM (
        SELECT m.NIIN
        FROM part_master m
        ANTI JOIN part_characteristics c ON m.NIIN = c.NIIN   -- items absent from the characteristics table entirely
        ORDER BY random()
        LIMIT 400
    ) m
""")                                                    # UNION rather than UNION ALL: a part may qualify under two reasons, keep it once
print(f"  sim_stocked_part         {con.execute('SELECT count(*) FROM sim_stocked_part').fetchone()[0]:>10,} rows")

# ---------------------------------------------------------------------------
# Inventory. Not every part sits at every plant - that asymmetry is the
# whole point, since it is what makes a cross-site lookup worth doing.
# Quantities are skewed low to reflect how spares actually sit on shelves.
# ---------------------------------------------------------------------------
con.execute("""
    CREATE OR REPLACE TABLE sim_inventory AS
    SELECT s.NIIN,                                      -- the stocked item
           p.plant_code,                                -- where it sits
           CAST(                                       -- quantity on hand, skewed toward small numbers
               CASE WHEN random() < 0.45 THEN 0 + floor(random() * 3)      -- most lines carry 0 to 2
                    WHEN random() < 0.85 THEN 3 + floor(random() * 12)     -- some carry a working quantity
                    ELSE 20 + floor(random() * 60) END                     -- a few are bulk consumables
           AS INTEGER)                              AS qty_on_hand,
           CAST(1 + floor(random() * 6) AS INTEGER) AS reorder_point,       -- a flat synthetic trigger, not a forecast
           CAST(7 + floor(random() * 80) AS INTEGER) AS lead_time_days,     -- plausible spread for industrial spares
           'B' || CAST(10 + floor(random() * 89) AS INTEGER)
                || '-' || CAST(1 + floor(random() * 9) AS INTEGER) AS bin   -- a bin label, so answers can name a physical location
    FROM sim_stocked_part s
    CROSS JOIN sim_plant p                              -- start from every part-plant combination
    WHERE random() < 0.55                               -- then keep about half, so coverage differs between sites
""")                                                    # no consumption history is generated: forecasting invented demand proves nothing
print(f"  sim_inventory            {con.execute('SELECT count(*) FROM sim_inventory').fetchone()[0]:>10,} rows")

print()                                                 # spacing before the composition report
print("stocked set composition (which case each part seeds):")              # this breakdown is the index for the eval harness
for reason, n in con.execute("""
    SELECT seed_reason, count(*) AS n
    FROM sim_stocked_part
    GROUP BY seed_reason
    ORDER BY n DESC
""").fetchall():                                        # one line per seeded case
    print(f"  {reason:<18} {n:>8,}")                    # aligned so the balance between cases is visible

print()                                                 # spacing
multi = con.execute("""
    SELECT count(*) FROM (
        SELECT NIIN FROM sim_inventory
        WHERE qty_on_hand > 0
        GROUP BY NIIN
        HAVING count(DISTINCT plant_code) > 1           -- held with stock at more than one site
    )
""").fetchone()[0]                                      # the population where a cross-site answer is possible at all
print(f"parts held with stock at more than one plant: {multi:,}")            # sanity check that the asymmetry produced something useful
print()                                                 # trailing spacing
print("done - all tables above are simulated, prefix sim_")                 # restates the provenance boundary at the end of the run