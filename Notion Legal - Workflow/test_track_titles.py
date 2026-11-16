"""126.1 D-02: track titles from the portal, Notion per-id fallback.

Script-style like test_status_writer.py: run from this directory,
`python3 test_track_titles.py`, exits 1 on any failure. Exercises track_titles
directly with a fake HTTP get, then checks the REAL worker sources.
"""
import ast, io, sys

import track_titles as TT

KEY = "sb-secret-key-do-not-log"
URL = "https://example.supabase.co"
A = "1fbe7b46-8ee7-8000-8000-00000000000a"
B = "1fbe7b46-8ee7-8000-8000-00000000000b"
C = "1fbe7b46-8ee7-8000-8000-00000000000c"

fails = []
def check(label, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    if not ok:
        print(f"        got={got!r}\n        want={want!r}")
        fails.append(label)

class Resp:
    def __init__(self, code, rows):
        self.status_code, self._rows = code, rows
    def json(self):
        return self._rows

class FakeGet:
    def __init__(self, rows=None, code=200, exc=None):
        self.rows, self.code, self.exc, self.calls = rows or [], code, exc, []
    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        if self.exc:
            raise self.exc
        return Resp(self.code, self.rows)

class Fallback:
    def __init__(self, titles=None):
        self.titles, self.calls = titles or {}, []
    def __call__(self, pid):
        self.calls.append(pid)
        return self.titles.get(pid, "")

def run(ids, get, fb, url=URL, key=KEY):
    TT._warned = False
    logs = []
    out = TT.resolve_track_titles(ids, fb, url=url, key=key, get=get, log=logs.append)
    return out, logs

print("── one portal request, order kept ──")
g = FakeGet([{"notion_page_id": B, "title": "Bravo"}, {"notion_page_id": A, "title": "Alpha"}])
fb = Fallback()
out, logs = run([A, B], g, fb)
check("titles in input order", out, ["Alpha", "Bravo"])
check("exactly one GET", len(g.calls), 1)
c = g.calls[0]
check("GET url", c["url"], f"{URL}/rest/v1/tracks")
check("select", c["params"]["select"], "notion_page_id,title")
check("in() filter, hyphenated", c["params"]["notion_page_id"], f"in.({A},{B})")
check("apikey header", c["headers"]["apikey"], KEY)
check("bearer header", c["headers"]["Authorization"], f"Bearer {KEY}")
check("timeout 20", c["timeout"], 20)
check("no fallback when the portal answers", fb.calls, [])
check("no warning when the portal answers", logs, [])

print("\n── id forms all match a hyphenated stored id ──")
for label, form in [("unhyphenated", A.replace("-", "")), ("upper-case", A.upper()),
                    ("mixed", A.replace("-", "", 2).upper())]:
    g = FakeGet([{"notion_page_id": A, "title": "Alpha"}])
    fb = Fallback()
    out, _ = run([form], g, fb)
    check(f"{label} id matches", out, ["Alpha"])
    check(f"{label} id sent hyphenated", g.calls[0]["params"]["notion_page_id"], f"in.({A})")
    check(f"{label} id: no fallback", fb.calls, [])
g = FakeGet([{"notion_page_id": A.replace("-", "").upper(), "title": "Alpha"}])
out, _ = run([A], g, Fallback())
check("stored-side normalised too", out, ["Alpha"])

print("\n── a non-id never enters the filter (T-126.1-04) ──")
evil = "x),title.eq.(y"
g = FakeGet([{"notion_page_id": A, "title": "Alpha"}])
fb = Fallback({evil: "From Notion"})
out, _ = run([A, evil], g, fb)
check("evil id absent from the in() list", g.calls[0]["params"]["notion_page_id"], f"in.({A})")
check("evil id goes to fallback", (out, fb.calls), (["Alpha", "From Notion"], [evil]))
g = FakeGet()
out, _ = run([evil], g, Fallback())
check("only invalid ids: no HTTP call", len(g.calls), 0)

print("\n── Supabase unset / failing -> fallback for every id ──")
for label, kw in [("url unset", {"url": ""}), ("key unset", {"key": ""})]:
    g = FakeGet([{"notion_page_id": A, "title": "Alpha"}])
    fb = Fallback({A: "nA", B: "nB"})
    out, logs = run([A, B], g, fb, **kw)
    check(f"{label}: no HTTP call", len(g.calls), 0)
    check(f"{label}: every id from Notion", (out, fb.calls), (["nA", "nB"], [A, B]))
    check(f"{label}: one warning", len(logs), 1)
for label, g in [("HTTP 500", FakeGet([{"notion_page_id": A, "title": "Alpha"}], code=500)),
                 ("HTTP 401", FakeGet(code=401)),
                 ("exception", FakeGet(exc=RuntimeError(f"boom {KEY}")))]:
    fb = Fallback({A: "nA", B: "nB"})
    out, logs = run([A, B], g, fb)
    check(f"{label}: every id from Notion", (out, fb.calls), (["nA", "nB"], [A, B]))
    check(f"{label}: warning names the reason, never the key",
          (len(logs), any(KEY in l for l in logs), all(l.startswith("WARNING") for l in logs)),
          (1, False, True))

print("\n── per-id fallback ──")
g = FakeGet([{"notion_page_id": A, "title": "Alpha"}, {"notion_page_id": B, "title": "  "}])
fb = Fallback({B: "nB"})
out, logs = run([A, B, C], g, fb)
check("missing + blank rows fall back, others don't", (out, fb.calls), (["Alpha", "nB", ""], [B, C]))
check("'' when neither store knows", out[2], "")
check("warning once, names the count", logs, ["WARNING track titles: using Notion for 2 id(s): no portal row / blank title"])
check("key never logged", any(KEY in l for l in logs), False)
check("empty input", run([], FakeGet(), Fallback()), ([], []))

print("\n── the warning is once per PROCESS ──")
TT._warned = False
logs = []
for _ in range(3):
    TT.resolve_track_titles([A], Fallback(), url="", key="", get=FakeGet(), log=logs.append)
check("three fallbacks, one warning", len(logs), 1)

print("\n── the REAL worker sources ──")
WD = io.open("watch_drafts.py", encoding="utf-8").read()
PE = io.open("process_executed.py", encoding="utf-8").read()
ast.parse(WD); ast.parse(PE)
check("watch_drafts: no resolve_names(data[\"track_ids\"])", 'resolve_names(data["track_ids"])' in WD, False)
check("watch_drafts: both sites use resolve_track_names",
      WD.count('resolve_track_names(data["track_ids"])'), 2)
check("watch_drafts: artist/project names stay on resolve_names",
      ('resolve_names(data["main_artist_ids"])' in WD, 'resolve_names(data["project_ids"])' in WD), (True, True))
for name, src in [("watch_drafts", WD), ("process_executed", PE)]:
    check(f"{name}: imports resolve_track_titles", "from track_titles import resolve_track_titles" in src, True)
    check(f"{name}: never os.environ[\"SUPABASE_", 'os.environ["SUPABASE_' in src or "os.environ['SUPABASE_" in src, False)

# process_executed's main function: track_ids are resolved by ONE resolve_track_titles
# call, and nothing iterates track_ids calling get_track_info / notion_get_page.
tree = ast.parse(PE)
def calls_in(node):
    return [n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
track_loops = [n for n in ast.walk(tree) if isinstance(n, ast.For) and "track_ids" in ast.unparse(n.iter)]
bad = [ast.unparse(n.iter) for n in track_loops
       if {"get_track_info", "notion_get_page"} & set(calls_in(n))]
check("process_executed: no track loop reads Notion", bad, [])
check("process_executed: get_track_info gone", "get_track_info(" in PE, False)
check("process_executed: one resolve_track_titles call", calls_in(tree).count("resolve_track_titles"), 1)
check("process_executed: docstring no longer claims TNH-TRACK", "TNH-TRACK" in PE, False)

print(f"\n{len(fails)} failure(s)")
sys.exit(1 if fails else 0)
