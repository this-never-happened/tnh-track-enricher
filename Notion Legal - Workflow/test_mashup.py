"""Mash-up side letter (Pete 2026-12-01). Script-style like the other tests:
`python3 test_mashup.py`, exits 1 on any failure. Pulls the REAL functions and
constants out of watch_drafts.py by AST, so it can't pass against a retyped copy."""
import ast, io, re, sys
from datetime import datetime

try:
    from num2words import num2words
except ImportError:
    print("SKIP: num2words not installed locally"); sys.exit(2)

SRC = io.open("watch_drafts.py", encoding="utf-8").read()
tree = ast.parse(SRC)
ns = {"re": re, "datetime": datetime, "num2words": num2words}
want = {"mashup_address", "pct_to_words", "format_long_date", "build_mashup_replacements"}
consts = {"MASHUP_TEMPLATE_ID", "MASHUP_TYPES", "TEMPLATE_MAP"}
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in want:
        exec(compile(ast.Module([node], []), "<src>", "exec"), ns)
    if isinstance(node, ast.Assign) and any(getattr(t, "id", None) in consts for t in node.targets):
        exec(compile(ast.Module([node], []), "<src>", "exec"), ns)

fails = []
def check(label, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    if not ok:
        print(f"        got={got!r}\n        want={want!r}"); fails.append(label)

# Every placeholder in the live Google Doc template (read 2026-12-01).
TEMPLATE_PLACEHOLDERS = {
    "{{LETTER_DATE}}", "{{ARTIST_LEGAL_NAME}}", "{{ARTIST_ADDRESS}}",
    "{{ORIGINAL_AGREEMENT_DATE}}", "{{TRACK_TITLE}}",
    "{{MASTER_ROYALTY_PCT_WORDS}}", "{{MASTER_ROYALTY_PCT}}",
    "{{COMP_ROYALTY_PCT_WORDS}}", "{{COMP_ROYALTY_PCT}}", "{{ARTIST_LEGAL_NAME_CAPS}}",
}

# Every Notion option spelling routes to the mash-up template, and the
# dispatcher recognises the same set the template map does.
for t in ("mash up", "mash up agreement", "mashup"):
    check(f"TEMPLATE_MAP[{t!r}]", ns["TEMPLATE_MAP"].get(t), "1tRSkDUPgHr4aldT_Ahsz2rRM_CF8cHUxKNg334nWy_I")
    check(f"{t!r} in MASHUP_TYPES", t in ns["MASHUP_TYPES"], True)
check("dispatch branch uses MASHUP_TYPES", "elif agreement_type in MASHUP_TYPES:" in SRC, True)

# Draft 433 as it sits in Notion: Daniel Goldstein, 18.75% master, 16.67% comp.
data = {"royaltor_raw": "Daniel Goldstein", "contracting_address": "1 Example Road, London",
        "master_split": round(0.1875 * 100, 4), "publishing_split": round(0.16670000000000001 * 100, 4)}
r = ns["build_mashup_replacements"](data, "1 December 2026", "Stay Still (TNH Mash Up)", "19 April 2023")
check("covers exactly the template's placeholders", set(r), TEMPLATE_PLACEHOLDERS)
check("master pct", r["{{MASTER_ROYALTY_PCT}}"], "18.75")
check("master words", r["{{MASTER_ROYALTY_PCT_WORDS}}"], "Eighteen Point Seventy-Five")
check("comp pct (float noise removed)", r["{{COMP_ROYALTY_PCT}}"], "16.67")
check("caps name", r["{{ARTIST_LEGAL_NAME_CAPS}}"], "DANIEL GOLDSTEIN")
check("original date", r["{{ORIGINAL_AGREEMENT_DATE}}"], "19 April 2023")
check("no value is empty", [k for k, v in r.items() if not v], [])

# 50/50 prints a whole number; missing data prints visible markers, never blanks.
r = ns["build_mashup_replacements"](
    {"royaltor_raw": "Jack Casey", "contracting_address": "", "master_split": 50.0, "publishing_split": None},
    "1 December 2026", "[Track TBC]", "")
check("whole pct", r["{{MASTER_ROYALTY_PCT}}"], "50")
check("missing comp pct", (r["{{COMP_ROYALTY_PCT}}"], r["{{COMP_ROYALTY_PCT_WORDS}}"]), ("[TBC]", "[TBC]"))
check("missing address", r["{{ARTIST_ADDRESS}}"], "[Address TBC]")
check("missing original date", r["{{ORIGINAL_AGREEMENT_DATE}}"], "[Original agreement date TBC]")

# Draft 432 exactly as Notion holds it: typo'd row title, artist-record name,
# address carrying its own "Le Youth c/o" and a line break mid-street.
r = ns["build_mashup_replacements"](
    {"royaltor_raw": "Wesley Quinoez", "royaltor_legal_name": "Wesley Quinonez",
     "contracting_address": "Le Youth c/o Valkyrie Music Group LLC, 1155 N La\nCienega Blvd, Suite 1212, West Hollywood, CA 90069",
     "master_split": 18.75, "publishing_split": 16.67},
    "1 December 2026", "Stay, I Will Leave A Light On", "19 April 2023")
check("legal name from artist record", r["{{ARTIST_LEGAL_NAME}}"], "Wesley Quinonez")
check("address loses its own c/o + line break", r["{{ARTIST_ADDRESS}}"],
      "Valkyrie Music Group LLC, 1155 N La Cienega Blvd, Suite 1212, West Hollywood, CA 90069")
check("plain address untouched", ns["mashup_address"]("1 Example Road, London"), "1 Example Road, London")

check("date from Notion", ns["format_long_date"]("2023-04-19"), "19 April 2023")
check("datetime from Notion", ns["format_long_date"]("2025-11-24T21:20:00.000Z"), "24 November 2025")
check("bad date", ns["format_long_date"]("nonsense"), "")

# ---- naming: drafting worker (filename + review email) ----
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name == "party_name":
        exec(compile(ast.Module([node], []), "<src>", "exec"), ns)
    if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "MASHUP_LABEL" for t in node.targets):
        exec(compile(ast.Module([node], []), "<src>", "exec"), ns)
row432 = {"agreement_type": "mash up", "royaltor_raw": "Wesley Quinoez", "royaltor_legal_name": "Wesley Quinonez"}
check("mash-up party = artist-record name", ns["party_name"](row432), "Wesley Quinonez")
check("trailing space trimmed", ns["party_name"]({**row432, "royaltor_legal_name": "Jack Casey "}), "Jack Casey")
check("other types keep the row title", ns["party_name"]({**row432, "agreement_type": "remix agreement"}), "Wesley Quinoez")
check("filename uses party_name", "f\"{party_name(data)} - {track_list_filename}_\"" in SRC, True)
check("review email uses party_name", "contributor_name = party_name(data)," in SRC, True)
check("email labels it a side letter", "type_label = MASHUP_LABEL" in SRC and ns["MASHUP_LABEL"] == "Mash Up Side Letter", True)

# ---- naming: executed-agreement worker, run for real with fake Notion/Drive ----
PSRC = io.open("process_executed.py", encoding="utf-8").read()
ptree = ast.parse(PSRC)
pns = {"re": re}
for node in ptree.body:
    if isinstance(node, ast.FunctionDef) and node.name in {"title_case_type", "project_suffix", "build_side_name", "create_side_agreement"}:
        exec(compile(ast.Module([node], []), "<src>", "exec"), pns)
    if isinstance(node, ast.Assign) and any(getattr(t, "id", None) in {"MASHUP_TYPES", "MASHUP_LABEL", "SIDE_AGREEMENTS_DB"} for t in node.targets):
        exec(compile(ast.Module([node], []), "<src>", "exec"), pns)
written = {}
pns["notion_create_page"] = lambda db, props: (written.update(create=props) or
    {"id": "p1", "url": "u", "properties": {"side agreement id": {"unique_id": {"number": 612}}}})
pns["notion_update_page"] = lambda pid, props: written.update(title=props["agreement"]["title"][0]["text"]["content"])
pns["rename_drive_file"] = lambda svc, url, name: written.update(file=name)
pns["print"] = lambda *a, **k: None
data = {"agreement_type": "mash up", "royaltor": "Wesley Quinoez", "royaltor_legal_name": "Wesley Quinonez",
        "artist_ids": [], "track_ids": [], "project_ids": [], "executed_url": "x",
        "raw_master_split": 0.1875, "raw_publishing_split": 0.1667, "master_split": 18.75, "publishing_split": 16.67,
        "master_contract_ids": ["m5"], "draft_id": "TNH-DRAFT-432", "project_id_strs": ["TNHPROJECT-401"]}
_, _, name = pns["create_side_agreement"](data, ["Stay, I Will Leave A Light On"], [], "TNH-MASTER-5", None)
want = "TNH-SIDE-612 - Wesley Quinonez - Stay, I Will Leave A Light On - Mash Up Side Letter - TNH-MASTER-5 - TNHPROJECT-401"
check("signed record title", written.get("title"), want)
check("signed Drive file renamed the same", written.get("file"), want)
check("filed under the artist's own deal", written["create"]["master agreement"], {"relation": [{"id": "m5"}]})
check("draft id carried for traceability", written["create"]["draft id"]["rich_text"][0]["text"]["content"], "TNH-DRAFT-432")
_, _, name = pns["create_side_agreement"]({**data, "agreement_type": "remix agreement"}, ["T"], [], "TNH-MASTER-5", None)
check("non-mash-up naming unchanged", written.get("title"), "TNH-SIDE-612 - Wesley Quinoez - T - Remix Agreement - TNH-MASTER-5 - TNHPROJECT-401")

print(f"\n{'ALL PASS' if not fails else f'{len(fails)} FAILED'}")
sys.exit(1 if fails else 0)
