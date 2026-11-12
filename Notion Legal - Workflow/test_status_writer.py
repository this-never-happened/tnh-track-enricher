"""Exercises the REAL set_draft_status source against a stubbed Notion that
rejects exactly the options Notion rejects today."""
import ast, io, sys

SRC = io.open("watch_drafts.py", encoding="utf-8").read()
tree = ast.parse(SRC)

REAL_OPTIONS = {  # the 15 options that exist on the live 'status' property
    "not started","followed up","good to send for signatures","create draft",
    "to review","ready to be sent","emailed for review",
    "emailed for review awaiting response","with team hoare",
    "instruction request","⚠️ missing email","⚠️ terms changed",
    "sent for signature","fully executed","archive"}

calls = []
class Resp:
    def __init__(self, code, text=""): self.status_code, self.text = code, text
class FakeRequests:
    def patch(self, url, headers=None, json=None):
        name = json["properties"]["status"]["status"]["name"]
        calls.append(name)
        if name in REAL_OPTIONS:
            return Resp(200)
        return Resp(400, '{"code":"validation_error","message":'
                         f'"%s is not a valid option"}}' % name)
    def post(self, *a, **k): return Resp(200)

ns = {"requests": FakeRequests(), "notion_headers": lambda: {}}
want = {"set_draft_status", "comment_on_draft"}
got = set()
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in want:
        exec(compile(ast.Module([node], []), "<src>", "exec"), ns); got.add(node.name)
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id.startswith("EMAIL_FAILED"):
                exec(compile(ast.Module([node], []), "<src>", "exec"), ns)
assert got == want, f"missing {want-got}"

sds = ns["set_draft_status"]
PREF, FB = ns["EMAIL_FAILED_STATUS"], ns["EMAIL_FAILED_FALLBACK"]
print(f"preferred={PREF!r}  fallback={FB!r}\n")

fails = []
def check(label, got_v, want_v, got_calls=None, want_calls=None):
    ok = got_v == want_v and (want_calls is None or got_calls == want_calls)
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    print(f"        returned={got_v!r}  want={want_v!r}")
    if want_calls is not None:
        print(f"        attempted={got_calls!r}  want={want_calls!r}")
    if not ok: fails.append(label)

print("── the live failure, now handled ──")
calls.clear()
r = sds("page1", PREF, FB)
check("missing option falls back to a real one", r, FB, list(calls), [PREF, FB])

print("\n── an option that exists is written directly ──")
calls.clear()
r = sds("page2", "⚠️ missing email")
check("no fallback attempted when the first lands", r, "⚠️ missing email",
      list(calls), ["⚠️ missing email"])

print("\n── no fallback supplied: must report failure, not pretend ──")
calls.clear()
r = sds("page3", PREF)
check("returns None when nothing lands", r, None, list(calls), [PREF])

print("\n── both bogus: still None, both attempted ──")
calls.clear()
r = sds("page4", "nope one", "nope two")
check("exhausts the chain then gives up", r, None, list(calls), ["nope one", "nope two"])

print("\n── the pre-fix behaviour is genuinely gone ──")
calls.clear()
r = sds("page5", PREF, FB)
check("a rejected write NEVER reports success", r is not None and r in REAL_OPTIONS, True)

print(f"\n{'ALL PASS' if not fails else str(len(fails))+' FAILURE(S): '+', '.join(fails)}")
sys.exit(1 if fails else 0)
