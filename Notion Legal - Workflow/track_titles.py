"""Track titles from the portal (Supabase `tracks`), Notion per-id fallback.

126.1 D-02: the Legal workers (watch_drafts.py, process_executed.py) used to read
each track's title from the Notion Tracks DB. The portal is now the store of
record, so the title comes from `tracks.title` keyed by `notion_page_id` in ONE
request. Any id the portal does not answer for -- no row, a blank title, an id
that is not a Notion page id, or Supabase unset / unreachable -- falls back to
the caller's Notion lookup for THAT id, so the workers keep running through the
parallel run (and with no Supabase variables at all).

A wrong key would otherwise fall back silently forever, so the first fallback in
a process is logged at WARNING. The log line names the reason only, never the
key or the request headers.

Pure apart from the injected `get`; no side effects at import.
"""
import re

import requests

_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_warned = False


def _norm(page_id):
    return (page_id or "").replace("-", "").strip().lower()


def _hyphenate(n):
    return f"{n[:8]}-{n[8:12]}-{n[12:16]}-{n[16:20]}-{n[20:]}"


def _warn_once(log, count, reason):
    global _warned
    if _warned or not count:
        return
    _warned = True
    log(f"WARNING track titles: using Notion for {count} id(s): {reason}")


def resolve_track_titles(ids, fallback, *, url, key, get=requests.get, log=print):
    """Titles for `ids`, same length and order; '' when neither store knows one.

    `fallback(page_id)` is the Notion title lookup, called once per id the
    portal could not answer for (with the id exactly as the caller gave it).
    """
    ids = list(ids or [])
    norm = [_norm(i) for i in ids]
    valid = sorted({n for n in norm if _ID_RE.match(n)})

    by_id = {}
    reason = ""
    if not valid:
        reason = "no valid track ids" if ids else ""
    elif not url or not key:
        reason = "SUPABASE_URL/SUPABASE_KEY unset"
    else:
        try:
            r = get(
                f"{url.rstrip('/')}/rest/v1/tracks",
                params={
                    "select": "notion_page_id,title",
                    "notion_page_id": "in.(" + ",".join(_hyphenate(n) for n in valid) + ")",
                },
                headers={"apikey": key, "Authorization": f"Bearer {key}"},
                timeout=20,
            )
            if r.status_code != 200:
                reason = f"Supabase HTTP {r.status_code}"
            else:
                for row in r.json() or []:
                    n = _norm(row.get("notion_page_id"))
                    title = (row.get("title") or "").strip()
                    if n and title:
                        by_id[n] = title
        except Exception as e:  # never echo the request: it carries the key
            reason = f"Supabase request failed ({type(e).__name__})"

    out = []
    fell_back = 0
    for raw, n in zip(ids, norm):
        title = by_id.get(n, "")
        if not title and raw:
            fell_back += 1
            try:
                title = (fallback(raw) or "").strip()
            except Exception:
                title = ""
        out.append(title)

    _warn_once(log, fell_back, reason or "no portal row / blank title")
    return out
