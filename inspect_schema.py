import csv, glob, sqlite3

with open("dataset/marketing_requests.csv", encoding="utf-8") as f:
    print("REQ:", next(csv.reader(f)))

for p in sorted(glob.glob("dataset/*.sqlite")):
    conn = sqlite3.connect(p)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    cols = [(t, [c[1] for c in conn.execute(f"PRAGMA table_info({t})")]) for t in tables]
    print(p, cols)
    conn.close()