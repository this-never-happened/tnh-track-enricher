#!/usr/bin/env python3
"""
TNH Executed Agreement Processor
Polls Notion Contract Drafting database every 60 seconds.

Trigger: status == "fully executed" AND "executed agreement" URL is populated
         AND no existing "✅ Processed" comment on the record

Routing:
  licence / exclusive license  → creates Master Contract record
  everything else              → creates Side Agreement record

After creating the downstream record:
  - Renames the Google Drive file to the uniform naming convention
  - Posts a Notion comment on the Drafting record with the new record URL

Naming conventions:
  Master:  TNH-MASTER-{id} - {main_artist} - {Agreement Type} - {track1} / {track2} - TNHPROJECT-{n}
  Side:    TNH-SIDE-{id} - {royaltor} - {tracks} - {Agreement Type} - TNH-MASTER-{master_id} - TNHPROJECT-{n}
  Mash-up: TNH-SIDE-{id} - {legal name} - {track} - Mash Up Side Letter - TNH-MASTER-{own deal} - TNHPROJECT-{n}
  Variation: TNH-VARI-{n} - {main_artist} - Variation Letter - {tracks} - TNH-MASTER-{head} - TNHPROJECT-{n}
"""

import os
import re
import time
import json
import base64
import requests
from datetime import datetime

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

from track_titles import resolve_track_titles

# ── CONFIG ────────────────────────────────────────────────────────────────────

NOTION_TOKEN   = os.environ["NOTION_TOKEN"]
NOTION_VERSION = "2022-06-28"

# Track titles come from the portal (126.1 D-02). Optional: unset, every title
# falls back to the Notion page, as before.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

CONTRACT_DRAFTING_DB = "30be7b468ee780e9a4add3ede0f9808d"
MASTER_CONTRACTS_DB  = "222e7b468ee780369ca6e6a80a04c2d9"
SIDE_AGREEMENTS_DB   = "222e7b468ee7801398aed4f33fd5c78e"

POLL_INTERVAL  = 60  # seconds
RATE_LIMIT     = 0.35

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# Agreement types that go to Master Contracts
MASTER_TYPES = {"licence", "exclusive license"}

# Agreement types that go to Master Contracts as an amendment of the linked head (TNH-VARI-n)
VARIATION_TYPES = {"variation letter"}

# Mash-up side letters (Pete 2026-12-01): filed as a side agreement under the
# royaltor's OWN master contract, named "... - Mash Up Side Letter - TNH-MASTER-n",
# and addressed by the artist record's legal name, not the hand-typed row title.
MASHUP_TYPES = {"mash up", "mash up agreement", "mashup"}
MASHUP_LABEL = "Mash Up Side Letter"

# ── GOOGLE AUTH ───────────────────────────────────────────────────────────────

def get_drive_service():
    """Load credentials from SHEETS_TOKEN env var (base64-encoded JSON)."""
    token_b64 = os.environ.get("SHEETS_TOKEN")
    if not token_b64:
        raise RuntimeError("SHEETS_TOKEN environment variable not set")
    token_data = json.loads(base64.b64decode(token_b64).decode())
    creds = Credentials(
        token=token_data.get("token"),
        refresh_token=token_data.get("refresh_token"),
        token_uri=token_data.get("token_uri"),
        client_id=token_data.get("client_id"),
        client_secret=token_data.get("client_secret"),
        scopes=token_data.get("scopes"),
    )
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            raise RuntimeError("Google credentials are invalid and cannot be refreshed")
    return build("drive", "v3", credentials=creds)

# ── NOTION HELPERS ────────────────────────────────────────────────────────────

def notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

MAX_RETRIES = 6

def notion_request(method, url, **kwargs):
    """Every Notion call goes through here.

    The watcher previously fired ~71 un-retried requests a minute and treated a
    429 as a hard failure. That is what produced the duplicate records: a 429
    partway through create->rename->comment aborted the record BEFORE its
    audit comment was written, so the next poll saw no comment and created the
    row all over again. Honour Retry-After and the storm cannot start.
    """
    for attempt in range(MAX_RETRIES):
        r = requests.request(method, url, headers=notion_headers(), **kwargs)
        if r.status_code == 429:
            wait = float(r.headers.get("Retry-After", 2 ** attempt))
            print(f"  ⏳ rate limited — backing off {wait:.0f}s "
                  f"(attempt {attempt + 1}/{MAX_RETRIES})")
            time.sleep(wait + 0.5)
            continue
        time.sleep(RATE_LIMIT)
        return r
    print(f"  ❌ still rate limited after {MAX_RETRIES} attempts: {method} {url}")
    return r

def notion_get_page(page_id):
    r = notion_request("GET", f"https://api.notion.com/v1/pages/{page_id}")
    r.raise_for_status()
    return r.json()

def notion_create_page(parent_db_id, properties):
    r = notion_request("POST", "https://api.notion.com/v1/pages",
                       json={"parent": {"database_id": parent_db_id},
                             "properties": properties})
    if not r.ok:
        print(f"  ❌ Notion API error {r.status_code}: {r.text}")
    r.raise_for_status()
    return r.json()

def notion_update_page(page_id, properties):
    r = notion_request("PATCH", f"https://api.notion.com/v1/pages/{page_id}",
                       json={"properties": properties})
    r.raise_for_status()
    return r.json()

def notion_post_comment(page_id, text):
    r = notion_request("POST", "https://api.notion.com/v1/comments",
                       json={"parent": {"page_id": page_id},
                             "rich_text": [{"text": {"content": text}}]})
    r.raise_for_status()

def notion_get_comments(page_id):
    r = notion_request("GET", f"https://api.notion.com/v1/comments?block_id={page_id}")
    r.raise_for_status()
    return r.json().get("results", [])

class CommentCheckFailed(Exception):
    pass

def already_processed(page_id):
    """Check if a '✅ Processed' comment already exists — prevents reprocessing after restarts."""
    try:
        comments = notion_get_comments(page_id)
        for comment in comments:
            for block in comment.get("rich_text", []):
                if "✅ Processed" in block.get("text", {}).get("content", ""):
                    return True
        return False
    except Exception as e:
        raise CommentCheckFailed(f"Could not check comments: {e}") from e

ARCHIVE_STATUS = "archive"   # an existing option on the Drafting DB's `status`

def _norm_draft_id(value):
    """Normalise a draft id to its numeric core.

    Historic rows store this three ways -- "TNH-DRAFT-87", a bare "87", and
    (from an older code path) a Notion number. Comparing the raw strings
    silently fails to match the bare-number rows, which would let them be
    processed a second time. Compare on the digits only.
    """
    m = re.search(r"(\d+)\s*$", str(value or "").strip())
    return m.group(1) if m else ""

def _draft_id_of(props):
    """Read the `draft id` written onto a downstream record (rich_text on both
    DBs today; number on rows written by an older version)."""
    prop = props.get("draft id", {})
    items = prop.get("rich_text", [])
    if items:
        return _norm_draft_id(items[0].get("plain_text", ""))
    if prop.get("number") is not None:
        return _norm_draft_id(prop["number"])
    return ""

def load_processed_draft_ids():
    """One bulk sweep of BOTH downstream DBs -> the set of draft ids already
    turned into a record.

    This replaces a per-record comment read (71 API calls every 60s, which is
    what pushed the integration over Notion's rate limit) with two paginated
    queries per cycle. It is also a stronger guard than the comment was: it
    asks whether the downstream record actually EXISTS, rather than whether a
    comment announcing it happened to get written.
    """
    ids = set()
    for db in (MASTER_CONTRACTS_DB, SIDE_AGREEMENTS_DB):
        cursor = None
        while True:
            body = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            r = notion_request("POST", f"https://api.notion.com/v1/databases/{db}/query",
                               json=body)
            if not r.ok:
                print(f"  ⚠ could not sweep {db[:8]}: {r.status_code} — "
                      f"falling back to the per-record comment check")
                break
            j = r.json()
            for row in j.get("results", []):
                did = _draft_id_of(row.get("properties", {}))
                if did:
                    ids.add(did)   # normalised: digits only
            if not j.get("has_more"):
                break
            cursor = j.get("next_cursor")
    return ids

def archive_drafting_record(page_id):
    """Move a processed record out of the polling window for good.

    Without this the query set only ever grows: `status == fully executed` is
    never written back, so every agreement ever executed was re-examined every
    60 seconds forever. That unbounded re-scan is the root cause of the rate
    limiting, and therefore of the duplicates.
    """
    notion_update_page(page_id, {"status": {"status": {"name": ARCHIVE_STATUS}}})

def get_executed_records():
    """Query Drafting DB for fully executed records with an executed agreement URL."""
    url = f"https://api.notion.com/v1/databases/{CONTRACT_DRAFTING_DB}/query"
    payload = {
        "filter": {
            "and": [
                {"property": "status", "status": {"equals": "fully executed"}},
                {"property": "executed agreement", "url": {"is_not_empty": True}},
            ]
        }
    }
    r = notion_request("POST", url, json=payload)
    r.raise_for_status()
    return r.json().get("results", [])

# ── DATA EXTRACTION ───────────────────────────────────────────────────────────

def get_prop_text(props, key):
    """Extract plain text from title or rich_text property."""
    prop = props.get(key, {})
    for field in ("title", "rich_text"):
        items = prop.get(field, [])
        if items:
            return "".join(i.get("plain_text", "") for i in items).strip()
    return ""

def get_prop_select(props, key):
    s = props.get(key, {}).get("select")
    return s["name"] if s else ""

def get_prop_number(props, key):
    return props.get(key, {}).get("number")

def get_prop_url(props, key):
    return props.get(key, {}).get("url", "")

def get_prop_relation(props, key):
    return [r["id"] for r in props.get(key, {}).get("relation", [])]

def get_prop_rollup_text(props, key):
    """Extract text values from a rollup property."""
    rollup = props.get(key, {}).get("rollup", {})
    arr = rollup.get("array", [])
    texts = []
    for item in arr:
        t = item.get("type")
        if t == "rich_text":
            for rt in item.get("rich_text", []):
                v = rt.get("plain_text", "")
                if v:
                    texts.append(v)
        elif t == "title":
            for rt in item.get("title", []):
                v = rt.get("plain_text", "")
                if v:
                    texts.append(v)
        elif t == "unique_id":
            uid = item.get("unique_id", {})
            prefix = uid.get("prefix", "")
            number = uid.get("number", "")
            if number:
                texts.append(f"{prefix}-{number}" if prefix else str(number))
    return ", ".join(filter(None, texts))

def get_page_title(page_id):
    """Fetch the title of any Notion page by ID."""
    try:
        page = notion_get_page(page_id)
        props = page.get("properties", {})
        for prop in props.values():
            if prop.get("type") == "title":
                items = prop.get("title", [])
                return items[0]["plain_text"] if items else ""
    except Exception:
        pass
    return ""

def get_unique_id_str(props, key, default_prefix="TNH"):
    """Extract auto_increment_id as formatted string e.g. TNH-MASTER-12."""
    uid = props.get(key, {}).get("unique_id", {})
    if uid.get("number"):
        prefix = uid.get("prefix", default_prefix)
        return f"{prefix}-{uid['number']}"
    return None

def extract_record_data(record):
    """Extract all relevant fields from a Drafting DB record."""
    props = record["properties"]

    # Draft ID
    draft_uid = props.get("draft id", {}).get("unique_id", {})
    if draft_uid.get("number"):
        draft_id = f"{draft_uid.get('prefix', 'TNH-DRAFT')}-{draft_uid['number']}"
    else:
        draft_id = f"TNH-DRAFT-{props.get('draft id', {}).get('number', '?')}"

    # Splits — stored as decimals (0.5 = 50%), multiply by 100 for display
    raw_master  = get_prop_number(props, "master split (%)")
    raw_pub     = get_prop_number(props, "publishing split (%)")
    master_split  = round(raw_master * 100, 4) if raw_master is not None else None
    publishing_split = round(raw_pub * 100, 4) if raw_pub is not None else None

    return {
        "page_id":            record["id"],
        "draft_id":           draft_id,
        "royaltor":           get_prop_text(props, "royaltor"),
        "royaltor_legal_name": get_prop_rollup_text(props, "royaltor name(s)"),
        "agreement_type":     get_prop_select(props, "agreement type"),
        "executed_url":       get_prop_url(props, "executed agreement"),
        "master_split":       master_split,        # already multiplied × 100
        "publishing_split":   publishing_split,    # already multiplied × 100
        "raw_master_split":   raw_master,          # original decimal for Notion write
        "raw_publishing_split": raw_pub,           # original decimal for Notion write
        "track_ids":          get_prop_relation(props, "track(s)"),
        "artist_ids":         get_prop_relation(props, "artist"),
        "main_artist_ids":    get_prop_relation(props, "main artist"),
        "master_contract_ids": get_prop_relation(props, "master contract"),
        "project_ids":        get_prop_relation(props, "project"),
    }

# ── NAMING ────────────────────────────────────────────────────────────────────

def title_case_type(agreement_type):
    """'remixer agreement (master split)' -> 'Remixer Agreement (Master Split)'. Leaves existing caps alone."""
    return re.sub(r"(^|[\s(])([a-z])", lambda m: m.group(1) + m.group(2).upper(), agreement_type or "")

def project_suffix(project_id_strs):
    return " - " + ", ".join(project_id_strs) if project_id_strs else ""

def build_master_name(master_id_num, main_artist_name, agreement_type, track_names=None, project_id_strs=None):
    """TNH-MASTER-{id} - {main_artist} - {Agreement Type} - {track1} / {track2} - TNHPROJECT-{n}"""
    base = f"TNH-MASTER-{master_id_num} - {main_artist_name} - {title_case_type(agreement_type)}"
    if track_names:
        base += " - " + " / ".join(dict.fromkeys(track_names))
    return base + project_suffix(project_id_strs)

def build_side_name(side_id_num, royaltor, track_names, track_ids, agreement_type, master_id_str, project_id_strs=None):
    """TNH-SIDE-{id} - {royaltor} - {tracks} - {Agreement Type} - {master_id} - TNHPROJECT-{n}"""
    track_segment = ", ".join(dict.fromkeys(track_names)) if track_names else "Unknown Track"
    return (f"TNH-SIDE-{side_id_num} - {royaltor} - {track_segment} - {title_case_type(agreement_type)}"
            f" - {master_id_str}" + project_suffix(project_id_strs))

# ── DRIVE RENAME ──────────────────────────────────────────────────────────────

def extract_file_id_from_url(url):
    """Extract Google Drive file ID from a docs.google.com or drive.google.com URL."""
    # Handles: /d/{id}/, /file/d/{id}/, ?id={id}
    match = re.search(r"/d/([a-zA-Z0-9_-]{10,})", url)
    if match:
        return match.group(1)
    match = re.search(r"[?&]id=([a-zA-Z0-9_-]{10,})", url)
    if match:
        return match.group(1)
    return None

def rename_drive_file(drive_service, file_url, new_name):
    """Rename a Google Drive file by its URL."""
    file_id = extract_file_id_from_url(file_url)
    if not file_id:
        print(f"  ⚠ Could not extract file ID from URL: {file_url}")
        return False
    try:
        drive_service.files().update(
            fileId=file_id,
            body={"name": new_name},
            supportsAllDrives=True,
        ).execute()
        print(f"  ✅ Drive file renamed to: {new_name}")
        return True
    except Exception as e:
        print(f"  ⚠ Drive rename failed: {e}")
        return False

# ── TRACK ID RESOLUTION ───────────────────────────────────────────────────────

def _notion_track_title(track_page_id):
    """
    Notion fallback for a track title (the portal's tracks.title is read first,
    see track_titles.resolve_track_titles). The Notion TRACK-ID unique_id is no
    longer read: build_side_name never printed it.
    """
    try:
        page = notion_get_page(track_page_id)
        props = page.get("properties", {})
        for prop in props.values():
            if prop.get("type") == "title":
                items = prop.get("title", [])
                return items[0]["plain_text"] if items else ""
        return ""
    except Exception as e:
        print(f"  ⚠ Could not fetch track {track_page_id}: {e}")
        return ""

def get_master_id_str(master_page_id):
    """Fetch TNH-MASTER-### string from a Master Contracts page."""
    try:
        page = notion_get_page(master_page_id)
        props = page.get("properties", {})
        uid = props.get("master id", {}).get("unique_id", {})
        if uid.get("number"):
            return f"TNH-MASTER-{uid['number']}", uid["number"]
    except Exception as e:
        print(f"  ⚠ Could not fetch master contract {master_page_id}: {e}")
    return "TNH-MASTER-?", None

# ── BRANCH A: MASTER CONTRACT ─────────────────────────────────────────────────

def create_master_contract(data, main_artist_name, track_names, drive_service):
    """Create a new Master Contract record for licence / exclusive license agreements."""
    print(f"  → Branch: Master Contract")

    agreement_type = data["agreement_type"]

    # We don't know the master_id yet — Notion auto-assigns it on creation.
    # Create first, then read back the ID to build the name, then rename.
    properties = {
        "master agreement": {
            "title": [{"text": {"content": f"PENDING - {main_artist_name} - {agreement_type}"}}]
        },
        "agreement type": {
            "status": {"name": agreement_type}
        },
        "main artist": {
            "relation": [{"id": aid} for aid in data["main_artist_ids"]]
        },
        "projects": {
            "relation": [{"id": pid} for pid in data["project_ids"]]
        },
        "agreement (url)": {
            "url": data["executed_url"]
        },
        "signature status": {
            "status": {"name": "fully executed"}
        },
    }

    # draft id is rich_text on BOTH downstream DBs (verified against the live
    # schema). An earlier version wrote it as {"number": ...} here, which the
    # schema rejects — that is why it was removed. Restored in the correct
    # shape: load_processed_draft_ids() needs it to recognise this record.
    if data["draft_id"]:
        properties["draft id"] = {"rich_text": [{"text": {"content": data["draft_id"]}}]}

    new_page = notion_create_page(MASTER_CONTRACTS_DB, properties)
    new_page_id = new_page["id"]
    new_page_url = new_page.get("url", f"https://notion.so/{new_page_id.replace('-', '')}")

    # Read back the auto-assigned master_id
    new_props = new_page.get("properties", {})
    uid = new_props.get("master id", {}).get("unique_id", {})
    master_id_num = uid.get("number")

    final_name = f"PENDING - {main_artist_name} - {agreement_type}"
    if master_id_num:
        final_name = build_master_name(master_id_num, main_artist_name, agreement_type, track_names,
                                       data.get("project_id_strs"))
        # BEST EFFORT from here on. The page already exists; if the title
        # update fails we must NOT raise, or the caller never records that
        # this record was processed and creates a second one next cycle.
        try:
            notion_update_page(new_page_id, {
                "master agreement": {"title": [{"text": {"content": final_name}}]}
            })
            print(f"  ✅ Master Contract created: {final_name}")
        except Exception as e:
            print(f"  ⚠ Master Contract created but title update failed ({e}) — "
                  f"row left as PENDING, NOT reprocessed")
    else:
        print(f"  ⚠ Could not read back master_id — title left as PENDING")

    # Rename Drive file (already swallows its own errors)
    rename_drive_file(drive_service, data["executed_url"], final_name)

    return new_page_id, new_page_url, final_name

# ── BRANCH A2: VARIATION LETTER ───────────────────────────────────────────────

def next_vari_number():
    """Next TNH-VARI-n. Notion's auto-number is one prefix per database and Master
    Contracts already counts TNH-MASTER, so the VARI series lives in the 'vari id'
    text field and is assigned here (one worker, so max+1 is race-free)."""
    nums, payload = [], {"page_size": 100, "filter": {"property": "vari id", "rich_text": {"is_not_empty": True}}}
    while True:
        r = notion_request("POST", f"https://api.notion.com/v1/databases/{MASTER_CONTRACTS_DB}/query", json=payload)
        r.raise_for_status()
        data = r.json()
        for p in data.get("results", []):
            m = re.search(r"TNH-VARI-(\d+)", get_prop_text(p["properties"], "vari id"))
            if m:
                nums.append(int(m.group(1)))
        if not data.get("has_more"):
            return max(nums, default=0) + 1
        payload["start_cursor"] = data["next_cursor"]

def build_variation_name(vari_num, main_artist_name, track_names, master_id_str, project_id_strs=None):
    """TNH-VARI-{n} - {main_artist} - Variation Letter - {tracks} - TNH-MASTER-{parent} - TNHPROJECT-{n}"""
    subject = " / ".join(dict.fromkeys(track_names)) if track_names else "Variation"
    return (f"TNH-VARI-{vari_num} - {main_artist_name} - Variation Letter - {subject} - {master_id_str}"
            + project_suffix(project_id_strs))

def create_variation_letter(data, main_artist_name, track_names, master_id_str, drive_service):
    """A variation letter is an amendment of a head agreement: it lives in Master
    Contracts, related to that head, so the portal syncs it as one of the head's
    amendments (parent_contract_id) and reads its terms against the head."""
    print(f"  → Branch: Variation Letter")
    if not data["master_contract_ids"]:
        raise ValueError("variation letter has no master contract linked — link the head agreement in Notion")
    vari_num = next_vari_number()
    final_name = build_variation_name(vari_num, main_artist_name, track_names, master_id_str,
                                      data.get("project_id_strs"))
    properties = {
        "master agreement": {"title": [{"text": {"content": final_name}}]},
        "vari id": {"rich_text": [{"text": {"content": f"TNH-VARI-{vari_num}"}}]},
        "agreement type": {"status": {"name": "variation letter"}},
        "main artist": {"relation": [{"id": aid} for aid in data["main_artist_ids"]]},
        "related master agreement": {"relation": [{"id": mid} for mid in data["master_contract_ids"]]},
        "projects": {"relation": [{"id": pid} for pid in data["project_ids"]]},
        "agreement (url)": {"url": data["executed_url"]},
        "signature status": {"status": {"name": "fully executed"}},
        "agreement status": {"status": {"name": "active"}},
    }
    if data["draft_id"]:
        properties["draft id"] = {"rich_text": [{"text": {"content": data["draft_id"]}}]}
    new_page = notion_create_page(MASTER_CONTRACTS_DB, properties)
    new_page_id = new_page["id"]
    new_page_url = new_page.get("url", f"https://notion.so/{new_page_id.replace('-', '')}")
    print(f"  ✅ Variation letter created: {final_name}")
    rename_drive_file(drive_service, data["executed_url"], final_name)
    return new_page_id, new_page_url, final_name

# ── BRANCH B: SIDE AGREEMENT ──────────────────────────────────────────────────

def create_side_agreement(data, track_names, track_id_strs, master_id_str, drive_service):
    """Create a new Side Agreement record for all non-licence agreement types."""
    print(f"  → Branch: Side Agreement")

    agreement_type = data["agreement_type"]
    royaltor = data["royaltor"]
    name_type = agreement_type
    if (agreement_type or "").lower().strip() in MASHUP_TYPES:
        royaltor  = (data.get("royaltor_legal_name") or royaltor).strip()
        name_type = MASHUP_LABEL

    # Build properties
    properties = {
        "agreement": {
            "title": [{"text": {"content": "PENDING"}}]  # Updated after we get side_id
        },
        "agreement type": {
            "select": {"name": agreement_type}
        },
        "artist": {
            "relation": [{"id": aid} for aid in data["artist_ids"]]
        },
        "track(s)": {
            "relation": [{"id": tid} for tid in data["track_ids"]]
        },
        "projects": {
            "relation": [{"id": pid} for pid in data["project_ids"]]
        },
        "signed agreement": {
            "url": data["executed_url"]
        },
        "signature status": {
            "status": {"name": "fully executed"}
        },
    }

    # Splits — write back as decimals (Notion stores as 0–1 for percent fields)
    # IMPORTANT: raw values preserved exactly as they came from the Drafting record
    if data["raw_master_split"] is not None:
        properties["master split (%)"] = {"number": data["raw_master_split"]}
    if data["raw_publishing_split"] is not None:
        properties["publishing split (%)"] = {"number": data["raw_publishing_split"]}

    # Link to master agreement if present
    if data["master_contract_ids"]:
        properties["master agreement"] = {
            "relation": [{"id": mid} for mid in data["master_contract_ids"]]
        }

    # Draft ID for traceability — Side Agreements DB uses text, not number
    if data["draft_id"]:
        properties["draft id"] = {"rich_text": [{"text": {"content": data["draft_id"]}}]}

    new_page = notion_create_page(SIDE_AGREEMENTS_DB, properties)
    new_page_id = new_page["id"]
    new_page_url = new_page.get("url", f"https://notion.so/{new_page_id.replace('-', '')}")

    # Read back the auto-assigned side_agreement_id
    new_props = new_page.get("properties", {})
    uid = new_props.get("side agreement id", {}).get("unique_id", {})
    side_id_num = uid.get("number")

    final_name = f"PENDING - {royaltor} - {agreement_type}"
    if side_id_num:
        final_name = build_side_name(
            side_id_num, royaltor, track_names, track_id_strs,
            name_type, master_id_str, data.get("project_id_strs")
        )
        # BEST EFFORT — see the note in create_master_contract. A row titled
        # "PENDING" in the Side Agreements DB (there is one, created
        # 2026-09-11T20:10 for TNH-DRAFT-301) is exactly this failure: the
        # page was created, this update was rate limited, and the record was
        # then recreated on every subsequent poll.
        try:
            notion_update_page(new_page_id, {
                "agreement": {"title": [{"text": {"content": final_name}}]}
            })
            print(f"  ✅ Side Agreement created: {final_name}")
        except Exception as e:
            print(f"  ⚠ Side Agreement created but title update failed ({e}) — "
                  f"row left as PENDING, NOT reprocessed")
    else:
        print(f"  ⚠ Could not read back side_agreement_id — title left as PENDING")

    # Rename Drive file
    rename_drive_file(drive_service, data["executed_url"], final_name)

    # Log splits for confirmation
    print(f"  ✅ Splits carried over — Master: {data['master_split']}% | Publishing: {data['publishing_split']}%")

    return new_page_id, new_page_url, final_name

# ── MAIN PROCESSOR ────────────────────────────────────────────────────────────

def process_record(record, drive_service, processed_ids=None):
    data = extract_record_data(record)

    print(f"\n→ {data['draft_id']} | {data['royaltor']} | {data['agreement_type']}")
    print(f"  Executed URL: {data['executed_url']}")
    print(f"  Splits — Master: {data['master_split']}% | Publishing: {data['publishing_split']}%")

    # Guard 1 — the downstream record already exists. Costs ZERO API calls
    # (the set was swept once for the whole cycle) and is authoritative: it
    # asks whether the record exists, not whether a comment about it landed.
    if processed_ids is not None and _norm_draft_id(data["draft_id"]) in processed_ids:
        # Archive as well as skip. Skipping alone is safe but leaves the record
        # in the poll window forever -- which is the condition that grew the
        # queue to 71 and caused the rate limiting in the first place. One
        # write here retires it permanently; this is also what backfills the
        # existing backlog on the first cycle after deploy.
        print(f"  ⏭ Already has a downstream record — archiving")
        try:
            archive_drafting_record(data["page_id"])
        except Exception as e:
            print(f"  ⚠ archive failed ({e}) — harmless, will retry next cycle")
        return

    # Guard 2 — fallback for rows created before `draft id` was written to the
    # downstream DBs, which the sweep above cannot see.
    try:
        if already_processed(data["page_id"]):
            print(f"  ⏭ Already processed (comment) — archiving so it leaves the queue")
            try:
                archive_drafting_record(data["page_id"])
            except Exception as e:
                print(f"  ⚠ archive failed: {e}")
            return
    except CommentCheckFailed as e:
        print(f"  ⚠ {e} — skipping to avoid duplicate")
        return

    agreement_type_lower = data["agreement_type"].lower().strip()

    # Resolve track names: one portal read, Notion per id when it has none
    titles = resolve_track_titles(data["track_ids"], _notion_track_title,
                                  url=SUPABASE_URL, key=SUPABASE_KEY)
    track_names = [t or "Unknown Track" for t in titles]
    track_id_strs = [tid[:8] for tid in data["track_ids"]]  # partial page id; unused by build_side_name

    # Resolve main artist name
    main_artist_name = ""
    if data["main_artist_ids"]:
        main_artist_name = get_page_title(data["main_artist_ids"][0])
    if not main_artist_name and data["artist_ids"]:
        main_artist_name = get_page_title(data["artist_ids"][0])
    if not main_artist_name:
        main_artist_name = "[Artist TBC]"

    # Resolve TNHPROJECT-n for each linked project (filename suffix)
    data["project_id_strs"] = []
    for pid in data["project_ids"]:
        try:
            id_str = get_unique_id_str(notion_get_page(pid).get("properties", {}), "project id")
        except Exception as e:
            print(f"  ⚠ Could not fetch project {pid}: {e}")
            id_str = None
        if id_str:
            data["project_id_strs"].append(id_str)

    # Resolve master contract ID string (for side agreement naming)
    master_id_str = "TNH-MASTER-?"
    if data["master_contract_ids"]:
        master_id_str, _ = get_master_id_str(data["master_contract_ids"][0])

    # Route based on agreement type
    if agreement_type_lower in MASTER_TYPES:
        new_page_id, new_page_url, final_name = create_master_contract(
            data, main_artist_name, track_names, drive_service
        )
    elif agreement_type_lower in VARIATION_TYPES:
        new_page_id, new_page_url, final_name = create_variation_letter(
            data, main_artist_name, track_names, master_id_str, drive_service
        )
    else:
        new_page_id, new_page_url, final_name = create_side_agreement(
            data, track_names, track_id_strs, master_id_str, drive_service
        )

    # Remember it immediately, so a failure in either step below can never
    # cause a second record within this run.
    if processed_ids is not None and _norm_draft_id(data["draft_id"]):
        processed_ids.add(_norm_draft_id(data["draft_id"]))

    # Post audit comment on the Drafting record (now advisory, not the guard)
    comment_text = (
        f"✅ Processed on {datetime.now().strftime('%d %B %Y at %H:%M')} | "
        f"{final_name} | {new_page_url}"
    )
    try:
        notion_post_comment(data["page_id"], comment_text)
        print(f"  ✅ Audit comment posted to Drafting record")
    except Exception as e:
        print(f"  ⚠ audit comment failed ({e}) — record still marked processed")

    # Archive so this record leaves the polling window permanently.
    try:
        archive_drafting_record(data["page_id"])
        print(f"  ✅ Drafting record archived")
    except Exception as e:
        print(f"  ⚠ archive failed ({e}) — will be caught by the draft-id guard next cycle")

# ── ENTRY POINT ───────────────────────────────────────────────────────────────

def main():
    print("TNH Executed Agreement Processor starting...")
    print(f"Polling every {POLL_INTERVAL}s for status = 'fully executed' with executed agreement URL\n")

    # Initialise Drive service once
    try:
        drive_service = get_drive_service()
        print("✅ Google Drive auth successful\n")
    except Exception as e:
        print(f"❌ Google auth failed: {e}")
        print("Running without Drive rename capability — Notion records will still be created\n")
        drive_service = None

    while True:
        try:
            records = get_executed_records()
            if records:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Found {len(records)} fully executed record(s)")
                # One sweep per cycle, shared by every record below.
                processed_ids = load_processed_draft_ids()
                print(f"  {len(processed_ids)} draft id(s) already have a downstream record")
                for record in records:
                    try:
                        process_record(record, drive_service, processed_ids)
                    except Exception as e:
                        page_id = record.get("id", "unknown")
                        print(f"  ❌ Error processing {page_id}: {e}")
            else:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] No executed records pending")
        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Poll error: {e}")

        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    main()
