"""Tests the REAL source text of watch_drafts.py, pulled out by AST / line
extraction, so a passing test cannot be passing against a retyped copy."""
import ast, io, re, sys

SRC = io.open("watch_drafts.py", encoding="utf-8").read()
tree = ast.parse(SRC)
ns = {"re": re}

# ---- pull the module constants and the commitment functions out of source ----
want_funcs = {"commitment_type_label", "product_commitment_phrase"}
want_consts = {"EMAIL_RE", "_COMMITMENT_LABELS", "_COMMITMENT_TBC"}
found_funcs, found_consts = set(), set()
try:
    from num2words import num2words
    ns["num2words"] = num2words
except ImportError:
    print("SKIP: num2words not installed locally"); sys.exit(2)

for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in want_funcs:
        exec(compile(ast.Module([node], []), "<src>", "exec"), ns)
        found_funcs.add(node.name)
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in want_consts:
                exec(compile(ast.Module([node], []), "<src>", "exec"), ns)
                found_consts.add(t.id)

assert found_funcs == want_funcs, f"missing functions: {want_funcs - found_funcs}"
assert found_consts == want_consts, f"missing constants: {want_consts - found_consts}"

# ---- pull the splitter's two real lines out of source ----
lines = SRC.splitlines()
split_src = [l.strip() for l in lines
             if l.strip().startswith(("candidates ", "valid_emails "))]
assert len(split_src) == 2, f"expected 2 splitter lines, got {split_src}"
SPLITTER = "\n".join(split_src)
print("splitter under test:\n  " + "\n  ".join(split_src) + "\n")

def split_emails(raw):
    local = dict(ns); local["to_email_raw"] = raw
    exec(SPLITTER, local)
    return local["valid_emails"]

fails = []
def check(label, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {label}\n        got={got!r}\n       want={want!r}")
    if not ok: fails.append(label)

print("── email splitting ──")
# The exact value that wedged TNH-DRAFT-312.
check("space-separated (the live bug)",
      split_emails("alexk@produkt.ca willis@produkt.ca"),
      ["alexk@produkt.ca", "willis@produkt.ca"])
check("comma-separated still works",
      split_emails("a@x.com, b@y.com"), ["a@x.com", "b@y.com"])
check("semicolons (Outlook paste)",
      split_emails("a@x.com; b@y.com"), ["a@x.com", "b@y.com"])
check("mixed + newline + tabs",
      split_emails(" a@x.com,\tb@y.com\n c@z.co.uk "),
      ["a@x.com", "b@y.com", "c@z.co.uk"])
check("single address", split_emails("solo@x.com"), ["solo@x.com"])
check("junk is dropped, good kept",
      split_emails("notanemail a@x.com no@domain"), ["a@x.com"])
check("all junk -> empty (triggers the failed status)",
      split_emails("tbc n/a"), [])
check("empty string -> empty", split_emails(""), [])

print("\n── product commitment phrasing ──")
pcp = ns["product_commitment_phrase"]
TBC = ns["_COMMITMENT_TBC"]
check("1 album", pcp(1, "album"), "One (1) Album")
check("1 ep", pcp(1, "ep"), "One (1) EP")
check("1 single", pcp(1, "single"), "One (1) Single")
check("2 albums pluralise", pcp(2, "album"), "Two (2) Albums")
check("3 eps pluralise", pcp(3, "ep"), "Three (3) EPs")
check("count None -> TBC", pcp(None, "album"), TBC)
check("kind None -> TBC", pcp(1, None), TBC)
check("both None (the LIVE Kasbo row) -> TBC", pcp(None, None), TBC)
check("zero -> TBC", pcp(0, "album"), TBC)
check("negative -> TBC", pcp(-1, "album"), TBC)
check("non-numeric -> TBC", pcp("lots", "album"), TBC)
check("float 1.0 from Notion number", pcp(1.0, "album"), "One (1) Album")
check("unknown kind title-cased", pcp(1, "mixtape"), "One (1) Mixtape")
check("unknown kind plural", pcp(2, "mixtape"), "Two (2) Mixtapes")

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILURE(S): ' + ', '.join(fails)}")
sys.exit(1 if fails else 0)
