import json
# tnh-track-enricher/tests/test_enrich_tracks.py
import pytest
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# --- format_duration ---

def test_format_duration_exact_minutes():
    from enrich_tracks import format_duration
    assert format_duration(360.0) == "6:00"

def test_format_duration_with_seconds():
    from enrich_tracks import format_duration
    assert format_duration(402.5) == "6:42"

def test_format_duration_no_leading_zero_on_minutes():
    from enrich_tracks import format_duration
    assert format_duration(65.0) == "1:05"

def test_format_duration_zero_minutes():
    from enrich_tracks import format_duration
    assert format_duration(45.0) == "0:45"

def test_format_duration_rounds_down():
    from enrich_tracks import format_duration
    # truncates to whole seconds, does not round up
    assert format_duration(61.9) == "1:01"

# --- _strip_isrc_hyphens ---

def test_strip_isrc_hyphens_removes_all():
    from enrich_tracks import _strip_isrc_hyphens
    assert _strip_isrc_hyphens("GB-EWA-23-03320") == "GBEWA2303320"

def test_strip_isrc_hyphens_no_hyphens():
    from enrich_tracks import _strip_isrc_hyphens
    assert _strip_isrc_hyphens("GBEWA2303320") == "GBEWA2303320"

# --- _slugify ---

def test_slugify_spaces_to_hyphens():
    from enrich_tracks import _slugify
    assert _slugify("Lane 8") == "Lane-8"

def test_slugify_strips_special_chars():
    from enrich_tracks import _slugify
    assert _slugify("RnR (Lane 8 Remix)") == "RnR-Lane-8-Remix"

def test_slugify_collapses_double_hyphens():
    from enrich_tracks import _slugify
    # "Sultan + Shepard": spaces→hyphens → "Sultan-+-Shepard"
    # strip non-alnum/hyphen → "Sultan--Shepard"
    # collapse runs → "Sultan-Shepard"
    assert _slugify("Sultan + Shepard") == "Sultan-Shepard"

def test_slugify_three_artists_joined():
    from enrich_tracks import _slugify
    combined = "Lane 8 x Sultan + Shepard x sadhappy"
    assert _slugify(combined) == "Lane-8-x-Sultan-Shepard-x-sadhappy"

def test_slugify_no_trailing_hyphens():
    from enrich_tracks import _slugify
    result = _slugify("Track Name!")
    assert not result.endswith("-")
    assert not result.startswith("-")

# --- build_proposed_filename ---

def test_build_proposed_filename_with_version():
    from enrich_tracks import build_proposed_filename
    result = build_proposed_filename(
        isrc="GB-EWA-23-03320",
        track_title="RnR (Lane 8 Remix)",
        version=["Remix"],
        original_filename="Sultan-Shepard-RnR-Lane-8-Remix-GBEWA2303320.flac",
    )
    assert result == "GBEWA2303320_RnR-Lane-8-Remix_Remix.flac"

def test_build_proposed_filename_no_version():
    from enrich_tracks import build_proposed_filename
    result = build_proposed_filename(
        isrc="GBTNHH2500001",
        track_title="Disappear",
        version=[],
        original_filename="Lane-8-Disappear.wav",
    )
    assert result == "GBTNHH2500001_Disappear.wav"

def test_build_proposed_filename_uses_first_version_only():
    from enrich_tracks import build_proposed_filename
    result = build_proposed_filename(
        isrc="GBTNHH2500001",
        track_title="Disappear",
        version=["Extended Mix", "Radio Edit"],
        original_filename="Lane-8-Disappear.wav",
    )
    assert result == "GBTNHH2500001_Disappear_Extended-Mix.wav"

def test_build_proposed_filename_preserves_extension():
    from enrich_tracks import build_proposed_filename
    result = build_proposed_filename(
        isrc="GBTNHH2500001",
        track_title="Disappear",
        version=["Extended Mix"],
        original_filename="track.aiff",
    )
    assert result.endswith(".aiff")

# --- filename_matches ---

def test_filename_matches_correct_format():
    from enrich_tracks import filename_matches
    assert filename_matches("GBEWA2303320_Sultan-Shepard_RnR_Remix.flac", "GB-EWA-23-03320") is True

def test_filename_matches_isrc_present_but_not_first():
    from enrich_tracks import filename_matches
    # ISRC appears but is not the first _ segment
    assert filename_matches("Sultan-Shepard-GBEWA2303320.flac", "GB-EWA-23-03320") is False

def test_filename_matches_no_isrc():
    from enrich_tracks import filename_matches
    assert filename_matches("Sultan-Shepard-Track.flac", "GB-EWA-23-03320") is False

def test_filename_matches_case_insensitive():
    from enrich_tracks import filename_matches
    assert filename_matches("gbewa2303320_Sultan-Shepard_Track.flac", "GB-EWA-23-03320") is True

def test_filename_matches_version_less():
    from enrich_tracks import filename_matches
    # Version-less correctly formatted file still matches
    assert filename_matches("GBTNHH2500001_Lane-8_Disappear.wav", "GBTNHH2500001") is True

# --- extract_dropbox_filename ---

def test_extract_dropbox_filename_standard_url():
    from enrich_tracks import extract_dropbox_filename
    url = "https://www.dropbox.com/scl/fi/abc123/Sultan-Shepard-Track.flac?rlkey=xyz&dl=0"
    assert extract_dropbox_filename(url) == "Sultan-Shepard-Track.flac"

def test_extract_dropbox_filename_wav():
    from enrich_tracks import extract_dropbox_filename
    url = "https://www.dropbox.com/scl/fi/abc123/Lane-8-Disappear.wav?rlkey=xyz&dl=0"
    assert extract_dropbox_filename(url) == "Lane-8-Disappear.wav"

# --- dropbox_direct_url ---

def test_dropbox_direct_url_converts_dl0_to_dl1():
    from enrich_tracks import dropbox_direct_url
    url = "https://www.dropbox.com/scl/fi/abc123/track.wav?rlkey=xyz&dl=0"
    assert dropbox_direct_url(url) == "https://www.dropbox.com/scl/fi/abc123/track.wav?rlkey=xyz&dl=1"

# --- compute_rms_envelope (Phase 58.2) ---

def test_compute_rms_envelope_shape_and_range():
    import numpy as np
    from enrich_tracks import compute_rms_envelope
    sr = 22050
    # >=24s so librosa's per-frame RMS yields >=1000 frames and np.array_split
    # populates every one of the 1000 buckets (the locked block-average assumes
    # len(rms) >= n_buckets — always true for real masters, which run minutes).
    dur = 30.0
    t = np.linspace(0, dur, int(sr * dur), endpoint=False)
    half = len(t) // 2
    quiet = 0.02 * np.sin(2 * np.pi * 220 * t[:half])
    loud = 0.9 * np.sin(2 * np.pi * 220 * t[half:])
    y = np.concatenate([quiet, loud]).astype(np.float32)

    env = compute_rms_envelope(y, sr)

    # exactly 1000 buckets, all in [0, 1]
    assert len(env) == 1000
    assert all(0.0 <= v <= 1.0 for v in env)
    # per-track normalisation → the peak reaches 1.0
    assert max(env) == 1.0
    # loudness tracked: the loud (second) half clearly outweighs the quiet (first) half
    first_half_mean = sum(env[:500]) / 500
    second_half_mean = sum(env[500:]) / 500
    assert second_half_mean > first_half_mean * 3


def test_compute_rms_envelope_empty():
    import numpy as np
    from enrich_tracks import compute_rms_envelope
    env = compute_rms_envelope(np.array([]), 22050)
    assert env == [0.0] * 1000


# --- query_waveform_candidates (waveform-only pass) ---

class _FakeQuery:
    """Minimal supabase-py chain recorder: .select().is_().not_.is_().limit().execute()"""
    def __init__(self, rows, calls):
        self._rows, self._calls = rows, calls
        self.not_ = self

    def select(self, cols):
        self._calls.append(("select", cols)); return self

    def is_(self, col, val):
        self._calls.append(("is_", col, val)); return self

    def limit(self, n):
        self._calls.append(("limit", n)); return self

    def execute(self):
        return type("R", (), {"data": self._rows})()


class _FakeSupabase:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def table(self, name):
        self.calls.append(("table", name)); return _FakeQuery(self.rows, self.calls)


def _rows(n, start=0):
    return [{"isrc": f"GBEWA26{i:05d}", "title": f"t{i}", "artist": "a",
             "master_url": "https://dropbox.com/x.wav?dl=0"} for i in range(start, start + n)]


def test_query_waveform_candidates_filters_null_waveform_and_caps_limit(monkeypatch):
    import enrich_tracks as et
    fake = _FakeSupabase(_rows(20))
    monkeypatch.setattr(et, "_get_supabase", lambda: fake)
    monkeypatch.setattr(et, "_failed_waveform_isrcs", set())

    out = et.query_waveform_candidates(limit=5)

    # returns at most `limit`, even though the query over-fetches
    assert len(out) == 5
    # the worklist is null-waveform + non-null master + non-null isrc
    assert ("is_", "waveform", "null") in fake.calls
    assert ("is_", "master_url", "null") in fake.calls
    assert ("is_", "isrc", "null") in fake.calls


def test_query_waveform_candidates_skips_known_failures(monkeypatch):
    import enrich_tracks as et
    fake = _FakeSupabase(_rows(8))
    monkeypatch.setattr(et, "_get_supabase", lambda: fake)
    # first three ISRCs previously failed to decode — they must not re-enter the queue
    monkeypatch.setattr(et, "_failed_waveform_isrcs", {"GBEWA2600000", "GBEWA2600001", "GBEWA2600002"})

    out = et.query_waveform_candidates(limit=5)

    assert [r["isrc"] for r in out] == ["GBEWA2600003", "GBEWA2600004", "GBEWA2600005",
                                        "GBEWA2600006", "GBEWA2600007"]


def test_query_waveform_candidates_no_supabase_returns_empty(monkeypatch):
    import enrich_tracks as et
    monkeypatch.setattr(et, "_get_supabase", lambda: None)
    assert et.query_waveform_candidates(limit=5) == []


def test_process_waveform_only_writes_envelope_and_cleans_up(monkeypatch, tmp_path):
    import numpy as np
    import enrich_tracks as et

    local = tmp_path / "master.wav"
    local.write_bytes(b"stub")
    written = {}

    monkeypatch.setattr(et, "download_dropbox_file", lambda url: str(local))
    monkeypatch.setattr(et.librosa, "load", lambda p, sr=None: (np.ones(22050 * 30, dtype="float32"), 22050))
    monkeypatch.setattr(et, "write_waveform", lambda isrc, env: written.update(isrc=isrc, env=env))

    et.process_waveform_only({"isrc": "GBEWA2601885", "title": "To Love Someone",
                              "master_url": "https://dropbox.com/x.wav?dl=0"})

    assert written["isrc"] == "GBEWA2601885"
    assert len(written["env"]) == 1000
    # temp master is always removed, even on the happy path
    assert not local.exists()


def test_process_waveform_only_cleans_up_on_failure(monkeypatch, tmp_path):
    import enrich_tracks as et

    local = tmp_path / "master.wav"
    local.write_bytes(b"stub")

    monkeypatch.setattr(et, "download_dropbox_file", lambda url: str(local))
    def _boom(p, sr=None):
        raise RuntimeError("undecodable master")
    monkeypatch.setattr(et.librosa, "load", _boom)

    with pytest.raises(RuntimeError):
        et.process_waveform_only({"isrc": "GBEWA2600881", "title": "x",
                                  "master_url": "https://dropbox.com/x.wav?dl=0"})

    # the caller records the ISRC as failed; the temp file must not leak
    assert not local.exists()


# --- Dropbox team path-root (fixes the silent ISRC-rename failure) ---

class _FakeResp:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._payload, self.text = status, payload or {}, text

    def json(self):
        return self._payload


def _reset_ns(monkeypatch, et):
    monkeypatch.setattr(et, "_root_namespace", None)
    monkeypatch.setattr(et, "_root_namespace_looked_up", False)


def test_path_root_discovered_and_sent(monkeypatch):
    """The header MUST carry Dropbox-API-Path-Root — without it every files/* call
    404s against the team namespace and no rename can ever happen."""
    import enrich_tracks as et
    _reset_ns(monkeypatch, et)
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", "")

    seen = {}

    def fake_post(url, headers=None, timeout=None, **kw):
        seen["url"], seen["headers"], seen["kw"] = url, headers, kw
        return _FakeResp(200, {"root_info": {"root_namespace_id": "2628699171"}})

    monkeypatch.setattr(et.requests, "post", fake_post)

    h = et._dropbox_api_headers("tok")

    assert h["Dropbox-API-Select-User"] == "dbmid:PETE"
    assert json.loads(h["Dropbox-API-Path-Root"]) == {".tag": "root", "root": "2628699171"}
    # the no-arg lookup must send NO body/Content-Type — a JSON null body 500s
    assert "json" not in seen["kw"] and "data" not in seen["kw"]
    assert "Content-Type" not in seen["headers"]


def test_path_root_lookup_cached(monkeypatch):
    import enrich_tracks as et
    _reset_ns(monkeypatch, et)
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", "")
    calls = []

    def fake_post(url, headers=None, timeout=None, **kw):
        calls.append(url)
        return _FakeResp(200, {"root_info": {"root_namespace_id": "2628699171"}})

    monkeypatch.setattr(et.requests, "post", fake_post)

    et._dropbox_api_headers("tok")
    et._dropbox_api_headers("tok")
    et._dropbox_api_headers("tok")
    assert len(calls) == 1  # looked up once per process, not per API call


def test_path_root_env_override_bare_id_is_wrapped(monkeypatch):
    import enrich_tracks as et
    _reset_ns(monkeypatch, et)
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", "999")

    def boom(*a, **k):
        raise AssertionError("must not call the API when the env var is set")

    monkeypatch.setattr(et.requests, "post", boom)

    h = et._dropbox_api_headers("tok")
    assert json.loads(h["Dropbox-API-Path-Root"]) == {".tag": "root", "root": "999"}


def test_path_root_env_override_json_passthrough(monkeypatch):
    import enrich_tracks as et
    _reset_ns(monkeypatch, et)
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    raw = '{".tag": "namespace_id", "namespace_id": "555"}'
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", raw)
    monkeypatch.setattr(et.requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))

    assert et._dropbox_api_headers("tok")["Dropbox-API-Path-Root"] == raw


def test_path_root_absent_when_lookup_fails(monkeypatch):
    """A failed lookup must degrade to the old header set, not raise."""
    import enrich_tracks as et
    _reset_ns(monkeypatch, et)
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", "")
    monkeypatch.setattr(et.requests, "post",
                        lambda *a, **k: _FakeResp(500, text="unexpected error occurred"))

    h = et._dropbox_api_headers("tok")
    assert "Dropbox-API-Path-Root" not in h
    assert h["Dropbox-API-Select-User"] == "dbmid:PETE"


def test_path_root_lookup_survives_exception(monkeypatch):
    import enrich_tracks as et
    _reset_ns(monkeypatch, et)
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", "")

    def boom(*a, **k):
        raise ConnectionError("dns")

    monkeypatch.setattr(et.requests, "post", boom)
    h = et._dropbox_api_headers("tok")
    assert "Dropbox-API-Path-Root" not in h


# --- rename_dropbox_file: case-insensitive already-correct short-circuit ---

def _rename_env(monkeypatch, et, shared_link_payload, metadata_payload=None):
    """Wire a fake Dropbox for rename_dropbox_file. Returns the list of calls made."""
    calls = []
    monkeypatch.setattr(et, "_get_dropbox_access_token", lambda: "tok")
    monkeypatch.setattr(et, "DROPBOX_MEMBER_ID", "dbmid:PETE")
    monkeypatch.setattr(et, "DROPBOX_PATH_ROOT", "2628699171")

    def fake_post(url, headers=None, json=None, timeout=None, **kw):
        calls.append((url.rsplit("/", 1)[-1], json))
        if url.endswith("get_shared_link_metadata"):
            return _FakeResp(200, shared_link_payload)
        if url.endswith("files/get_metadata"):
            return _FakeResp(200, metadata_payload or {})
        if url.endswith("move_v2"):
            return _FakeResp(409, text='{"error_summary":"to/conflict/file/"}')
        return _FakeResp(200, {})

    monkeypatch.setattr(et.requests, "post", fake_post)
    return calls


def test_rename_skips_move_when_only_case_differs(monkeypatch):
    """path_lower vs the mixed-case target is the SAME file — must not attempt a move."""
    import enrich_tracks as et
    calls = _rename_env(monkeypatch, et, {
        "name": "GBEWA2506930_Reality-Beckons.wav",
        "path_lower": "/artists & releases/rinzen/masters/gbewa2506930_reality-beckons.wav",
    })

    out = et.rename_dropbox_file("https://dropbox.com/x?dl=0",
                                 "GBEWA2506930_Reality-Beckons.wav")

    assert out.endswith("/GBEWA2506930_Reality-Beckons.wav")
    assert not any(ep == "move_v2" for ep, _ in calls), "must not move a file onto itself"


def test_rename_still_moves_when_name_genuinely_differs(monkeypatch):
    import enrich_tracks as et
    calls = _rename_env(monkeypatch, et, {
        "name": "circus act.wav",
        "path_lower": "/artists & releases/le youth/masters/circus act.wav",
    })

    et.rename_dropbox_file("https://dropbox.com/x?dl=0", "GBEWA2601620_circus-act.wav")

    moves = [j for ep, j in calls if ep == "move_v2"]
    assert len(moves) == 1
    assert moves[0]["to_path"].endswith("/GBEWA2601620_circus-act.wav")
    assert moves[0]["from_path"] == "/artists & releases/le youth/masters/circus act.wav"


# --- query_rename_candidates pagination + rename batching (deadlock fix) ---

def test_query_rename_candidates_paginates_all_pages(monkeypatch):
    """Must return the FULL enriched set — capping the scan is what deadlocked it."""
    import enrich_tracks as et
    pages = [{"id": f"p{i}"} for i in range(250)]
    calls = []

    def fake_post(url, payload):
        calls.append(payload.get("start_cursor"))
        i = len(calls) - 1
        chunk = pages[i * 100:(i + 1) * 100]
        more = (i + 1) * 100 < len(pages)
        return {"results": chunk, "has_more": more, "next_cursor": f"c{i}"}

    monkeypatch.setattr(et, "_notion_sleep_post", fake_post)

    out = et.query_rename_candidates()
    assert len(out) == 250
    assert calls == [None, "c0", "c1"]


def test_rename_pass_caps_renames_not_scan(monkeypatch):
    """All mismatches are found; only RENAME_PASS_LIMIT are actioned per cycle."""
    import enrich_tracks as et

    # 120 tracks: 100 already correct, 20 mis-named
    def page(i, correct):
        fn = "GBEWA260%04d_Title.wav" % i if correct else "junk-name-%d.wav" % i
        return {"id": f"p{i}", "_fn": fn, "_i": i}

    pages = [page(i, True) for i in range(100)] + [page(i, False) for i in range(100, 120)]

    monkeypatch.setattr(et, "query_rename_candidates", lambda: pages)
    monkeypatch.setattr(et, "query_tracks", lambda: [])
    monkeypatch.setattr(et, "query_no_isrc_candidates", lambda: [])
    monkeypatch.setattr(et, "query_waveform_candidates", lambda: [])
    monkeypatch.setattr(et, "RENAME_PASS_LIMIT", 5)
    monkeypatch.setattr(et, "DRY_RUN", False)

    monkeypatch.setattr(et, "extract_track_fields",
                        lambda p: {"master": "https://d/x/" + p["_fn"], "isrc": "GBEWA260%04d" % p["_i"],
                                   "track": "Title", "version": [], "page_id": p["id"]})
    monkeypatch.setattr(et, "extract_dropbox_filename", lambda url: url.rsplit("/", 1)[-1])
    monkeypatch.setattr(et, "build_proposed_filename",
                        lambda isrc, t, v, fn: f"{isrc}_Title.wav")

    renamed = []
    monkeypatch.setattr(et, "rename_dropbox_file", lambda url, prop: renamed.append(prop))
    monkeypatch.setattr(et, "create_dropbox_share_link", lambda p: None)

    et.poll_cycle()

    # exactly the cap was actioned, drawn from the mis-named 20 (not the correct 100)
    assert len(renamed) == 5


# ── Key pass: bounded decode + persistent claim ───────────────────────────────

import enrich_tracks as et

def _key_row():
    return {"notion_page_id": "pid-1", "isrc": "GBEWA2202026", "title": "Reminders (Continuous Mix)",
            "master_url": "https://www.dropbox.com/scl/fi/x/GBEWA2202026_Reminders_Continuous-Mix.flac?dl=0"}


def test_process_key_only_claims_before_decode_and_keeps_claim_on_decode_failure(monkeypatch, tmp_path):
    writes = []
    f = tmp_path / "m.mp4"; f.write_bytes(b"x")
    monkeypatch.setattr(et, "_key_done_ids", set())
    monkeypatch.setattr(et, "write_key", lambda pid, key: writes.append((pid, key)))
    monkeypatch.setattr(et, "download_dropbox_file", lambda url: str(f))
    def boom(path):
        assert writes == [("pid-1", "")], "row must be claimed before decoding"
        raise RuntimeError("Format not recognised")
    monkeypatch.setattr(et, "load_key_excerpt", boom)
    with pytest.raises(RuntimeError):
        et.process_key_only(_key_row())
    assert writes == [("pid-1", "")]  # claim kept: never retried
    assert "pid-1" in et._key_done_ids
    assert not f.exists()


def test_process_key_only_releases_claim_when_download_fails(monkeypatch):
    writes = []
    monkeypatch.setattr(et, "_key_done_ids", set())
    monkeypatch.setattr(et, "write_key", lambda pid, key: writes.append((pid, key)))
    def fail(url):
        raise et.requests.Timeout("slow")
    monkeypatch.setattr(et, "download_dropbox_file", fail)
    with pytest.raises(et.requests.Timeout):
        et.process_key_only(_key_row())
    assert writes == [("pid-1", ""), ("pid-1", None)]


def test_process_key_only_writes_detected_key(monkeypatch, tmp_path):
    writes = []
    f = tmp_path / "m.flac"; f.write_bytes(b"x")
    monkeypatch.setattr(et, "_key_done_ids", set())
    monkeypatch.setattr(et, "write_key", lambda pid, key: writes.append((pid, key)))
    monkeypatch.setattr(et, "download_dropbox_file", lambda url: str(f))
    monkeypatch.setattr(et, "load_key_excerpt", lambda p: ("y", 22050))
    monkeypatch.setattr(et, "estimate_key", lambda y, sr: "A minor")
    et.process_key_only(_key_row())
    assert writes == [("pid-1", ""), ("pid-1", "A minor")]


def test_load_key_excerpt_caps_duration(monkeypatch, tmp_path):
    import numpy as np, soundfile as sf
    path = tmp_path / "long.wav"
    sf.write(str(path), np.zeros(44100 * 12, dtype="float32"), 44100)
    monkeypatch.setattr(et, "KEY_EXCERPT_SECONDS", 3.0)
    y, sr = et.load_key_excerpt(str(path))
    assert sr == et.KEY_SAMPLE_RATE
    assert y.ndim == 1 and len(y) == 3 * et.KEY_SAMPLE_RATE


def test_load_key_excerpt_falls_back_to_ffmpeg_for_video_containers(tmp_path):
    import shutil, subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = tmp_path / "live.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                    "-c:a", "aac", str(path)], check=True)
    y, sr = et.load_key_excerpt(str(path))
    assert sr == et.KEY_SAMPLE_RATE and len(y) > 4 * sr
    assert not (tmp_path / "live.mp4.key-excerpt.wav").exists()


# ── oversize-master guard (2026-09-30 outage) ────────────────────────────────
# The worker died mid-download of a ~1h continuous-mix FLAC and stayed CRASHED
# for two days. /tmp on Railway is RAM-backed, so the download — not the decode
# — is what kills the container, and the master pass shares the process, so
# master_url/bpm/key froze for the WHOLE catalogue.

class _FakeResp:
    def __init__(self, chunks, length=None):
        self._chunks = chunks
        self.status_code = 200
        self.headers = {} if length is None else {"Content-Length": str(length)}
    def raise_for_status(self): pass
    def iter_content(self, chunk_size=8192): return iter(self._chunks)
    def close(self): pass


def test_oversize_is_refused_on_the_declared_length(monkeypatch, tmp_path):
    import enrich_tracks as E
    monkeypatch.setattr(E, "MAX_AUDIO_BYTES", 1000)
    monkeypatch.setattr(E.requests, "get",
                        lambda *a, **k: _FakeResp([b"x" * 100], length=5000))
    with pytest.raises(E.SourceTooLarge):
        E.download_dropbox_file("https://www.dropbox.com/scl/fi/abc/Huge-Mix.flac?dl=0")


def test_oversize_is_refused_midstream_when_no_length_header(monkeypatch):
    """Dropbox does not always send Content-Length — stop on the way up too."""
    import enrich_tracks as E
    monkeypatch.setattr(E, "MAX_AUDIO_BYTES", 1000)
    monkeypatch.setattr(E.requests, "get",
                        lambda *a, **k: _FakeResp([b"x" * 400] * 10, length=None))
    with pytest.raises(E.SourceTooLarge):
        E.download_dropbox_file("https://www.dropbox.com/scl/fi/abc/No-Length.flac?dl=0")


def test_a_normal_master_still_downloads(monkeypatch):
    import enrich_tracks as E
    monkeypatch.setattr(E, "MAX_AUDIO_BYTES", 10_000)
    monkeypatch.setattr(E.requests, "get",
                        lambda *a, **k: _FakeResp([b"x" * 100] * 3, length=300))
    path = E.download_dropbox_file("https://www.dropbox.com/scl/fi/abc/Fine.wav?dl=0")
    try:
        assert os.path.getsize(path) == 300
    finally:
        os.remove(path)


def test_sweep_removes_only_stale_tmp_audio(monkeypatch, tmp_path):
    import enrich_tracks as E, glob
    old_f = tmp_path / "old.flac"; old_f.write_bytes(b"x" * 10)
    new_f = tmp_path / "new.flac"; new_f.write_bytes(b"x" * 10)
    os.utime(old_f, (0, 0))                      # ancient
    monkeypatch.setattr(glob, "glob", lambda pat: [str(old_f), str(new_f)])
    E.sweep_stale_tmp(max_age_s=60)
    assert not old_f.exists(), "a stale leftover should be swept"
    assert new_f.exists(), "a file still in use must be left alone"


# ── no-ISRC pass: the exit condition ────────────────────────────────────────
# That pass filters on NOTION's bpm/duration, but writes land in SUPABASE, so
# Notion's stay empty forever and an ISRC-less track matched every cycle --
# re-downloading and re-analysing a master already done. These pin the
# condition that stops it, and that a master reaches the portal without an ISRC.

def test_no_isrc_needs_everything_when_portal_row_is_empty():
    from enrich_tracks import no_isrc_work_needed as nw
    # the EMPTY case: no row, or the Supabase read failed. Must do the work,
    # never skip -- skipping on an unknown state loses the master silently.
    assert nw({}) == (True, True)
    assert nw(None) == (True, True)


def test_no_isrc_writes_master_without_reanalysing_audio():
    from enrich_tracks import no_isrc_work_needed as nw
    # the live case this was written for: BPM/duration already analysed by an
    # earlier cycle, master never written because only the ISRC path wrote it
    state = {"bpm": 126, "duration": "3:56", "master_url": None}
    need_audio, need_master = nw(state)
    assert need_audio is False, "must not re-download a master already analysed"
    assert need_master is True, "the master link still has to reach the portal"


def test_no_isrc_skips_a_track_the_portal_already_has():
    from enrich_tracks import no_isrc_work_needed as nw
    state = {"bpm": 126, "duration": "3:56", "master_url": "https://dropbox/x"}
    assert nw(state) == (False, False)


def test_no_isrc_reanalyses_when_only_one_audio_field_landed():
    from enrich_tracks import no_isrc_work_needed as nw
    # a half-written row is not done; bpm alone must not pass for analysed
    assert nw(
        {"bpm": 126, "duration": None, "master_url": "u"})[0] is True
    assert nw(
        {"bpm": None, "duration": "3:56", "master_url": "u"})[0] is True
