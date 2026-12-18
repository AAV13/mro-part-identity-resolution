"""
Quick structural look at a single CSV: row count, column names, and the
first few rows printed vertically. Used to inspect FLIS segment files
before committing to a schema, since FLIS exports are wide and coded.
"""

import sys                                              # to take the file path as a command line argument
import duckdb                                           # reads the CSV without loading it fully into memory

path = sys.argv[1]                                      # the CSV to inspect, passed on the command line
n_rows = int(sys.argv[2]) if len(sys.argv) > 2 else 3   # how many sample rows to show; 3 is enough to spot coded vs decoded fields

con = duckdb.connect()                                  # in-memory connection, nothing persisted
con.execute(f"""
    CREATE VIEW t AS
    SELECT * FROM read_csv_auto('{path}', all_varchar=true)
""")                                                    # all_varchar defers type inference so dirty columns cannot abort the read

total = con.execute("SELECT count(*) FROM t").fetchone()[0]        # full row count for this file
cols = [c[0] for c in con.execute("DESCRIBE t").fetchall()]        # column names only; DESCRIBE also returns types we do not need here

print(f"file: {path}")                                  # echo the path so output is identifiable when several files are checked
print(f"rows: {total:,}")                               # thousands separator for readability
print(f"columns: {len(cols)}")                          # width matters: FLIS segments can be very wide
print("-" * 60)                                         # separator before the column list
for c in cols:                                          # one column name per line
    print(f"  {c}")                                     # indent to nest under the header

sample = con.execute(f"SELECT * FROM t LIMIT {n_rows}").fetchall() # grab the first few rows as tuples
for i, row in enumerate(sample, start=1):               # enumerate so each sample row is numbered
    print("-" * 60)                                     # separator between sample rows
    print(f"ROW {i}")                                   # label so the vertical fields below are clearly grouped
    for col, val in zip(cols, row):                     # pair each column name with its value for vertical printing
        shown = (val[:80] if val else val)              # truncate long values so wide text fields do not wrap
        print(f"  {col:<35} {shown}")                   # left-align the column name in a fixed width so values line up