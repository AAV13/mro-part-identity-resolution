import duckdb                                           # read the working database
con = duckdb.connect("data/mro.duckdb", read_only=True) # read_only: inspection only
for reason, n in con.execute("""
    SELECT seed_reason, count(*) AS n
    FROM sim_stocked_part
    GROUP BY seed_reason
    ORDER BY n DESC
""").fetchall():                                        # one row per seeded case
    print(f"  {reason:<18} {n:>8,}")                    # aligned, same format as the build script