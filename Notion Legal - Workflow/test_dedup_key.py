"""Reproduces the TNH-DRAFT-429 regenerate failure against the REAL dedup-key
source lines lifted out of watch_drafts.py's poll loop."""
import io, re, sys

SRC = io.open("watch_drafts.py", encoding="utf-8").read()

# Lift the real key block out of main()'s loop: the two rid assignments and
# the status guard between them. Fail loudly if the shape changed.
m = re.search(
    r"^(\s*)rid = (f'\{record\[\"id\"\]\}[^\n]*')\n"
    r"(?:.|\n)*?"
    r"^\s*if status == \"create draft\":\n"
    r"^\s*rid = (f'\{rid\}[^\n]*')\n",
    SRC, re.M)
assert m, "dedup-key block not found in source -- did the poll loop change?"
BASE_EXPR, BUMP_EXPR = m.group(2), m.group(3)
print(f"base key expr: {BASE_EXPR}\nbumped by:     {BUMP_EXPR}\n")

def key(record, status, atype, linked, has_url):
    ns = {"record": record, "status": status, "atype": atype,
          "linked": linked, "has_url": has_url}
    ns["rid"] = eval(BASE_EXPR, {}, ns)
    if status == "create draft":
        ns["rid"] = eval(BUMP_EXPR, {}, ns)
    return ns["rid"]

fails = []
def check(label, a, b, want_same):
    same = (a == b)
    ok = same == want_same
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    print(f"        keys {'MATCH (deduped)' if same else 'DIFFER (reprocessed)'};"
          f" wanted {'match' if want_same else 'differ'}")
    if not ok: fails.append(label)

ID = "416e7b46-8ee7-80e5-8c7c-f8339217a1ff"   # the real Kasbo row

print("── the live bug: force a regenerate by clearing the doc link ──")
# First run, 16:28Z: status 'create draft', master linked, no url yet.
first = key({"id": ID, "last_edited_time": "2026-11-12T16:28:00.000Z"},
            "create draft", "exclusive license", True, False)
# Now: url cleared, status set back to 'create draft'. Row edited at 18:46Z.
retry = key({"id": ID, "last_edited_time": "2026-11-12T18:46:00.000Z"},
            "create draft", "exclusive license", True, False)
check("clearing the link re-triggers generation", first, retry, want_same=False)

print("\n── an untouched row must NOT be reprocessed every 60s ──")
same_poll = key({"id": ID, "last_edited_time": "2026-11-12T18:46:00.000Z"},
                "create draft", "exclusive license", True, False)
check("unchanged row stays deduped", retry, same_poll, want_same=True)

print("\n── emailing must stay conservative: no resend on an edit ──")
e1 = key({"id": ID, "last_edited_time": "2026-11-12T16:00:00.000Z"},
         "emailed for review", "license agreement", True, True)
e2 = key({"id": ID, "last_edited_time": "2026-11-12T19:00:00.000Z"},
         "emailed for review", "license agreement", True, True)
check("an edited row does NOT re-send the email", e1, e2, want_same=True)

print("\n── the documented behaviours still hold ──")
nolink = key({"id": ID, "last_edited_time": "t"}, "create draft", "exclusive license", False, False)
linked = key({"id": ID, "last_edited_time": "t"}, "create draft", "exclusive license", True, False)
check("linking the master re-triggers", nolink, linked, want_same=False)
notype = key({"id": ID, "last_edited_time": "t"}, "create draft", "", True, False)
typed  = key({"id": ID, "last_edited_time": "t"}, "create draft", "exclusive license", True, False)
check("filling the agreement type re-triggers", notype, typed, want_same=False)
other = key({"id": "different-page", "last_edited_time": "t"},
            "create draft", "exclusive license", True, False)
check("different rows never collide", typed, other, want_same=False)

print(f"\n{'ALL PASS' if not fails else str(len(fails))+' FAILURE(S): '+', '.join(fails)}")
sys.exit(1 if fails else 0)
