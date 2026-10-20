"""
enrich_tracks.py — Railway polling worker
Polls Notion Tracks DB every 5 minutes. For tracks with ISRC set but
BPM/duration missing, downloads from Dropbox, extracts audio features
via librosa, writes back to Notion. Renames Dropbox file to proposed
ISRC-prefixed filename after enrichment.

pip install librosa soundfile requests
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
import traceback
from datetime import date, datetime, timezone
from urllib.parse import unquote

import requests
import librosa
import numpy as np

# ── Config ────────────────────────────────────────────────────────────────────

DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() not in ("false", "0", "no")

NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")
TRACKS_DB_ID = "795482ebef3c4830ac7e3c037deaab68"
POLL_INTERVAL = 300
NOTION_SLEEP  = 0.35

DROPBOX_APP_KEY      = os.environ.get("DROPBOX_APP_KEY", "")
DROPBOX_APP_SECRET   = os.environ.get("DROPBOX_APP_SECRET", "")
DROPBOX_REFRESH_TOKEN = os.environ.get("DROPBOX_REFRESH_TOKEN", "")
DROPBOX_MEMBER_ID    = os.environ.get("DROPBOX_MEMBER_ID", "")
DROPBOX_PATH_ROOT    = os.environ.get("DROPBOX_PATH_ROOT", "")

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

SPOTIFY_CLIENT_ID     = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")

# Supabase — the enricher writes tracks.waveform directly (Phase 58.2 D-05).
# The KEY is a server-held secret: read from env, NEVER logged.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

# Waveform-only pass: how many already-enriched tracks to backfill per poll cycle.
# Bounded so the decode cost never starves the BPM pass — at the 300s interval,
# 5/cycle clears ~60 tracks/hour, well ahead of new-release volume.
WAVEFORM_PASS_LIMIT = int(os.environ.get("WAVEFORM_PASS_LIMIT", "5"))
KEY_PASS_LIMIT      = int(os.environ.get("KEY_PASS_LIMIT", "5"))
# Key detection only needs an excerpt: decoding a whole hour-long continuous mix
# at native rate OOM-killed the worker (2026-09-30) and crash-looped it.
KEY_EXCERPT_SECONDS = float(os.environ.get("KEY_EXCERPT_SECONDS", "240"))
# A continuous mix or a long Atmos master is gigabytes. /tmp on Railway is
# RAM-backed, so downloading one to disk kills the container outright -- the
# worker died mid-download of a 1h continuous-mix FLAC on 2026-09-30 and stayed
# CRASHED for two days, freezing master_url/bpm/key for the WHOLE catalogue
# because the master pass runs in the same process. Decode was never the problem
# (load_key_excerpt already bounds it); the download is.
# A DJ mix has no single musical key anyway, so skipping it loses nothing.
MAX_AUDIO_BYTES = int(os.environ.get("MAX_AUDIO_BYTES", str(400 * 1024 * 1024)))


class SourceTooLarge(Exception):
    """A master too big to fetch safely on this container."""


def sweep_stale_tmp(max_age_s: int = 6 * 3600) -> None:
    """Remove leftover audio in /tmp. Every download cleans up in a `finally`,
    but an OOM kill never runs one -- so a partial multi-GB file survives the
    restart and the next attempt adds another. Swept once per cycle."""
    import glob
    now = time.time()
    freed = 0
    for pat in ("/tmp/*.wav", "/tmp/*.flac", "/tmp/*.aiff", "/tmp/*.aif",
                "/tmp/*.mp3", "/tmp/*.m4a", "/tmp/*.mp4", "/tmp/*.m4v"):
        for f in glob.glob(pat):
            try:
                if now - os.path.getmtime(f) > max_age_s:
                    freed += os.path.getsize(f)
                    os.remove(f)
            except Exception:
                pass
    if freed:
        log.info("swept %.0f MB of stale /tmp audio", freed / 1048576)
KEY_SAMPLE_RATE     = 22050

# Rename-only pass: how many mis-named masters to rename per cycle. The candidate
# SCAN is complete (see query_rename_candidates); only the renames are capped.
RENAME_PASS_LIMIT = int(os.environ.get("RENAME_PASS_LIMIT", "50"))

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── State ─────────────────────────────────────────────────────────────────────

_failed_ids: set[str] = set()

# ISRCs whose master failed to decode in the waveform-only pass. In-memory only
# (clears on restart) — mirrors _failed_ids, so a bad master is retried after a
# redeploy but not on every 5-minute cycle.
_failed_waveform_isrcs: set[str] = set()

# notion_page_ids whose key was written this run — skip re-decoding while the
# Notion->Supabase sync (which clears the key-null worklist) catches up. In-memory only.
_key_done_ids: set[str] = set()

_spotify_token: str = ""
_spotify_token_expiry: float = 0.0

_KEY_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# ── Pure functions ────────────────────────────────────────────────────────────

def format_duration(seconds: float) -> str:
    """Format seconds as M:SS (no leading zero on minutes)."""
    total = int(seconds)
    return f"{total // 60}:{total % 60:02d}"


def compute_rms_envelope(y, sr, n_buckets: int = 1000) -> list[float]:
    """Return an n_buckets-length RMS loudness envelope in [0, 1].

    Block-averages librosa's per-frame RMS into exactly n_buckets, then
    normalises against the track's OWN peak (per-track, NOT a global
    loudness reference — Phase 58.2 D-02). Rounds to 3dp so the JSON
    payload stays ~1-3 KB. Empty signal → all-zero envelope (no raise).
    """
    if y.ndim > 1:
        y = librosa.to_mono(y)
    rms = librosa.feature.rms(y=y)[0]           # default frame_length=2048, hop_length=512
    if len(rms) == 0:
        return [0.0] * n_buckets
    buckets = np.array_split(rms, n_buckets)    # block-average to exactly n_buckets
    env = np.array([b.mean() if len(b) else 0.0 for b in buckets])
    peak = env.max()
    if peak > 0:
        env = env / peak                        # normalise per-track against its OWN peak
    return [round(float(v), 3) for v in env]


def _strip_isrc_hyphens(isrc: str) -> str:
    return isrc.replace("-", "")


def _slugify(text: str) -> str:
    """Replace spaces with hyphens, strip non-alphanumeric/hyphen, collapse runs."""
    text = text.replace(" ", "-")
    text = re.sub(r"[^A-Za-z0-9\-]", "", text)
    text = re.sub(r"-{2,}", "-", text)
    text = text.strip("-")
    return text


def build_proposed_filename(
    isrc: str,
    track_title: str,
    version: list[str],
    original_filename: str,
) -> str:
    ext = ("." + original_filename.rsplit(".", 1)[-1]) if "." in original_filename else ""
    isrc_slug = _strip_isrc_hyphens(isrc)

    # Strip version text from title if it appears in parentheses (e.g. "Title (Extended Mix)")
    clean_title = track_title
    if version:
        for v in version:
            clean_title = re.sub(rf"\s*\({re.escape(v)}\)\s*$", "", clean_title).strip()

    track_slug = _slugify(clean_title)

    if version:
        version_slug = _slugify(version[0])
        return f"{isrc_slug}_{track_slug}_{version_slug}{ext}"
    return f"{isrc_slug}_{track_slug}{ext}"


def filename_matches(filename: str, isrc: str) -> bool:
    """Return True if filename already matches the target format."""
    stripped = _strip_isrc_hyphens(isrc)
    if stripped.lower() not in filename.lower():
        return False
    return filename.lower().startswith(f"{stripped.lower()}_")


def extract_dropbox_filename(url: str) -> str:
    """Extract filename from Dropbox share URL path (before query string), URL-decoded."""
    return unquote(url.split("?")[0].rstrip("/").split("/")[-1])


def dropbox_direct_url(url: str) -> str:
    return re.sub(r"dl=0", "dl=1", url)


def _get_dropbox_access_token() -> str | None:
    if not DROPBOX_REFRESH_TOKEN:
        return None
    r = requests.post("https://api.dropbox.com/oauth2/token", data={
        "grant_type": "refresh_token",
        "refresh_token": DROPBOX_REFRESH_TOKEN,
        "client_id": DROPBOX_APP_KEY,
        "client_secret": DROPBOX_APP_SECRET,
    }, timeout=30)
    if r.status_code == 200:
        return r.json().get("access_token")
    log.warning("Dropbox token refresh failed: %s", r.text[:200])
    return None


_root_namespace: str | None = None
_root_namespace_looked_up = False


def _dropbox_root_namespace(access_token: str) -> str | None:
    """Discover this member's root namespace ID for the Dropbox-API-Path-Root header.

    TNH's Dropbox is a BUSINESS TEAM, so every files/* call is namespace-scoped.
    With only Dropbox-API-Select-User set, the call resolves against no namespace:
    get_metadata returns 409 path/not_found and search_v2 returns 0 matches — a
    not-found that mimics a deleted file and silently blocked every ISRC rename.
    Sending the member's root_namespace_id as the path root is what makes team
    paths resolvable (verified against all five members: 409 bare, resolved with).

    Looked up ONCE per process and cached; None on failure so the caller degrades
    to the previous behaviour rather than raising.
    """
    global _root_namespace, _root_namespace_looked_up
    if _root_namespace_looked_up:
        return _root_namespace
    _root_namespace_looked_up = True
    if not DROPBOX_MEMBER_ID:
        log.warning("DROPBOX_MEMBER_ID unset — cannot resolve a team path root")
        return None
    try:
        # No-arg endpoint: send NO body and NO Content-Type. A JSON `null` body
        # makes Dropbox answer a bare 500 that looks like an invalid member ID.
        r = requests.post(
            "https://api.dropboxapi.com/2/users/get_current_account",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Dropbox-API-Select-User": DROPBOX_MEMBER_ID,
            },
            timeout=30,
        )
        if r.status_code != 200:
            log.warning("Dropbox root-namespace lookup failed (%d): %s", r.status_code, r.text[:200])
            return None
        _root_namespace = r.json().get("root_info", {}).get("root_namespace_id")
        log.info("Dropbox root namespace resolved: %s", _root_namespace)
    except Exception:
        log.warning("Dropbox root-namespace lookup exception:\n%s", traceback.format_exc())
    return _root_namespace


def _dropbox_api_headers(access_token: str) -> dict:
    h = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    if DROPBOX_MEMBER_ID:
        h["Dropbox-API-Select-User"] = DROPBOX_MEMBER_ID

    # Explicit env override wins; a bare namespace ID is wrapped into the header's
    # JSON shape so the var can be set to either form.
    path_root = DROPBOX_PATH_ROOT
    if path_root and path_root.isdigit():
        path_root = json.dumps({".tag": "root", "root": path_root})
    if not path_root:
        ns = _dropbox_root_namespace(access_token)
        if ns:
            path_root = json.dumps({".tag": "root", "root": ns})
    if path_root:
        h["Dropbox-API-Path-Root"] = path_root
    return h


def rename_dropbox_file(share_url: str, new_filename: str) -> str | None:
    """Rename the Dropbox file to new_filename in the same directory. Returns new path on success."""
    log.info("Dropbox rename: starting for %s", new_filename)
    try:
        access_token = _get_dropbox_access_token()
    except Exception:
        log.warning("Dropbox token fetch exception:\n%s", traceback.format_exc())
        return None
    if not access_token:
        log.warning("Dropbox rename skipped — no access token")
        return None

    headers = _dropbox_api_headers(access_token)

    try:
        r = requests.post(
            "https://api.dropboxapi.com/2/sharing/get_shared_link_metadata",
            headers=headers,
            json={"url": share_url},
            timeout=30,
        )
        log.info("Dropbox metadata status: %d", r.status_code)
        if r.status_code != 200:
            log.warning("Dropbox metadata fetch failed: %s", r.text[:300])
            return None

        meta = r.json()
        current_path = meta.get("path_display") or meta.get("path_lower")

        # Team accounts omit path from shared link metadata — resolve via file ID first
        if not current_path:
            file_id = meta.get("id")
            log.info("Dropbox: file ID from shared link metadata: %s", file_id)
            if file_id:
                r_meta = requests.post(
                    "https://api.dropboxapi.com/2/files/get_metadata",
                    headers=headers,
                    json={"path": file_id},
                    timeout=30,
                )
                log.info("Dropbox get_metadata status: %d", r_meta.status_code)
                if r_meta.status_code == 200:
                    current_path = r_meta.json().get("path_display") or r_meta.json().get("path_lower")
                    log.info("Dropbox: resolved path via file ID: %s", current_path)
                else:
                    log.warning("Dropbox get_metadata failed: %s", r_meta.text[:300])

        # Fall back to search if file ID lookup didn't resolve
        if not current_path:
            filename = meta.get("name") or extract_dropbox_filename(share_url)
            log.info("Dropbox: searching for filename %r", filename)
            r_search = requests.post(
                "https://api.dropboxapi.com/2/files/search_v2",
                headers=headers,
                json={"query": filename, "options": {"filename_only": True, "max_results": 10}},
                timeout=30,
            )
            if r_search.status_code != 200:
                log.warning("Dropbox search failed: %s", r_search.text[:300])
                return None
            matches = r_search.json().get("matches", [])
            for m in matches:
                file_meta = m.get("metadata", {}).get("metadata", {})
                if file_meta.get("name") == filename:
                    current_path = file_meta.get("path_display") or file_meta.get("path_lower")
                    break
            if not current_path:
                # Metadata name may be stale after a prior rename — try searching for the target name
                log.info("Dropbox: searching for already-renamed target %r", new_filename)
                r_search2 = requests.post(
                    "https://api.dropboxapi.com/2/files/search_v2",
                    headers=headers,
                    json={"query": new_filename, "options": {"filename_only": True, "max_results": 10}},
                    timeout=30,
                )
                if r_search2.status_code == 200:
                    for m in r_search2.json().get("matches", []):
                        file_meta = m.get("metadata", {}).get("metadata", {})
                        if file_meta.get("name") == new_filename:
                            current_path = file_meta.get("path_display") or file_meta.get("path_lower")
                            break
            if not current_path:
                log.warning("Dropbox: could not resolve path for %r or %r", filename, new_filename)
                return None

        parent = current_path.rsplit("/", 1)[0]
        new_path = f"{parent}/{new_filename}"

        # Case-INSENSITIVE: Dropbox paths are case-insensitive, and now that a path
        # root is sent, get_shared_link_metadata resolves the path — but its
        # SharedLinkMetadata type carries only path_lower, never path_display. So an
        # already-correct file compares lowercase-vs-mixed-case here; an exact
        # comparison would attempt a move onto itself and fail with
        # to/conflict/file on every poll cycle, forever.
        if current_path.lower() == new_path.lower():
            log.info("Dropbox file already has correct name: %s", new_filename)
            return new_path

        log.info("Renaming Dropbox file: %s -> %s", current_path, new_path)
        r2 = requests.post(
            "https://api.dropboxapi.com/2/files/move_v2",
            headers=headers,
            json={"from_path": current_path, "to_path": new_path, "autorename": False},
            timeout=30,
        )
        log.info("Dropbox move status: %d", r2.status_code)
        if r2.status_code == 200:
            log.info("Dropbox rename OK: %s", new_filename)
            return new_path
        log.warning("Dropbox move failed: %s", r2.text[:300])
        return None
    except Exception:
        log.warning("Dropbox rename exception:\n%s", traceback.format_exc())
        return None


def create_dropbox_share_link(new_path: str) -> str | None:
    """Create a shared link for the file at new_path. Returns the share URL or None."""
    try:
        access_token = _get_dropbox_access_token()
    except Exception:
        log.warning("Dropbox token fetch exception:\n%s", traceback.format_exc())
        return None
    if not access_token:
        return None

    headers = _dropbox_api_headers(access_token)
    r = requests.post(
        "https://api.dropboxapi.com/2/sharing/create_shared_link_with_settings",
        headers=headers,
        json={"path": new_path},
        timeout=30,
    )
    if r.status_code == 200:
        url = r.json().get("url", "")
        log.info("New share link: %s", url)
        return url
    # Already shared — fetch the existing link
    if r.status_code == 409 and "shared_link_already_exists" in r.text:
        data = r.json().get("error", {}).get("shared_link_already_exists", {})
        url = data.get("metadata", {}).get("url", "")
        if url:
            log.info("Existing share link: %s", url)
            return url
        # Fall back to list_shared_links
        r2 = requests.post(
            "https://api.dropboxapi.com/2/sharing/list_shared_links",
            headers=headers,
            json={"path": new_path, "direct_only": True},
            timeout=30,
        )
        if r2.status_code == 200:
            links = r2.json().get("links", [])
            if links:
                url = links[0].get("url", "")
                log.info("Fetched existing share link: %s", url)
                return url
    log.warning("Failed to create share link: %s", r.text[:300])
    return None


# ── Notion helpers ────────────────────────────────────────────────────────────

def _notion_sleep_post(url: str, payload: dict) -> dict:
    time.sleep(NOTION_SLEEP)
    r = requests.post(url, headers=NOTION_HEADERS, json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def _notion_sleep_get(url: str) -> dict:
    time.sleep(NOTION_SLEEP)
    r = requests.get(url, headers=NOTION_HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def _notion_sleep_patch(url: str, payload: dict) -> dict:
    time.sleep(NOTION_SLEEP)
    r = requests.patch(url, headers=NOTION_HEADERS, json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def post_notion_comment(page_id: str, message: str) -> None:
    """Post a comment to a Notion page. Never raises — logs on failure."""
    try:
        _notion_sleep_post(
            "https://api.notion.com/v1/comments",
            {
                "parent": {"page_id": page_id},
                "rich_text": [{"type": "text", "text": {"content": message}}],
            },
        )
    except Exception:
        log.warning("Failed to post Notion comment to %s:\n%s", page_id, traceback.format_exc())



# ── Spotify helpers ───────────────────────────────────────────────────────────

def get_spotify_token() -> str:
    global _spotify_token, _spotify_token_expiry
    if time.monotonic() < _spotify_token_expiry - 60:
        return _spotify_token
    r = requests.post(
        "https://accounts.spotify.com/api/token",
        data={
            "grant_type": "client_credentials",
            "client_id": SPOTIFY_CLIENT_ID,
            "client_secret": SPOTIFY_CLIENT_SECRET,
        },
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    _spotify_token = data["access_token"]
    _spotify_token_expiry = time.monotonic() + data["expires_in"]
    log.info("Spotify token refreshed (expires in %ds)", data["expires_in"])
    return _spotify_token


def _spotify_get(url: str, **kwargs) -> requests.Response:
    """GET with automatic token injection and 429 backoff."""
    for attempt in range(3):
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {get_spotify_token()}"},
            timeout=15,
            **kwargs,
        )
        if r.status_code == 429:
            retry_after = min(int(r.headers.get("Retry-After", 5)), 60)
            log.warning("Spotify rate limited — sleeping %ds", retry_after)
            time.sleep(retry_after)
            continue
        return r
    r.raise_for_status()
    return r


def spotify_track_by_isrc(isrc: str) -> dict | None:
    r = _spotify_get(
        "https://api.spotify.com/v1/search",
        params={"q": f"isrc:{isrc}", "type": "track", "limit": 1},
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    items = r.json().get("tracks", {}).get("items", [])
    return items[0] if items else None


def spotify_audio_features(track_id: str) -> dict | None:
    r = _spotify_get(f"https://api.spotify.com/v1/audio-features/{track_id}")
    if r.status_code in (403, 404):
        return None
    r.raise_for_status()
    return r.json()


def format_key(key_int: int, mode_int: int) -> str:
    if key_int == -1:
        return ""
    return f"{_KEY_NAMES[key_int]} {'major' if mode_int == 1 else 'minor'}"


# Krumhansl-Schmuckler key-profile weights (Krumhansl & Kessler, 1982).
_KS_MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
_KS_MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]


def estimate_key(y, sr) -> str:
    """Estimate musical key: mean chroma profile correlated against the 24 Krumhansl-
    Schmuckler major/minor key profiles, best match wins. Returns 'A minor' / 'C major'
    (same format as format_key) or '' if undecidable. ~70-80% accurate; relative
    major/minor can flip - the manual-track editor's key field is the override. Reuses
    the (y, sr) decode from analyse_audio (no second librosa.load)."""
    import numpy as np
    try:
        y_mono = librosa.to_mono(y) if getattr(y, "ndim", 1) > 1 else y
        chroma = librosa.feature.chroma_cqt(y=y_mono, sr=sr).mean(axis=1)
    except Exception:
        return ""
    if chroma is None or not np.any(chroma):
        return ""

    def _corr(a, b):
        a = np.asarray(a, dtype=float) - np.mean(a)
        b = np.asarray(b, dtype=float) - np.mean(b)
        denom = np.sqrt((a * a).sum()) * np.sqrt((b * b).sum())
        return float((a * b).sum() / denom) if denom else 0.0

    best_score, best_root, best_major = -2.0, 0, True
    for root in range(12):
        rotated = np.roll(chroma, -root)  # bring pitch-class `root` into the tonic slot
        maj, minr = _corr(rotated, _KS_MAJOR), _corr(rotated, _KS_MINOR)
        if maj > best_score:
            best_score, best_root, best_major = maj, root, True
        if minr > best_score:
            best_score, best_root, best_major = minr, root, False
    return f"{_KEY_NAMES[best_root]} {'major' if best_major else 'minor'}"


def query_spotify_candidates() -> list[dict]:
    """Query tracks with ISRC set but key field empty."""
    url = f"https://api.notion.com/v1/databases/{TRACKS_DB_ID}/query"
    pages: list[dict] = []
    cursor = None
    while True:
        payload: dict = {
            "filter": {
                "and": [
                    {"property": "isrc", "rich_text": {"is_not_empty": True}},
                    {"property": "key",  "rich_text": {"is_empty": True}},
                ]
            },
            "page_size": 100,
        }
        if cursor:
            payload["start_cursor"] = cursor
        data = _notion_sleep_post(url, payload)
        pages.extend(data.get("results", []))
        if data.get("has_more"):
            cursor = data["next_cursor"]
        else:
            break
    return pages


def write_spotify_fields(page_id: str, bpm: int, key: str) -> None:
    props: dict = {"bpm": {"number": bpm}}
    if key:
        props["key"] = {"rich_text": [{"type": "text", "text": {"content": key}}]}
    if DRY_RUN:
        log.info("[DRY RUN] Would PATCH %s → bpm=%d, key=%s", page_id, bpm, key or "(none)")
    else:
        _notion_sleep_patch(f"https://api.notion.com/v1/pages/{page_id}", {"properties": props})
        log.info("Wrote Spotify fields: bpm=%d, key=%s", bpm, key or "(none)")


def process_spotify_track(track: dict) -> None:
    name = track["track"] or track["page_id"]
    log.info("── Spotify: %s | ISRC: %s", name, track["isrc"])

    spotify_track = spotify_track_by_isrc(track["isrc"])
    if not spotify_track:
        log.info("No Spotify match for ISRC %s — skipping", track["isrc"])
        return

    features = spotify_audio_features(spotify_track["id"])
    if not features:
        log.info("No audio features for Spotify ID %s — skipping", spotify_track["id"])
        return

    bpm = int(round(features["tempo"]))
    key = format_key(features["key"], features["mode"])
    log.info("Spotify result: bpm=%d, key=%s", bpm, key or "(no key detected)")
    write_spotify_fields(track["page_id"], bpm, key)


def query_rename_candidates() -> list[dict]:
    """Return ALL fully-enriched tracks, for the caller to filter by filename.

    Previously this took only the 50 least-recently-edited and relied on renames
    rotating them to the bottom. That deadlocks: a track whose name is ALREADY
    correct is skipped without any write, so its last_edited_time never changes
    and the same 50 come back every cycle forever. Once the head of the queue was
    all-correct the pass stalled permanently and mis-named masters further down
    could never surface — 271 of them, invisible.

    "Filename doesn't match the ISRC" is computed from Notion values, so it can't
    be expressed as a Notion filter; the full set has to come back and be filtered
    here. The caller still caps the RENAMES per cycle (RENAME_PASS_LIMIT), so the
    work stays bounded — it's the candidate scan that must be complete.
    """
    url = f"https://api.notion.com/v1/databases/{TRACKS_DB_ID}/query"
    payload: dict = {
        "filter": {
            "and": [
                {"property": "isrc",     "rich_text": {"is_not_empty": True}},
                {"property": "master",   "url":       {"is_not_empty": True}},
                {"property": "bpm",      "number":    {"is_not_empty": True}},
                {"property": "duration", "rich_text": {"is_not_empty": True}},
            ]
        },
        "sorts": [{"timestamp": "last_edited_time", "direction": "ascending"}],
        "page_size": 100,
    }
    pages: list[dict] = []
    cursor = None
    while True:
        if cursor:
            payload["start_cursor"] = cursor
        data = _notion_sleep_post(url, payload)
        pages.extend(data.get("results", []))
        if not data.get("has_more"):
            break
        cursor = data["next_cursor"]
    return pages


def query_no_isrc_candidates() -> list[dict]:
    """Query tracks that have a Dropbox master but no ISRC and need BPM/duration."""
    url = f"https://api.notion.com/v1/databases/{TRACKS_DB_ID}/query"
    payload = {
        "filter": {
            "and": [
                {"property": "master", "url":       {"is_not_empty": True}},
                {"property": "isrc",   "rich_text": {"is_empty": True}},
                {"or": [
                    {"property": "bpm",      "number":    {"is_empty": True}},
                    {"property": "duration", "rich_text": {"is_empty": True}},
                ]},
            ]
        },
        "sorts": [{"timestamp": "last_edited_time", "direction": "ascending"}],
        "page_size": 20,
    }
    data = _notion_sleep_post(url, payload)
    return data.get("results", [])


def query_tracks() -> list[dict]:
    """Query Notion for tracks needing enrichment. Server-side filter + paginated."""
    url = f"https://api.notion.com/v1/databases/{TRACKS_DB_ID}/query"
    pages: list[dict] = []
    cursor = None

    while True:
        payload: dict = {
            "filter": {
                "and": [
                    {"property": "isrc",   "rich_text": {"is_not_empty": True}},
                    {"property": "master", "url":       {"is_not_empty": True}},
                    {"or": [
                        {"property": "bpm",      "number":    {"is_empty": True}},
                        {"property": "duration", "rich_text": {"is_empty": True}},
                    ]},
                ]
            },
            "page_size": 100,
        }
        if cursor:
            payload["start_cursor"] = cursor

        data = _notion_sleep_post(url, payload)
        pages.extend(data.get("results", []))

        if data.get("has_more"):
            cursor = data["next_cursor"]
        else:
            break

    return pages


def no_isrc_work_needed(state: dict) -> tuple[bool, bool]:
    """(need_audio, need_master) for an ISRC-less track, given what the portal
    already holds. Pure, because it is the EXIT CONDITION of a loop that
    otherwise never terminates -- an empty dict (no Supabase row, or the read
    failed) must mean "do the work", never "skip"."""
    state = state or {}
    need_audio = not (state.get("bpm") and state.get("duration"))
    need_master = not state.get("master_url")
    return need_audio, need_master


def supabase_track_state(page_id: str) -> dict:
    """What the portal ALREADY holds for a track, so the no-ISRC pass can stop.

    That pass filters on NOTION's bpm/duration, but write_bpm_duration writes to
    SUPABASE (sync-safe-by-omission, 88.4 D-05), so the Notion fields stay empty
    forever and an ISRC-less track matches the filter on EVERY cycle -- it
    re-downloaded and re-analysed a master that was already done, indefinitely.
    Notion cannot answer "is this done"; only the portal can."""
    sb = _get_supabase()
    if not sb:
        return {}
    try:
        rows = (
            sb.table("tracks")
            .select("bpm, duration, master_url")
            .eq("notion_page_id", page_id)
            .limit(1)
            .execute()
            .data
        ) or []
        return rows[0] if rows else {}
    except Exception:
        log.warning("Supabase state read failed for %s", page_id)
        return {}


def extract_track_fields(page: dict) -> dict:
    """Parse fields from a Notion track page."""
    props = page.get("properties", {})

    def rich_text(key: str) -> str:
        return "".join(t.get("plain_text", "") for t in props.get(key, {}).get("rich_text", [])).strip()

    def title(key: str) -> str:
        return "".join(t.get("plain_text", "") for t in props.get(key, {}).get("title", [])).strip()

    return {
        "page_id":     page["id"],
        "track":       title("track") or rich_text("track"),
        "isrc":        rich_text("isrc"),
        "bpm":         props.get("bpm", {}).get("number"),
        "duration":    rich_text("duration"),
        "key":         rich_text("key"),
        "master":      (props.get("master", {}).get("url") or "").strip(),
        "version":     [o["name"] for o in props.get("version", {}).get("multi_select", [])],
    }


def write_master_url(page_id: str, url: str) -> None:
    """Writes tracks.master_url directly to Supabase (mirrors the tracks.waveform
    write below, enrich_tracks.py ~804). Safe as of 88.4 R16 / CONTEXT D-05:
    scripts/sync_tracks_artists.py's track_rows dict now OMITS master_url
    (88.4 plan 01, sync-safe-by-omission — the same mechanism already
    protecting `waveform`), so this direct write is no longer reverted by the
    next 30-min sync. This used to PATCH the Notion `master` property (note:
    NOT `master_url` — that was always the Notion property's real name); the
    Notion push is gone, this now targets the portal column directly."""
    sb = _get_supabase()
    if not sb:
        return
    if DRY_RUN:
        log.info("[DRY RUN] Would update tracks.master_url for %s -> %s", page_id, url)
        return
    sb.table("tracks").update({"master_url": url}).eq("notion_page_id", page_id).execute()
    log.info("Wrote tracks.master_url: %s -> %s", page_id, url)


def write_bpm_duration(page_id: str, bpm: int, duration: str, key: str = "") -> None:
    """Writes tracks.bpm and tracks.duration directly to Supabase (key too,
    when the caller derived one). Safe as of 88.4 R16 / CONTEXT D-05: the
    sync's track_rows dict now omits bpm/key/duration (88.4 plan 01), so this
    direct write is no longer reverted every 30 minutes. Payload is built
    conditionally, same as the Notion PATCH this replaces: `key` is only
    included when derived, so a track with no detected key never has a good
    key value overwritten with a null."""
    payload = {"bpm": int(bpm), "duration": duration}
    if key:
        payload["key"] = key
    sb = _get_supabase()
    if not sb:
        return
    if DRY_RUN:
        log.info("[DRY RUN] Would update tracks bpm=%d, duration=%s, key=%s for %s", bpm, duration, key or "(none)", page_id)
        return
    sb.table("tracks").update(payload).eq("notion_page_id", page_id).execute()
    log.info("Wrote to tracks: bpm=%d, duration=%s, key=%s", bpm, duration, key or "(none)")

# ── Supabase waveform write (Phase 58.2) ───────────────────────────────────────

_supabase = None
_supabase_init = False


def _get_supabase():
    """Lazily build the Supabase client from env. Returns None (and warns once)
    when creds are absent so the enricher's Notion BPM work still runs. The KEY
    is never logged."""
    global _supabase, _supabase_init
    if _supabase_init:
        return _supabase
    _supabase_init = True
    if not (SUPABASE_URL and SUPABASE_KEY):
        log.warning("Supabase creds absent (SUPABASE_URL/SUPABASE_KEY) — waveform write disabled; BPM flow continues.")
        _supabase = None
        return None
    try:
        from supabase import create_client
        _supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    except Exception:
        log.error("Supabase client init failed — waveform write disabled:\n%s", traceback.format_exc())
        _supabase = None
    return _supabase


def waveform_already_computed(isrc: str) -> bool:
    """Supabase-side idempotency: True when tracks.waveform for this ISRC is
    already non-null (skip re-compute). Notion has no visibility into this
    column, so the check MUST hit Supabase (Phase 58.2 Pitfall 4)."""
    sb = _get_supabase()
    if not sb or not isrc:
        return False
    try:
        rows = sb.table("tracks").select("waveform").eq("isrc", isrc).limit(1).execute().data or []
    except Exception:
        log.warning("waveform_already_computed check failed for %s (treating as not-computed):\n%s", isrc, traceback.format_exc())
        return False
    return bool(rows and rows[0].get("waveform"))


def write_waveform(isrc: str, env: list[float]) -> None:
    """Write the RMS envelope to tracks.waveform, keyed by ISRC. Logs only the
    ISRC + bucket count — never the array or the key (T-58.2-17)."""
    sb = _get_supabase()
    if not sb or not isrc:
        return
    if DRY_RUN:
        log.info("[DRY RUN] Would write waveform (%d buckets) for %s", len(env), isrc)
        return
    sb.table("tracks").update({"waveform": env}).eq("isrc", isrc).execute()
    log.info("Wrote waveform (%d buckets) for %s", len(env), isrc)


def query_waveform_candidates(limit: int = WAVEFORM_PASS_LIMIT) -> list[dict]:
    """Supabase worklist: tracks with a master + ISRC but a NULL waveform.

    query_tracks() only returns tracks MISSING bpm/duration, so a track enriched
    before Phase 58.2 — or by the no-ISRC pass, which never writes a waveform —
    never re-enters that pass and would stay flat-barred in the portal player
    forever. `waveform` lives only in Supabase, so this worklist CANNOT be
    expressed as a Notion filter; it has to be queried here.

    Over-fetches then drops known-failed ISRCs so one permanently-undecodable
    master can't wedge the head of the queue every cycle.
    """
    sb = _get_supabase()
    if not sb:
        return []
    rows = (
        sb.table("tracks")
        .select("isrc, title, artist, master_url")
        .is_("waveform", "null")
        .not_.is_("master_url", "null")
        .not_.is_("isrc", "null")
        .limit(max(limit * 4, limit))
        .execute()
        .data
    ) or []
    fresh = [r for r in rows if r.get("isrc") not in _failed_waveform_isrcs]
    return fresh[:limit]


def process_waveform_only(row: dict) -> None:
    """Decode a master and write ONLY tracks.waveform.

    No Notion write: these tracks already have bpm/duration, and no beat_track
    either — the envelope needs the raw signal, not the tempo.
    """
    isrc = row["isrc"]
    name = row.get("title") or isrc
    log.info("── (waveform) %s | ISRC: %s", name, isrc)
    local_path = None
    try:
        local_path = download_dropbox_file(row["master_url"])
        t0 = time.monotonic()
        y, sr = librosa.load(local_path, sr=None)
        env = compute_rms_envelope(y, sr)
        log.info("Envelope computed in %.1fs (%d buckets)", time.monotonic() - t0, len(env))
        write_waveform(isrc, env)
    finally:
        if local_path:
            try:
                os.remove(local_path)
            except OSError:
                log.warning("Could not delete temp file: %s", local_path)


# ── Key detection pass (musical key -> Notion; the sync carries it to tracks.key) ─

def write_key(page_id: str, key: str | None) -> None:
    """Writes tracks.key directly to Supabase. Safe as of 88.4 R16 / CONTEXT
    D-05: scripts/sync_tracks_artists.py's track_rows dict now OMITS `key`
    (88.4 plan 01, sync-safe-by-omission — the same mechanism that already
    protects the enricher-owned `waveform` column), so this direct write is
    no longer reverted by the next 30-min sync. This function used to PATCH
    only the Notion `key` property, because a direct Supabase write would
    have been reverted while `key` was still in the sync's track_rows dict —
    that constraint is exactly what 88.4 plan 01 inverted."""
    sb = _get_supabase()
    if not sb:
        return
    if DRY_RUN:
        log.info("[DRY RUN] Would update tracks.key for %s -> %r", page_id, key)
        return
    sb.table("tracks").update({"key": key}).eq("notion_page_id", page_id).execute()
    log.info("Wrote tracks.key: %s -> %r", page_id, key)


def query_key_candidates(limit: int = KEY_PASS_LIMIT) -> list[dict]:
    """Supabase worklist: tracks with a master but NULL key. NOT ISRC-gated, so
    pre-release / no-ISRC tracks with a master are covered (the Spotify path can't
    reach them). `key` is the sync target in Supabase, so the worklist is queried
    here. Over-fetches, then drops ids already written this run (the sync lag keeps
    them key-null in Supabase for a cycle or two)."""
    sb = _get_supabase()
    if not sb:
        return []
    rows = (
        sb.table("tracks")
        .select("notion_page_id, isrc, title, master_url")
        .is_("key", "null")
        .not_.is_("master_url", "null")
        .limit(max(limit * 4, limit))
        .execute()
        .data
    ) or []
    fresh = [r for r in rows if r.get("notion_page_id") not in _key_done_ids]
    return fresh[:limit]


def load_key_excerpt(path: str):
    """Decode at most KEY_EXCERPT_SECONDS of mono 22.05kHz audio, so memory is
    bounded whatever the master's length. Containers libsndfile can't open
    (.mp4/.m4v video masters, Atmos) go through ffmpeg; anything ffmpeg can't
    decode either raises."""
    try:
        return librosa.load(path, sr=KEY_SAMPLE_RATE, mono=True, duration=KEY_EXCERPT_SECONDS)
    except Exception:
        if not shutil.which("ffmpeg"):
            raise
    wav_path = path + ".key-excerpt.wav"
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", path,
             "-t", str(KEY_EXCERPT_SECONDS), "-vn", "-ac", "1", "-ar", str(KEY_SAMPLE_RATE), wav_path],
            check=True, capture_output=True, timeout=300,
        )
        return librosa.load(wav_path, sr=KEY_SAMPLE_RATE, mono=True)
    finally:
        try:
            os.remove(wav_path)
        except OSError:
            pass


def process_key_only(row: dict) -> None:
    """Decode an excerpt of a master and write ONLY tracks.key.

    Claims the row first by writing key='' (not NULL, so it leaves the
    worklist), so a master that kills the process can't be retried at the head
    of the queue on every restart. A download failure is transient and
    releases the claim; a decode failure keeps it ('' = tried, no key)."""
    pid = row.get("notion_page_id")
    name = row.get("title") or row.get("isrc") or pid
    log.info("-- (key) %s | ISRC: %s", name, row.get("isrc"))
    _key_done_ids.add(pid)
    write_key(pid, "")
    local_path = None
    try:
        try:
            try:
                local_path = download_dropbox_file(row["master_url"])
            except SourceTooLarge as e:
                # keep the claim: '' already written above means tried-and-no-key,
                # so an oversize master is not re-queued every cycle forever.
                log.warning("(key) skipping oversize master: %s", e)
                return
        except Exception:
            write_key(pid, None)
            raise
        t0 = time.monotonic()
        y, sr = load_key_excerpt(local_path)
        key = estimate_key(y, sr)
        log.info("Key detected in %.1fs - %s", time.monotonic() - t0, key or "(none)")
        if key:
            write_key(pid, key)
    finally:
        if local_path:
            try:
                os.remove(local_path)
            except OSError:
                log.warning("Could not delete temp file: %s", local_path)


# ── Dropbox download ──────────────────────────────────────────────────────────

def download_dropbox_file(url: str) -> str:
    """Download file to /tmp/<filename>. Returns local path."""
    filename = extract_dropbox_filename(url)
    local_path = f"/tmp/{filename}"
    log.info("Downloading %s ...", filename)
    r = requests.get(dropbox_direct_url(url), timeout=120, stream=True)
    r.raise_for_status()
    declared = int(r.headers.get("Content-Length") or 0)
    if declared and declared > MAX_AUDIO_BYTES:
        r.close()
        raise SourceTooLarge("%s is %.0f MB (limit %.0f MB)"
                             % (filename, declared / 1048576, MAX_AUDIO_BYTES / 1048576))
    written = 0
    try:
        with open(local_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                f.write(chunk)
                written += len(chunk)
                # Dropbox does not always send Content-Length, so stop on the way
                # up too rather than trusting the header.
                if written > MAX_AUDIO_BYTES:
                    raise SourceTooLarge("%s exceeded %.0f MB mid-download"
                                         % (filename, MAX_AUDIO_BYTES / 1048576))
    except SourceTooLarge:
        try:
            os.remove(local_path)
        except Exception:
            pass
        raise
    return local_path


# ── Audio analysis ────────────────────────────────────────────────────────────

def analyse_audio(path: str, return_signal: bool = False):
    """Return (bpm, duration_str). Logs wall-clock time.

    When return_signal=True, also returns the decoded (y, sr) as
    (bpm, duration, y, sr) so callers can reuse the SAME decode for the RMS
    envelope (Phase 58.2 — decode once, no second librosa.load).
    """
    t0 = time.monotonic()
    y, sr = librosa.load(path, sr=None)
    tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
    bpm = int(round(float(tempo) if not hasattr(tempo, "__len__") else float(tempo[0])))
    duration = format_duration(librosa.get_duration(path=path))
    log.info("Analysis done in %.1fs — BPM=%d, duration=%s", time.monotonic() - t0, bpm, duration)
    if return_signal:
        return bpm, duration, y, sr
    return bpm, duration


# ── Per-track processing ──────────────────────────────────────────────────────

def process_track(track: dict) -> None:
    name = track["track"] or track["page_id"]
    log.info("── %s | ISRC: %s", name, track["isrc"])

    original_filename = extract_dropbox_filename(track["master"])
    local_path = None

    try:
        local_path = download_dropbox_file(track["master"])
        bpm, duration, y, sr = analyse_audio(local_path, return_signal=True)
        try:
            key = estimate_key(y, sr)
        except Exception:
            key = ""
            log.warning("Key estimation failed for %s (continuing):\n%s", track["isrc"], traceback.format_exc())
        write_bpm_duration(track["page_id"], bpm, duration, key)
        log.info("Result — BPM=%d, duration=%s, key=%s", bpm, duration, key or "(none)")

        # Waveform (Phase 58.2): reuse the decode above; write the RMS envelope to
        # Supabase tracks.waveform, keyed by ISRC. Isolated so a Supabase outage or
        # a waveform error never breaks the existing BPM/rename flow.
        try:
            if not waveform_already_computed(track["isrc"]):
                env = compute_rms_envelope(y, sr)
                write_waveform(track["isrc"], env)
            else:
                log.info("Waveform already present — skipping %s", track["isrc"])
        except Exception:
            log.warning("Waveform step failed for %s (continuing):\n%s", track["isrc"], traceback.format_exc())

        proposed = build_proposed_filename(
            track["isrc"], track["track"], track["version"], original_filename
        )
        if original_filename == proposed:
            log.info("Filename OK — no rename needed: %s", original_filename)
        elif DRY_RUN:
            log.info("[DRY RUN] Would rename: %s -> %s", original_filename, proposed)
        else:
            log.info("CURRENT:  %s", original_filename)
            log.info("PROPOSED: %s", proposed)
            new_path = rename_dropbox_file(track["master"], proposed)
            if new_path:
                new_url = create_dropbox_share_link(new_path)
                if new_url:
                    write_master_url(track["page_id"], new_url)

    finally:
        if local_path:
            try:
                os.remove(local_path)
            except OSError:
                log.warning("Could not delete temp file: %s", local_path)


# ── Poll cycle ────────────────────────────────────────────────────────────────

def poll_cycle() -> None:
    sweep_stale_tmp()
    log.info("=== Poll cycle: %s ===", datetime.now(timezone.utc).isoformat())

    try:
        pages = query_tracks()
    except Exception:
        log.error("Notion query failed:\n%s", traceback.format_exc())
        return

    queued = [p for p in pages if p["id"].replace("-", "") not in _failed_ids]
    log.info("Tracks queued: %d (of %d returned)", len(queued), len(pages))

    for page in queued:
        try:
            track = extract_track_fields(page)
            process_track(track)
        except Exception:
            page_id = page["id"].replace("-", "")
            name = (
                "".join(
                    t.get("plain_text", "")
                    for t in page.get("properties", {})
                    .get("track", {})
                    .get("title", [])
                ) or page_id
            )
            tb = traceback.format_exc()
            log.error("Error processing '%s':\n%s", name, tb)
            short_msg = tb.strip().splitlines()[-1][:200]
            post_notion_comment(
                page_id,
                f"enrich_tracks error [{date.today()}]: {short_msg}",
            )
            _failed_ids.add(page_id)
            continue

    # Rename-only pass: catch enriched tracks whose Dropbox file wasn't renamed yet
    try:
        rename_pages = query_rename_candidates()
    except Exception:
        log.warning("Rename-candidate query failed:\n%s", traceback.format_exc())
        rename_pages = []

    # Filter to genuine mismatches FIRST, then cap — capping the scan instead is
    # what deadlocked this pass (see query_rename_candidates).
    mismatched = []
    for page in rename_pages:
        if page["id"].replace("-", "") in _failed_ids:
            continue
        try:
            track = extract_track_fields(page)
            original_filename = extract_dropbox_filename(track["master"])
            proposed = build_proposed_filename(
                track["isrc"], track["track"], track["version"], original_filename
            )
            if original_filename.lower() == proposed.lower():
                continue
            mismatched.append((page, track, original_filename, proposed))
        except Exception:
            log.error("Rename-only scan error for %s:\n%s", page["id"], traceback.format_exc())

    batch = mismatched[:RENAME_PASS_LIMIT]
    if mismatched:
        log.info("Rename-only: %d of %d scanned tracks need renaming; doing %d this cycle",
                 len(mismatched), len(rename_pages), len(batch))
        if len(mismatched) > len(batch):
            log.info("Rename-only: %d deferred to later cycles", len(mismatched) - len(batch))

    for page, track, original_filename, proposed in batch:
        try:
            log.info("Rename-only: %s -> %s", original_filename, proposed)
            if not DRY_RUN:
                new_path = rename_dropbox_file(track["master"], proposed)
                if new_path:
                    new_url = create_dropbox_share_link(new_path)
                    if new_url:
                        write_master_url(track["page_id"], new_url)
            else:
                log.info("[DRY RUN] Would rename: %s -> %s", original_filename, proposed)
        except Exception:
            log.error("Rename-only error for %s:\n%s", page["id"], traceback.format_exc())

    # Spotify pass disabled — audio features endpoint (BPM/key) is 403 for client
    # credentials apps. Popularity tracking handled by tnh-spotify-tracker service.
    log.debug("Spotify enrichment pass skipped — audio features unavailable")

    # No-ISRC pass: enrich BPM/duration for tracks with a master link but no ISRC yet
    try:
        no_isrc_pages = query_no_isrc_candidates()
    except Exception:
        log.warning("No-ISRC query failed:\n%s", traceback.format_exc())
        no_isrc_pages = []

    if no_isrc_pages:
        log.info("No-ISRC tracks to enrich: %d", len(no_isrc_pages))

    for page in no_isrc_pages:
        if page["id"].replace("-", "") in _failed_ids:
            continue
        local_path = None
        try:
            track = extract_track_fields(page)
            name = track["track"] or track["page_id"]
            need_audio, need_master = no_isrc_work_needed(supabase_track_state(track["page_id"]))
            if not need_audio and not need_master:
                continue
            log.info("── (no ISRC) %s", name)
            # The master link needs no ISRC and no audio work -- withholding it
            # until one is minted kept finished, approved masters out of the
            # portal (and out of DJ promo) for no reason.
            if need_master:
                write_master_url(track["page_id"], track["master"])
            if need_audio:
                local_path = download_dropbox_file(track["master"])
                bpm, duration = analyse_audio(local_path)
                write_bpm_duration(track["page_id"], bpm, duration)
                log.info("Result — BPM=%d, duration=%s", bpm, duration)
        except Exception:
            page_id = page["id"].replace("-", "")
            log.error("No-ISRC error for %s:\n%s", page_id, traceback.format_exc())
            _failed_ids.add(page_id)
        finally:
            if local_path:
                try:
                    os.remove(local_path)
                except OSError:
                    log.warning("Could not delete temp file: %s", local_path)

    # Waveform-only pass: fill tracks.waveform for tracks the main pass will never
    # revisit because they already have bpm+duration. Runs LAST and is bounded by
    # WAVEFORM_PASS_LIMIT so its decode cost never delays the BPM work above.
    try:
        wf_rows = query_waveform_candidates()
    except Exception:
        log.warning("Waveform-candidate query failed:\n%s", traceback.format_exc())
        wf_rows = []

    if wf_rows:
        log.info("Waveform-only tracks to fill: %d", len(wf_rows))

    for row in wf_rows:
        try:
            process_waveform_only(row)
        except Exception:
            isrc = row.get("isrc")
            log.error("Waveform-only error for %s:\n%s", isrc, traceback.format_exc())
            _failed_waveform_isrcs.add(isrc)

    # Key-detection pass: fill tracks.key for tracks with a master but no key yet.
    # Writes to NOTION (sync carries it); NOT ISRC-gated so pre-release tracks count.
    # Bounded by KEY_PASS_LIMIT; _key_done_ids avoids re-decoding during the sync lag.
    try:
        key_rows = query_key_candidates()
    except Exception:
        log.warning("Key-candidate query failed: %s", traceback.format_exc())
        key_rows = []

    if key_rows:
        log.info("Key-detection tracks to fill: %d", len(key_rows))

    for row in key_rows:
        try:
            process_key_only(row)
        except Exception:
            pid = row.get("notion_page_id")
            log.error("Key-only error for %s: %s", pid, traceback.format_exc())
            _key_done_ids.add(pid)


def main() -> None:
    log.info("enrich_tracks v2 starting — DRY_RUN=%s, interval=%ds", DRY_RUN, POLL_INTERVAL)
    token = _get_dropbox_access_token()
    if token:
        log.info("Dropbox token OK")
    else:
        log.warning("Dropbox token FAILED — renames will be skipped")
    while True:
        poll_cycle()
        log.info("Sleeping %ds...", POLL_INTERVAL)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
