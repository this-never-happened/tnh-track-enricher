#!/usr/bin/env python3
"""
TNH Contract Draft Watcher
Polls Notion Contract Drafting database every 60 seconds.

Status: "create draft"      → generates Google Doc from template, writes URL back to Notion
Status: "emailed for review" → sends email to mgmt (fallback: artist), logs Notion comment, flips to "to review"

Agreement types supported:
  licence / exclusive license  → licence template
  collaborator                 → collaborator template
  contributor / contributor agreement → contributor template
  remix                        → remix template
  mash up                      → mash-up side letter (adds the track to the royaltor's OWN master contract)

Filename format:
  TNH-MASTER-{n}_{Royaltor} - {Track Title}_{TNHPROJECT-n}_{TNH-DRAFT-n}
"""

import re
import time
import requests
from datetime import datetime
from num2words import num2words

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
import os
import pickle
import base64
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from track_titles import resolve_track_titles

# ── CONFIG ────────────────────────────────────────────────────────────────────

NOTION_API_KEY = os.environ["NOTION_TOKEN"]
NOTION_VERSION = "2022-06-28"

# Track titles come from the portal (126.1 D-02). Optional: unset, every title
# falls back to the Notion page, as before.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

CONTRACT_DRAFTING_DB = "30be7b468ee780e9a4add3ede0f9808d"
MASTER_CONTRACTS_DB  = "222e7b468ee780369ca6e6a80a04c2d9"
SIDE_AGREEMENTS_DB   = "222e7b468ee7801398aed4f33fd5c78e"

DRIVE_FOLDER_ID = "1fttq2IqaH9reROr0LrowWlPa0PiSEvhz"

# Mash-up = a side letter adding the mash-up as a new recording on the
# royaltor's OWN master contract (the linked "master contract"), at a share of
# that deal's Master Artist Royalty + Composition Royalty. Pete 2026-12-01.
MASHUP_TEMPLATE_ID = "1tRSkDUPgHr4aldT_Ahsz2rRM_CF8cHUxKNg334nWy_I"
MASHUP_TYPES = {"mash up", "mash up agreement", "mashup"}
MASHUP_LABEL = "Mash Up Side Letter"


def party_name(data):
    """The name the agreement, its filename and its email use. A mash-up
    letter is addressed to the artist's legal name from the artist record;
    the hand-typed row title can be wrong (draft 432: "Wesley Quinoez")."""
    if (data.get("agreement_type") or "").lower().strip() in MASHUP_TYPES:
        return (data.get("royaltor_legal_name") or data["royaltor_raw"]).strip()
    return data["royaltor_raw"]


TEMPLATE_MAP = {
    "licence":               "1uAm9O_0YS5gD9h4PZWXr_xk1GdcBiZWA4ude0bTEBrM",
    "license agreement":     "1uAm9O_0YS5gD9h4PZWXr_xk1GdcBiZWA4ude0bTEBrM",
    "exclusive license":     "1uAm9O_0YS5gD9h4PZWXr_xk1GdcBiZWA4ude0bTEBrM",
    "collaborator":          "1K6OG2ZMcLUt6uiJA0fUcJzbJeasTg23JpTcHZmDpXZY",
    "collaborator agreement":"1K6OG2ZMcLUt6uiJA0fUcJzbJeasTg23JpTcHZmDpXZY",
    "contributor":           "1rIngj2SA5hUGzv7DpkanBnLY6ww4QERjr5oJ9vBUkPM",
    "contributor agreement": "1rIngj2SA5hUGzv7DpkanBnLY6ww4QERjr5oJ9vBUkPM",
    "remix":                 "1ymZ0nYztOaQ1lZxTeDuPQN2o6okaMDD4Q_ksNnsVjIc",
    "remix agreement":       "1ymZ0nYztOaQ1lZxTeDuPQN2o6okaMDD4Q_ksNnsVjIc",
    "mash up":               MASHUP_TEMPLATE_ID,
    "mash up agreement":     MASHUP_TEMPLATE_ID,
    "mashup":                MASHUP_TEMPLATE_ID,
}

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/gmail.send",
]

EMAIL_FROM          = "legal@this-never-happened.com"
EMAIL_CC            = "pete@this-never-happened.com"
EMAIL_SIG           = "-- \nLegal\nThis Never Happened\n65 Decima Street, London, SE1 4QR"
TEST_EMAIL_OVERRIDE = None  # Set to "pete@this-never-happened.com" to redirect all emails during testing

POLL_INTERVAL = 60  # seconds

# ── GOOGLE AUTH ───────────────────────────────────────────────────────────────

def get_google_services():
    token_b64 = os.environ.get("LEGAL_TOKEN")
    if not token_b64:
        raise RuntimeError("LEGAL_TOKEN environment variable not set")
    creds = pickle.loads(base64.b64decode(token_b64))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    drive_service = build("drive", "v3", credentials=creds)
    docs_service  = build("docs", "v1", credentials=creds)
    gmail_service = build("gmail", "v1", credentials=creds)
    return drive_service, docs_service, gmail_service

# ── NOTION HELPERS ────────────────────────────────────────────────────────────

def notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_API_KEY}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

# "⚠️ email failed" is the status we WANT for a send failure, but it is not
# currently an option on the Notion "status" property, so writing it 400s.
# Rather than depend on a schema change, fall back to an option that does
# exist and record the real reason as a page comment. Add the dedicated
# option in Notion and the fallback simply stops being used — no code change.
EMAIL_FAILED_STATUS   = "⚠️ email failed"
EMAIL_FAILED_FALLBACK = "⚠️ missing email"

# Addresses arrive from Notion however a human typed them.
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

def comment_on_draft(page_id, text):
    """Post a page comment. Used to record WHY a draft stopped, so a fallback
    status can never quietly misrepresent the real failure."""
    r = requests.post(
        "https://api.notion.com/v1/comments",
        headers=notion_headers(),
        json={"parent": {"page_id": page_id}, "rich_text": [{"text": {"content": text[:1900]}}]},
    )
    if r.status_code >= 400:
        print(f"  ✗ Notion rejected the comment: {r.status_code} {r.text[:200]}")
        return False
    return True

def set_draft_status(page_id, status_name, fallback=None):
    """Write a status back to Notion and fail LOUDLY if Notion rejects it.

    A bare requests.patch() here hid a real outage: the code wrote the status
    "⚠️ email failed", which is not an option on the Notion status property, so
    every attempt 400'd unchecked and TNH-DRAFT-312 sat in "emailed for review"
    indefinitely with nothing in the logs. Never fire-and-forget a Notion write.

    Returns the status name that actually landed, or None if none did.
    """
    for name, is_fallback in ((status_name, False), (fallback, True)):
        if not name:
            continue
        r = requests.patch(
            f"https://api.notion.com/v1/pages/{page_id}",
            headers=notion_headers(),
            json={"properties": {"status": {"status": {"name": name}}}},
        )
        if r.status_code < 400:
            if is_fallback:
                print(f"  ⚠ Status → {name} (FALLBACK; '{status_name}' is not a Notion option)")
            else:
                print(f"  ✓ Status → {name}")
            return name
        print(f"  ✗ Notion REJECTED status → '{name}': {r.status_code} {r.text[:300]}")
    print(f"  ✗ Status unchanged — this record will be retried on restart.")
    return None

def get_pending_drafts():
    url = f"https://api.notion.com/v1/databases/{CONTRACT_DRAFTING_DB}/query"
    payload = {"filter": {"or": [
        {"property": "status", "status": {"equals": "create draft"}},
        {"property": "status", "status": {"equals": "emailed for review"}},
    ]}}
    r = requests.post(url, headers=notion_headers(), json=payload)
    r.raise_for_status()
    return r.json().get("results", [])

def rollup_text(props, prop):
    rollup = props.get(prop, {}).get("rollup", {})
    arr    = rollup.get("array", [])
    texts  = []
    for item in arr:
        t = item.get("type")
        if t == "rich_text":
            for rt in item.get("rich_text", []):
                v = rt.get("plain_text", "")
                if v: texts.append(v)
        elif t == "title":
            for rt in item.get("title", []):
                v = rt.get("plain_text", "")
                if v: texts.append(v)
        elif t == "unique_id":
            uid    = item.get("unique_id", {})
            prefix = uid.get("prefix", "")
            number = uid.get("number", "")
            if number:
                v = f"{prefix}-{number}" if prefix else str(number)
                texts.append(v)
        elif t == "url":
            v = item.get("url", "")
            if v: texts.append(v)
        elif t == "formula":
            f = item.get("formula", {})
            v = f.get("string", "") or str(f.get("number", ""))
            if v: texts.append(v)
        elif t == "number":
            v = item.get("number")
            if v is not None: texts.append(str(int(v)))
    return ", ".join(filter(None, texts))

def get_page_title(page_id):
    url = f"https://api.notion.com/v1/pages/{page_id}"
    r   = requests.get(url, headers=notion_headers())
    if r.status_code != 200:
        return ""
    props = r.json().get("properties", {})
    for prop in props.values():
        if prop.get("type") == "title":
            items = prop.get("title", [])
            return items[0]["plain_text"] if items else ""
    return ""

def get_contract_id_from_master(master_page_id):
    r = requests.get(f"https://api.notion.com/v1/pages/{master_page_id}", headers=notion_headers())
    r.raise_for_status()
    props = r.json().get("properties", {})
    uid = props.get("master id", {}).get("unique_id", {})
    if uid.get("number"):
        return f"{uid.get('prefix', 'TNH-MASTER')}-{uid['number']}"
    uid2 = props.get("notion id", {}).get("unique_id", {})
    if uid2.get("number"):
        return f"{uid2.get('prefix', 'TNH-MASTER')}-{uid2['number']}"
    items = props.get("contract id ", {}).get("rich_text", [])
    if items and items[0]["plain_text"]:
        return items[0]["plain_text"]
    return "TNH-MASTER-?"

def resolve_names(ids):
    names = []
    for pid in ids:
        name = get_page_title(pid)
        if name:
            names.append(name)
        time.sleep(0.35)
    return names

def _notion_track_title(page_id):
    title = get_page_title(page_id)
    time.sleep(0.35)  # the old per-Notion-call pacing
    return title

def resolve_track_names(ids):
    """Track titles from the portal, Notion per id when it has none; empty
    names dropped, like resolve_names."""
    titles = resolve_track_titles(ids, _notion_track_title,
                                  url=SUPABASE_URL, key=SUPABASE_KEY)
    return [t for t in titles if t]

def write_doc_url_to_master(master_page_id, doc_url):
    r = requests.patch(
        f"https://api.notion.com/v1/pages/{master_page_id}",
        headers=notion_headers(),
        json={"properties": {"agreement (url)": {"url": doc_url}}}
    )
    r.raise_for_status()
    print(f"  ✓ Doc URL written to master contract")

def update_draft_record(page_id, doc_url, master_page_id, set_status="to review"):
    r = requests.patch(
        f"https://api.notion.com/v1/pages/{page_id}",
        headers=notion_headers(),
        json={"properties": {
            "draft agreement": {"url": doc_url},
            "master contract": {"relation": [{"id": master_page_id}]},
            "status":          {"status": {"name": set_status}},
        }}
    )
    r.raise_for_status()
    print(f"  ✓ Contract Drafting record updated → {set_status}")

# ── GOOGLE DOC HELPERS ────────────────────────────────────────────────────────

def pct_to_words(n):
    if n is None: return "[TBC]"
    whole   = int(n)
    decimal = round(n - whole, 10)
    whole_w = num2words(whole, lang="en").title()
    if decimal == 0:
        return whole_w
    dec_str = f"{decimal:.10f}".rstrip("0").split(".")[1]
    dec_int = int(dec_str)
    dec_w   = num2words(dec_int, lang="en").title()
    return f"{whole_w} Point {dec_w}"

def amount_to_words(amount, currency):
    try:
        words = num2words(int(amount), lang="en").title()
        if currency == "GBP":
            return f"{words} Pounds Sterling", f"£{int(amount):,}"
        elif currency == "EUR":
            return f"{words} Euros", f"€{int(amount):,}"
        else:
            return f"{words} US Dollars", f"US${int(amount):,}"
    except Exception:
        return str(amount), str(amount)

_COMMITMENT_LABELS = {"single": "Single", "ep": "EP", "album": "Album"}
_COMMITMENT_TBC    = "[Product commitment TBC - e.g. One (1) EP]"


def commitment_type_label(kind):
    """"ep" -> "EP", "album" -> "Album". Unknown values pass through verbatim."""
    key = str(kind or "").strip().lower()
    # Title-case any kind not in the map: the Notion select is limited to
    # single/ep/album today, but a lower-case word in a signed licence
    # would be sloppy if that option list ever grows.
    return _COMMITMENT_LABELS.get(key, str(kind or "").strip().title())


def product_commitment_phrase(count, kind):
    """KEY TERMS row C: what the artist commits to DELIVER, e.g. "One (1) EP".

    A NEGOTIATED DEAL TERM, NOT A DERIVED FACT. It reads the drafting record,
    never the linked product's `format`, because a licence can commit to an
    album while the first product shipped is a single -- deriving it would make
    the contract describe what exists instead of what was promised.

    Returns ONE display-ready string rather than the words/digits PAIR used for
    the advance. A missing commitment has to degrade to a single visible marker;
    splitting it would strand "[TBC" and "TBC]" either side of the type and
    leave legal reassembling the sentence by hand.

    Blank is never defaulted to "One (1)". A silently wrong product commitment
    is a wrong contractual obligation, so it follows the same rule as a zero
    advance a few lines up: print a marker the reviewer cannot miss.
    """
    label = commitment_type_label(kind)
    if not label or count in (None, 0):
        return _COMMITMENT_TBC
    try:
        n = int(count)
    except (TypeError, ValueError):
        return _COMMITMENT_TBC
    if n <= 0:
        return _COMMITMENT_TBC
    # "Two (2) Albums", not "Two (2) Album". A commitment of more than one is
    # rare but it is a contractual obligation, so it has to read as English.
    if n != 1 and not label.endswith("s"):
        label += "s"
    return f"{num2words(n, lang='en').title()} ({n}) {label}"


def copy_template(drive_service, template_id, folder_id, filename):
    body   = {"name": filename, "parents": [folder_id]}
    result = drive_service.files().copy(fileId=template_id, body=body, fields="id, webViewLink").execute()
    doc_id  = result["id"]
    doc_url = result["webViewLink"]
    drive_service.permissions().create(
        fileId=doc_id,
        body={"type": "anyone", "role": "commenter"},
        fields="id"
    ).execute()
    return doc_id, doc_url

def replace_placeholders(docs_service, doc_id, replacements):
    requests_list = [
        {"replaceAllText": {
            "containsText": {"text": ph, "matchCase": True},
            "replaceText":  val or ""
        }}
        for ph, val in replacements.items()
    ]
    if requests_list:
        docs_service.documents().batchUpdate(
            documentId=doc_id, body={"requests": requests_list}
        ).execute()

def verify_placeholders(docs_service, doc_id, doc_url):
    """Re-fetch the doc and warn if any {{...}} placeholders remain unreplaced."""
    doc = docs_service.documents().get(documentId=doc_id).execute()

    def walk(elements):
        out = []
        for el in elements:
            if "paragraph" in el:
                for run in el["paragraph"].get("elements", []):
                    text_run = run.get("textRun", {})
                    if text_run.get("content"):
                        out.append(text_run["content"])
            elif "table" in el:
                for row in el["table"].get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        out.extend(walk(cell.get("content", [])))
        return out

    full_text = "".join(walk(doc.get("body", {}).get("content", [])))
    leftovers = sorted(set(re.findall(r"\{\{[^{}\n]+\}\}", full_text)))
    if leftovers:
        print(f"  ⚠ Unreplaced placeholders ({len(leftovers)}) in {doc_url}: {', '.join(leftovers)}")
    else:
        print(f"  ✓ Placeholder sweep clean")

# ── EMAIL ─────────────────────────────────────────────────────────────────────

def send_contract_email(gmail_service, to_email, contributor_name, artist_name, track_name,
                        agreement_id, doc_url, is_mgmt=False, agreement_type=""):
    """Send an agreement email (type-aware) with doc link."""
    if TEST_EMAIL_OVERRIDE:
        print(f"  ⚠ TEST MODE — redirecting email from {to_email} to {TEST_EMAIL_OVERRIDE}")
        to_email = TEST_EMAIL_OVERRIDE

    # Human label for the agreement type, e.g. "remix agreement" -> "Remix Agreement",
    # "collaborator" -> "Collaborator Agreement". Falls back to a generic "Agreement".
    type_label = agreement_type.strip().title() if agreement_type else ""
    if agreement_type and agreement_type.lower().strip() in MASHUP_TYPES:
        type_label = MASHUP_LABEL
    elif type_label and not type_label.lower().endswith("agreement"):
        type_label = f"{type_label} Agreement"
    body_label = type_label or "Agreement"

    subject = (
        f"{contributor_name} | {artist_name} - {track_name} | {type_label}"
        if type_label else
        f"{contributor_name} | {artist_name} - {track_name}"
    )

    greeting = "Hey," if is_mgmt else f"Hey {contributor_name.split()[0]},"

    plain = (
        f"Ref: {agreement_id}\n\n"
        f"{greeting}\n\n"
        f"Please find the {body_label} for {track_name} here: {doc_url}\n\n"
        f"Please review and leave any comments directly on the document. Once you're happy with everything, "
        f"reply to confirm and we'll arrange execution via Dropbox Sign.\n\n"
        f"{EMAIL_SIG}"
    )

    html = (
        f"<p style='color:#999;font-size:11px;'>Ref: {agreement_id}</p>"
        f"<p>{greeting}</p>"
        f"<p>Please find the {body_label} for <strong>{track_name}</strong> linked <a href='{doc_url}'>here</a>.</p>"
        f"<p>Please review and leave any comments directly on the document. Once you're happy with everything, "
        f"reply to confirm and we'll arrange execution via Dropbox Sign.</p>"
        f"<p>{EMAIL_SIG.replace(chr(10), '<br>')}</p>"
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = EMAIL_FROM
    msg["To"]      = to_email
    msg["Cc"]      = EMAIL_CC
    msg.attach(MIMEText(plain, "plain"))
    msg.attach(MIMEText(html,  "html"))

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    gmail_service.users().messages().send(userId="me", body={"raw": raw}).execute()
    print(f"  ✓ Email sent to {to_email} (CC: {EMAIL_CC})")
    return True

# ── DATA EXTRACTION ───────────────────────────────────────────────────────────

def extract_draft_data(record):
    props = record["properties"]

    def text(prop):
        items = props.get(prop, {}).get("rich_text", [])
        return items[0]["plain_text"] if items else ""

    def title_val(prop):
        items = props.get(prop, {}).get("title", [])
        return items[0]["plain_text"] if items else ""

    def select_val(prop):
        s = props.get(prop, {}).get("select")
        return s["name"] if s else ""

    def number_val(prop):
        return props.get(prop, {}).get("number")

    def relation_ids(prop):
        return [r["id"] for r in props.get(prop, {}).get("relation", [])]

    draft_id_obj = props.get("draft id", {}).get("unique_id", {})
    if draft_id_obj:
        draft_id = f"{draft_id_obj.get('prefix', 'TNH-DRAFT')}-{draft_id_obj.get('number', '')}"
    else:
        draft_num = props.get("draft id", {}).get("number", "")
        draft_id  = f"TNH-DRAFT-{draft_num}" if draft_num else "TNH-DRAFT-?"

    draft_agreement_url = props.get("draft agreement", {}).get("url", "")

    raw_project_id = rollup_text(props, "project id")
    if raw_project_id and not raw_project_id.startswith("TNHPROJECT-"):
        project_id = f"TNHPROJECT-{raw_project_id}"
    else:
        project_id = raw_project_id

    royaltor_raw = title_val("royaltor")
    royaltors    = [r.strip() for r in royaltor_raw.split(",") if r.strip()]

    return {
        "page_id":             record["id"],
        "draft_id":            draft_id,
        "royaltor_raw":        royaltor_raw,
        "royaltors":           royaltors,
        "agreement_type":      select_val("agreement type"),
        "advance":             number_val("advance/fee") or 0,
        "currency":            (props.get("currency", {}).get("multi_select") or [{}])[0].get("name", "USD"),
        "contracting_address": rollup_text(props, "contracting address "),
        "royaltor_legal_name": rollup_text(props, "royaltor name(s)"),
        "project_id":          project_id,
        "draft_agreement_url": draft_agreement_url,
        "status":              (props.get("status", {}).get("status") or {}).get("name", "").lower(),
        "role":                select_val("role"),
        "master_split":        round(number_val("master split (%)") * 100, 4) if number_val("master split (%)") is not None else None,
        "publishing_split":    round(number_val("publishing split (%)") * 100, 4) if number_val("publishing split (%)") is not None else None,
        "deal_notes":          text("deal notes"),
        "artist_legal_name":   rollup_text(props, "main artist name(s)"),
        "artist_address":      rollup_text(props, "primary artist contracting address"),
        "mgmt_email":          (props.get("management email ", {}).get("rollup", {}).get("array", [{}])[0] or {}).get("email"),
        "artist_email":        (props.get("artist email", {}).get("rollup", {}).get("array", [{}])[0] or {}).get("email"),
        "main_artist_ids":     relation_ids("main artist"),
        "track_ids":           relation_ids("track(s)"),
        "project_ids":         relation_ids("project"),
        "product_commitment":       select_val("product commitment"),
        "product_commitment_count": number_val("product commitment count"),
        "master_contract_ids": relation_ids("master contract"),
    }

# ── PLACEHOLDER BUILDERS ──────────────────────────────────────────────────────

def build_licence_replacements(data, agreement_date, track_list_doc, original_artist_name, project_name):
    advance_words, advance_digits = amount_to_words(data["advance"], data["currency"])
    if data["advance"] == 0:
        advance_words  = "[Amount in words]"
        advance_digits = "[Amount in Numbers]"
    agreement_type = (data.get("agreement_type") or "").lower()
    exclusivity = "exclusive" if agreement_type == "exclusive license" else "non-exclusive"
    return {
        "{{agreement_date}}":      agreement_date,
        "{{royaltor_legal_name}}": data["royaltor_raw"],
        "{{artist_name}}":         original_artist_name,
        "{{royaltor_address}}":    data["contracting_address"] or "[Address TBC]",
        "{{advance_words}}":       advance_words,
        "{{advance_digits}}":      advance_digits,
        "{{product_commitment}}":  product_commitment_phrase(
            data.get("product_commitment_count"), data.get("product_commitment")),
        "{{track_names}}":         track_list_doc,
        "{{exclusivity}}":         exclusivity,
    }

def build_collaborator_replacements(data, agreement_date, track_list_doc):
    royaltors = data["royaltors"][:]
    while len(royaltors) < 4:
        royaltors.append("")
    advance_words, advance_digits = amount_to_words(data["advance"], data["currency"])
    if data["advance"] == 0:
        advance_words  = "[Amount in words]"
        advance_digits = "[Amount in Numbers]"
    replacements = {
        "{{agreement_date}}": agreement_date,
        "{{trackname}}":      track_list_doc,
        "{{tracknames}}":     track_list_doc,
        "{{advance_words}}":  advance_words,
        "{{advance_digits}}": advance_digits,
    }
    for i, name in enumerate(royaltors[:4], start=1):
        replacements[f"{{{{royaltor_{i}}}}}"]            = name
        replacements[f"{{{{artist_name_{i}}}}}"]         = name
        replacements[f"{{{{address_{i}}}}}"]              = "[Address TBC]"
        replacements[f"{{{{royalty_share_words_{i}}}}}"]  = "[TBC]"
        replacements[f"{{{{royalty_share_{i}}}}}"]        = "[TBC]"
        replacements[f"{{{{advance_share_words_{i}}}}}"]  = "[TBC]"
        replacements[f"{{{{advance_share_{i}}}}}"]        = "[TBC]"
    return replacements

def get_artist_address(artist_page_id):
    """Fetch contracting address directly from an Artist record."""
    r = requests.get(f"https://api.notion.com/v1/pages/{artist_page_id}", headers=notion_headers())
    if r.status_code != 200:
        return ""
    props = r.json().get("properties", {})
    items = props.get("contracting address", {}).get("rich_text", [])
    if items:
        return items[0]["plain_text"]
    return rollup_text(props, "contracting address")

def get_all_splits_for_track(track_ids, current_page_id, artist_name, current_contributor_name, current_pub_split):
    """
    Query Contract Drafting DB and Side Agreements DB for all contributors on these tracks.
    Returns (all_splits_table_string, artist_pub_share, co_contributors_list).
    Artist is always first. Current contributor always included.
    """
    if not track_ids:
        artist_share = round(100 - (current_pub_split or 0), 4)
        share_str  = str(int(current_pub_split)) if current_pub_split == int(current_pub_split) else str(current_pub_split)
        artist_str = str(int(artist_share)) if artist_share == int(artist_share) else str(artist_share)
        table = f"{artist_name} - {artist_str}%\n{current_contributor_name} - {share_str}%"
        return table, artist_share, []

    contributors = {}  # name -> split (excludes current contributor and artist)

    for track_id in track_ids:
        r = requests.post(
            f"https://api.notion.com/v1/databases/{CONTRACT_DRAFTING_DB}/query",
            headers=notion_headers(),
            json={"filter": {"property": "track(s)", "relation": {"contains": track_id}}}
        )
        for rec in r.json().get("results", []):
            if rec["id"] == current_page_id:
                continue
            props = rec["properties"]
            title_items = props.get("royaltor", {}).get("title", [])
            name = title_items[0]["plain_text"] if title_items else None
            raw_split = props.get("publishing split (%)", {}).get("number")
            split = round(raw_split * 100, 4) if raw_split is not None else None
            if name:
                contributors[name] = split
        time.sleep(0.35)

    for track_id in track_ids:
        r = requests.post(
            f"https://api.notion.com/v1/databases/{SIDE_AGREEMENTS_DB}/query",
            headers=notion_headers(),
            json={"filter": {"property": "track(s)", "relation": {"contains": track_id}}}
        )
        for rec in r.json().get("results", []):
            props = rec["properties"]
            name = rollup_text(props, "royaltor names")
            raw_split = props.get("publishing split (%)", {}).get("number")
            split = round(raw_split * 100, 4) if raw_split is not None else None
            if name and name not in contributors and name != current_contributor_name:
                contributors[name] = split
        time.sleep(0.35)

    all_known_splits = [current_pub_split or 0] + [v for v in contributors.values() if v is not None]
    artist_share = round(100 - sum(all_known_splits), 4)

    def fmt(v):
        if v is None: return "[TBC]%"
        return f"{int(v)}%" if v == int(v) else f"{v}%"

    lines = [f"{artist_name} - {fmt(artist_share)}"]
    lines.append(f"{current_contributor_name} - {fmt(current_pub_split)}")
    for name, split in contributors.items():
        lines.append(f"{name} - {fmt(split)}")

    co_contributors = [{"name": k, "publishing_split": v} for k, v in contributors.items()]
    return "\n".join(lines), artist_share, co_contributors

def build_contributor_replacements(data, agreement_date, track_list_doc, original_artist_name, project_name="", artist_address="", all_splits_table=None, artist_pub_share=None, artist_legal_name=None):
    advance_words, advance_digits = amount_to_words(data["advance"], data["currency"])
    if data["advance"] == 0:
        advance_words  = "[Amount in words]"
        advance_digits = "[Amount in Numbers]"

    if artist_pub_share is None and data["publishing_split"] is not None:
        artist_pub_share = round(100 - data["publishing_split"], 4)

    legal_name = artist_legal_name or original_artist_name

    def fmt(v):
        if v is None: return "[TBC]"
        return str(int(v)) if v == int(v) else str(v)

    has_fee = (data["advance"] or 0) > 0
    if has_fee:
        fee_consideration     = "the Fee"
        fee_recoupment_infix  = "and "
        fee_prefix            = "the Fee and "
        fee_suffix            = " and the Fee"
    else:
        fee_consideration     = "the Royalty"
        fee_recoupment_infix  = ""
        fee_prefix            = ""
        fee_suffix            = ""

    return {
        "{{agreement_date}}":              agreement_date,
        "{{contributor_name}}":            data["royaltor_raw"],
        "{{contributor_artist_name}}":     data["royaltor_raw"],
        "{{contributor_address}}":         data["contracting_address"] or "[Address TBC]",
        "{{artist_real_name}}":            legal_name,
        "{{artist_name}}":                 original_artist_name,
        "{{artist_address}}":              artist_address or "[Address TBC]",
        "{{track_name}}":                  track_list_doc,
        "{{project_name}}":                project_name or "[Project TBC]",
        "{{fee_words}}":                   advance_words,
        "{{fee_digits}}":                  advance_digits,
        "{{services}}":                    (data["role"] or "[Role TBC]").title(),
        "{{royalty_rate}}":                fmt(data["master_split"]),
        "{{contributor_pub_share}}":       fmt(data["publishing_split"]),
        "{{contributor_pub_share_words}}": pct_to_words(data["publishing_split"]),
        "{{artist_pub_share}}":            fmt(artist_pub_share),
        "{{artist_pub_share_words}}":      pct_to_words(artist_pub_share),
        "{{all_splits_table}}":            all_splits_table or f"{original_artist_name} - [TBC]%\n{data['royaltor_raw']} - {fmt(data['publishing_split'])}%",
        "{{fee_consideration}}":           fee_consideration,
        "{{fee_recoupment_infix}}":        fee_recoupment_infix,
        "{{fee_prefix}}":                  fee_prefix,
        "{{fee_suffix}}":                  fee_suffix,
    }

def build_remix_replacements(data, agreement_date, track_list_doc, original_artist_name):
    fee_words, fee_digits = amount_to_words(data["advance"], data["currency"])
    if data["advance"] == 0:
        fee_words  = "[Amount in words]"
        fee_digits = "[Amount in Numbers]"
    return {
        "{{date}}":            agreement_date,
        "{{remixer_name}}":    data["royaltor_raw"],
        "{{remixernanme}}":    data["royaltor_raw"],
        "{{remixer_address}}": data["contracting_address"] or "[Address TBC]",
        "{{original_artist}}": original_artist_name,
        "{{track_name}}":      track_list_doc,
        "{{tracktitle}}":      track_list_doc,
        "{{fee_words}}":       fee_words,
        "{{fee_digits}}":      fee_digits,
    }

def get_master_effective_date(master_page_id):
    """The linked master contract's 'effective date' as '19 April 2023', or ''."""
    r = requests.get(f"https://api.notion.com/v1/pages/{master_page_id}", headers=notion_headers())
    if r.status_code != 200:
        return ""
    d = (r.json().get("properties", {}).get("effective date", {}).get("date") or {}).get("start")
    return format_long_date(d)

def format_long_date(iso):
    if not iso:
        return ""
    try:
        return datetime.strptime(iso[:10], "%Y-%m-%d").strftime("%-d %B %Y")
    except ValueError:
        return ""

def mashup_address(raw):
    """The template already prints "<name> c/o <address>", so drop a leading
    "<name> c/o " the artist record carries ("Le Youth c/o Valkyrie Music
    Group LLC, ...") and fold line breaks into one line."""
    addr = re.sub(r"\s+", " ", raw or "").strip()
    m = re.match(r"^[^,]*?\bc/o\s+(.*)$", addr, re.I)
    return m.group(1).strip() if m else addr

def build_mashup_replacements(data, agreement_date, track_title, original_agreement_date):
    def fmt(v):
        if v is None: return "[TBC]"
        return str(int(v)) if v == int(v) else str(v)
    def words(v):
        return "[TBC]" if v is None else pct_to_words(v)
    # The artist record's legal name beats the hand-typed row title
    # (draft 432's title reads "Wesley Quinoez"; the artist record is right).
    legal_name = (data.get("royaltor_legal_name") or data["royaltor_raw"] or "").strip() or "[Artist legal name TBC]"
    return {
        "{{LETTER_DATE}}":             agreement_date,
        "{{ARTIST_LEGAL_NAME}}":       legal_name,
        "{{ARTIST_LEGAL_NAME_CAPS}}":  legal_name.upper(),
        "{{ARTIST_ADDRESS}}":          mashup_address(data["contracting_address"]) or "[Address TBC]",
        "{{ORIGINAL_AGREEMENT_DATE}}": original_agreement_date or "[Original agreement date TBC]",
        "{{TRACK_TITLE}}":             track_title,
        "{{MASTER_ROYALTY_PCT}}":      fmt(data["master_split"]),
        "{{MASTER_ROYALTY_PCT_WORDS}}": words(data["master_split"]),
        "{{COMP_ROYALTY_PCT}}":        fmt(data["publishing_split"]),
        "{{COMP_ROYALTY_PCT_WORDS}}":  words(data["publishing_split"]),
    }

# ── MAIN PROCESSOR ────────────────────────────────────────────────────────────

def process_draft(record, drive_service, docs_service, gmail_service):
    data = extract_draft_data(record)
    print(f"\n→ Processing: {data['draft_id']} | {data['royaltor_raw']} | {data['agreement_type']} | status: {data['status']}")

    # ── EMAIL TRIGGER (status = "emailed for review") ─────────────────────────
    if data["status"] == "emailed for review":
        if not data["draft_agreement_url"]:
            print(f"  ✗ Status is 'emailed for review' but no doc URL exists — cannot send email")
            return

        to_email_raw = data["mgmt_email"] or data["artist_email"]
        if not to_email_raw:
            print(f"  ✗ No email address found (mgmt or artist)")
            set_draft_status(data["page_id"], "⚠️ missing email")
            return

        # Split on commas, semicolons AND whitespace, then validate each one.
        # "a@x.com b@y.com" (space, no comma) used to survive as a SINGLE
        # candidate: it passed the loose "@"/"." test, went into the To header
        # whole, and Gmail rejected the entire send with "Invalid To header".
        candidates   = [e for e in re.split(r"[,;\s]+", to_email_raw.strip()) if e]
        valid_emails = [e for e in candidates if EMAIL_RE.fullmatch(e)]
        if not valid_emails:
            print(f"  ✗ No valid email address in '{to_email_raw}'")
            comment_on_draft(data["page_id"],
                f"⚠️ Could not email this draft: no valid address in "
                f"'{to_email_raw}'. Fix the artist's management/artist email, "
                f"then set status back to 'emailed for review'.")
            set_draft_status(data["page_id"], EMAIL_FAILED_STATUS, EMAIL_FAILED_FALLBACK)
            return
        if len(valid_emails) < len(candidates):
            print(f"  ⚠ Filtered malformed addresses from '{to_email_raw}' — using: {', '.join(valid_emails)}")
        to_email = ", ".join(valid_emails)

        # Resolve track name for email subject (slash-separated, single line)
        track_names   = resolve_track_names(data["track_ids"])
        artist_names  = resolve_names(data["main_artist_ids"])
        track_display = " / ".join(track_names) if track_names else "[Track TBC]"
        artist_name   = artist_names[0] if artist_names else "[Artist TBC]"

        print(f"  Sending email to: {to_email}")
        try:
            send_contract_email(
                gmail_service,
                to_email         = to_email,
                contributor_name = party_name(data),
                artist_name      = artist_name,
                track_name       = track_display,
                agreement_id     = data["draft_id"],
                doc_url          = data["draft_agreement_url"],
                is_mgmt          = bool(data["mgmt_email"]),
                agreement_type   = data["agreement_type"],
            )
        except Exception as e:
            print(f"  ✗ Email send failed: {e}")
            comment_on_draft(data["page_id"],
                f"⚠️ Could not email this draft to {to_email}. Gmail said: {e} "
                f"— fix the cause, then set status back to 'emailed for review'.")
            set_draft_status(data["page_id"], EMAIL_FAILED_STATUS, EMAIL_FAILED_FALLBACK)
            return

        # Log Notion comment (checked, like every other Notion write here)
        comment_on_draft(data["page_id"],
            f"📧 Email sent to {to_email} on "
            f"{datetime.now().strftime('%d %B %Y')} — {data['draft_id']}")

        # Write last updated date and flip status to "to review"
        r = requests.patch(
            f"https://api.notion.com/v1/pages/{data['page_id']}",
            headers=notion_headers(),
            json={"properties": {
                "status":       {"status": {"name": "to review"}},
                "last updated": {"date":   {"start": datetime.now().strftime("%Y-%m-%d")}},
            }}
        )
        if r.status_code >= 400:
            print(f"  ✗ Notion REJECTED the post-send update: {r.status_code} {r.text[:300]}")
            print(f"    The email WAS SENT but the record still reads 'emailed for review',")
            print(f"    so a worker restart will SEND IT AGAIN. Fix the record by hand.")
        else:
            print(f"  ✓ Notion comment logged, status → to review")
        return

    # ── DOC CREATION (status = "create draft") ────────────────────────────────

    # Duplicate guard — doc already exists
    if data["draft_agreement_url"]:
        print(f"  ⚠ Doc already exists — skipping creation")
        return

    template_id = TEMPLATE_MAP.get(data["agreement_type"].lower())
    if not template_id:
        print(f"  ✗ No template mapped for '{data['agreement_type']}' — skipping")
        return

    if not data["master_contract_ids"]:
        print(f"  ✗ No master contract linked — link it in Notion first then re-trigger")
        return

    master_page_id  = data["master_contract_ids"][0]
    contract_id_str = get_contract_id_from_master(master_page_id)
    print(f"  ✓ Master contract: {contract_id_str}")

    print("  Resolving names...")
    artist_names  = resolve_names(data["main_artist_ids"])
    project_names = resolve_names(data["project_ids"])
    track_names   = resolve_track_names(data["track_ids"])

    original_artist_name = artist_names[0] if artist_names else "[Artist TBC]"
    project_name         = project_names[0] if project_names else ""
    project_id_str       = data["project_id"] or project_name or "TBC"

    track_list_filename = " / ".join(track_names) if track_names else "[Tracks TBC]"
    if track_names:
        track_list_doc = "\n".join(track_names)
    else:
        track_list_doc = "[Tracks TBC]"

    agreement_date = datetime.today().strftime("%-d %B %Y")

    filename = (
        f"{contract_id_str}_"
        f"{party_name(data)} - {track_list_filename}_"
        f"{project_id_str}_"
        f"{data['draft_id']}"
    )
    print(f"  Filename: {filename}")

    agreement_type = data["agreement_type"].lower()
    if agreement_type in ("licence", "license agreement", "exclusive license"):
        replacements = build_licence_replacements(data, agreement_date, track_list_doc, original_artist_name, project_name)
    elif agreement_type in ("collaborator", "collaborator agreement"):
        replacements = build_collaborator_replacements(data, agreement_date, track_list_doc)
    elif agreement_type in ("contributor", "contributor agreement"):
        artist_legal_name = data.get("artist_legal_name") or original_artist_name
        artist_address    = data.get("artist_address") or ""
        if not artist_address and data["main_artist_ids"]:
            artist_address = get_artist_address(data["main_artist_ids"][0])
        all_splits_table, artist_pub_share, _ = get_all_splits_for_track(
            data["track_ids"], data["page_id"], artist_legal_name,
            data["royaltor_raw"], data["publishing_split"]
        )
        print(f"  Splits table:\n{all_splits_table}")
        replacements = build_contributor_replacements(
            data, agreement_date, track_list_doc, original_artist_name,
            project_name, artist_address, all_splits_table, artist_pub_share, artist_legal_name
        )
    elif agreement_type in ("remix", "remix agreement"):
        replacements = build_remix_replacements(data, agreement_date, track_list_doc, original_artist_name)
    elif agreement_type in MASHUP_TYPES:
        original_agreement_date = get_master_effective_date(master_page_id)
        if not original_agreement_date:
            print(f"  ⚠ {contract_id_str} has no effective date — letter will print a TBC marker")
        track_title = " / ".join(track_names) if track_names else "[Track TBC]"
        replacements = build_mashup_replacements(data, agreement_date, track_title, original_agreement_date)
    else:
        print(f"  ✗ Unhandled agreement type '{data['agreement_type']}' — skipping")
        return

    print("  Copying template to Drive...")
    doc_id, doc_url = copy_template(drive_service, template_id, DRIVE_FOLDER_ID, filename)
    print(f"  ✓ Doc created: {doc_url}")

    print("  Replacing placeholders...")
    replace_placeholders(docs_service, doc_id, replacements)
    print(f"  ✓ Placeholders replaced")

    verify_placeholders(docs_service, doc_id, doc_url)

    update_draft_record(data["page_id"], doc_url, master_page_id, set_status="to review")
    print(f"  ✓ Done: {filename}")


# ── ENTRY POINT ───────────────────────────────────────────────────────────────

def main():
    print("TNH Contract Draft Watcher starting...")
    print(f"Polling every {POLL_INTERVAL}s for status = 'create draft' or 'emailed for review'\n")

    drive_service, docs_service, gmail_service = get_google_services()
    print("✓ Google auth successful\n")

    processed = set()

    while True:
        try:
            drafts = get_pending_drafts()
            if drafts:
                print(f"Found {len(drafts)} pending draft(s)")
                for record in drafts:
                    props  = record["properties"]
                    status = (props.get("status", {}).get("status") or {}).get("name", "")
                    atype  = (props.get("agreement type", {}).get("select") or {}).get("name", "")
                    linked = bool(props.get("master contract", {}).get("relation"))
                    has_url = bool(props.get("draft agreement", {}).get("url"))
                    # Dedup key includes the fields a skip depends on, so filling in a
                    # blank agreement type / missing master link (or a doc appearing)
                    # changes the key and the draft auto-retries on the next poll —
                    # no worker restart needed. Unchanged drafts stay deduped (no spam).
                    rid = f'{record["id"]}_{status}_{atype}_{linked}_{has_url}'

                    # ...but that key is computed BEFORE processing, so it cannot
                    # express "regenerate this one". Clearing "draft agreement" to
                    # force a rebuild reproduces the EXACT key the first run had
                    # (status 'create draft', no url), so the draft was deduped
                    # forever and only a worker restart could rebuild it.
                    # Doc creation is safe to repeat — it just writes a new Drive
                    # file — so let any edit to the row re-trigger it by folding in
                    # Notion's last_edited_time. Emailing is NOT safe to repeat, so
                    # that path keeps the conservative key: a failed post-send write
                    # must not turn into a resend loop.
                    if status == "create draft":
                        rid = f'{rid}_{record.get("last_edited_time", "")}'
                    if rid not in processed:
                        try:
                            process_draft(record, drive_service, docs_service, gmail_service)
                        finally:
                            processed.add(rid)
            else:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] No pending drafts")
        except Exception as e:
            print(f"Error: {e}")

        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    main()
