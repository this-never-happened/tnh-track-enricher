# tnh-track-enricher/tests/test_queue_supabase.py
# 126.1 D-01: the enricher's work queues come from the portal's Supabase `tracks`,
# never from the Notion Tracks DB. A fake Supabase stands in for PostgREST; the
# "is it empty" rules are pure predicates, tested directly.
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import enrich_tracks as et  # noqa: E402


class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, fake, table):
        self.fake = fake
        self.calls = [("table", table)]
        self._range = None

    def select(self, cols):
        self.calls.append(("select", cols))
        return self

    @property
    def not_(self):
        self.calls.append(("not_",))
        return self

    def is_(self, col, val):
        self.calls.append(("is_", col, val))
        return self

    def order(self, col):
        self.calls.append(("order", col))
        return self

    def limit(self, n):
        self.calls.append(("limit", n))
        self._limit = n
        return self

    def update(self, data):
        self.calls.append(("update", data))
        self._update = data
        return self

    def eq(self, col, val):
        self.calls.append(("eq", col, val))
        self._eq = (col, val)
        return self

    def range(self, a, b):
        self.calls.append(("range", a, b))
        self._range = (a, b)
        return self

    def execute(self):
        self.fake.executed.append(self.calls)
        if getattr(self, "_update", None) is not None:
            self.fake.writes.append((self._eq, self._update))
            return _Result([])
        rows = self.fake.rows
        if getattr(self, "_limit", None) is not None:
            return _Result(rows[:self._limit])
        if self._range is None:
            # PostgREST's default cap: an unpaged read stops at 1,000 rows.
            return _Result(rows[:1000])
        a, b = self._range
        return _Result(rows[a:b + 1])


class FakeSupabase:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []
        self.writes = []

    def table(self, name):
        return _Query(self, name)


def _row(i, **kw):
    r = {"notion_page_id": "%08d-0000-0000-0000-000000000000" % i, "title": f"T{i}",
         "isrc": "GBX%07d" % i, "version": None, "master_url": f"https://d/{i}.wav",
         "bpm": 120, "duration": "3:00", "key": "A minor", "active": True, "status": "published"}
    r.update(kw)
    return r


# ── pagination (Pitfall 1) ──────────────────────────────────────────────────

def test_fetch_returns_all_1800_rows():
    fake = FakeSupabase([_row(i) for i in range(1800)])
    out = et.fetch_track_rows(fake)
    assert len(out) == 1800
    ranges = [c for q in fake.executed for c in q if c[0] == "range"]
    assert ranges == [("range", 0, 999), ("range", 1000, 1999)]


def test_fetch_stops_on_an_empty_page_too():
    fake = FakeSupabase([_row(i) for i in range(2000)])
    out = et.fetch_track_rows(fake)
    assert len(out) == 2000
    assert len(fake.executed) == 3          # 1000, 1000, then the empty page


def test_fetch_queries_tracks_with_a_master_ordered():
    fake = FakeSupabase([_row(1)])
    et.fetch_track_rows(fake)
    q = fake.executed[0]
    assert ("table", "tracks") in q
    assert ("is_", "master_url", "null") in q
    assert ("order", "notion_page_id") in q


def test_fetch_without_supabase_is_empty(monkeypatch):
    monkeypatch.setattr(et, "_get_supabase", lambda: None)
    assert et.fetch_track_rows() == []


# ── empties (Pitfall 2) ─────────────────────────────────────────────────────

@pytest.mark.parametrize("v", [None, "", "   "])
def test_blank_values(v):
    assert et._blank(v) is True


@pytest.mark.parametrize("v", [0, "3:00", "x", 120])
def test_non_blank_values(v):
    assert et._blank(v) is False


def test_empty_duration_string_still_needs_enrichment():
    assert et.needs_enrichment(_row(1, duration="")) is True
    assert et.is_rename_candidate(_row(1, duration="")) is False


def test_empty_isrc_string_is_no_isrc():
    r = _row(1, isrc="", bpm=None)
    assert et.is_no_isrc_candidate(r) is True
    assert et.needs_enrichment(r) is False


def test_zero_bpm_counts_as_present():
    assert et.needs_enrichment(_row(1, bpm=0)) is False
    assert et.is_rename_candidate(_row(1, bpm=0)) is True


def test_predicates():
    assert et.needs_enrichment(_row(1, bpm=None)) is True
    assert et.needs_enrichment(_row(1)) is False
    assert et.needs_enrichment(_row(1, bpm=None, master_url="")) is False
    assert et.is_rename_candidate(_row(1)) is True
    assert et.is_rename_candidate(_row(1, isrc=None)) is False
    assert et.is_no_isrc_candidate(_row(1, isrc=None, duration=None)) is True
    assert et.is_no_isrc_candidate(_row(1, isrc=None)) is False        # done
    assert et.is_no_isrc_candidate(_row(1, isrc=None, bpm=None, master_url=None)) is False


# ── the live population ─────────────────────────────────────────────────────

def test_is_live():
    assert et.is_live(_row(1)) is True
    assert et.is_live({"notion_page_id": "x"}) is True          # missing active/status
    assert et.is_live(_row(1, active=False)) is False
    assert et.is_live(_row(1, status="draft")) is False
    assert et.is_live(_row(1, status="submitted")) is False
    assert et.is_live(_row(1, active=None, status=None)) is True


def test_fetch_drops_retired_and_onboarding_rows():
    rows = [_row(1), _row(2, active=False), _row(3, status="draft"), _row(4, status="submitted")]
    out = et.fetch_track_rows(FakeSupabase(rows))
    assert [r["title"] for r in out] == ["T1"]


def test_queues_filter_the_one_read(monkeypatch):
    rows = [_row(1), _row(2, bpm=None), _row(3, isrc="", duration=None)]
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    assert [r["title"] for r in et.query_tracks()] == ["T2"]
    assert [r["title"] for r in et.query_rename_candidates()] == ["T1"]
    assert [r["title"] for r in et.query_no_isrc_candidates()] == ["T3"]


def test_no_isrc_queue_is_capped(monkeypatch):
    rows = [_row(i, isrc=None, bpm=None) for i in range(50)]
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    monkeypatch.setattr(et, "_failed_ids", set())
    assert et.NO_ISRC_PASS_LIMIT == 20
    assert len(et.query_no_isrc_candidates()) == 20


def test_no_isrc_queue_skips_known_failures_before_the_cap(monkeypatch):
    rows = [_row(i, isrc=None, bpm=None) for i in range(25)]
    failed = {r["notion_page_id"].replace("-", "") for r in rows[:20]}
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    monkeypatch.setattr(et, "_failed_ids", failed)
    assert [r["title"] for r in et.query_no_isrc_candidates()] == [f"T{i}" for i in range(20, 25)]


# ── row -> track shape ──────────────────────────────────────────────────────

def test_extract_track_fields_from_a_row():
    t = et.extract_track_fields(_row(7, version="Extended Mix, Remix", title=" Song "))
    assert t == {"page_id": "00000007-0000-0000-0000-000000000000", "track": "Song",
                 "isrc": "GBX0000007", "bpm": 120, "duration": "3:00", "key": "A minor",
                 "master": "https://d/7.wav", "version": ["Extended Mix", "Remix"]}


def test_extract_track_fields_empty_version_and_nulls():
    t = et.extract_track_fields({"notion_page_id": "p", "title": None, "isrc": None,
                                 "version": None, "master_url": None, "bpm": None,
                                 "duration": None, "key": None})
    assert t["version"] == [] and t["track"] == "" and t["isrc"] == "" and t["master"] == ""


def test_version_first_value_reaches_the_filename():
    t = et.extract_track_fields(_row(1, version="Extended Mix, Remix", title="Song"))
    fn = et.build_proposed_filename(t["isrc"], t["track"], t["version"], "old.wav")
    assert fn == et.build_proposed_filename(t["isrc"], t["track"], ["Extended Mix"], "old.wav")


# ── poll_cycle never touches Notion ─────────────────────────────────────────

def test_poll_cycle_logs_errors_and_never_calls_notion(monkeypatch, caplog):
    rows = [_row(1, bpm=None), _row(2, isrc=None, bpm=None)]
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    monkeypatch.setattr(et, "_failed_ids", set())
    monkeypatch.setattr(et, "_key_done_ids", set())
    monkeypatch.setattr(et, "sweep_stale_tmp", lambda *a, **k: None)
    monkeypatch.setattr(et, "query_waveform_candidates", lambda *a, **k: [])
    monkeypatch.setattr(et, "query_key_candidates", lambda *a, **k: [])

    def no_notion(method):
        def _f(url, *a, **k):
            if "api.notion.com" in str(url):
                raise AssertionError(f"Notion {method} attempted: {url}")
            raise RuntimeError("network disabled in tests")
        return _f

    for m in ("post", "get", "patch"):
        monkeypatch.setattr(et.requests, m, no_notion(m))

    def boom(track):
        raise RuntimeError("decode failed")

    monkeypatch.setattr(et, "process_track", boom)
    monkeypatch.setattr(et, "download_dropbox_file", lambda url: (_ for _ in ()).throw(RuntimeError("dl")))

    with caplog.at_level("ERROR"):
        et.poll_cycle()

    assert "00000001000000000000000000000000" in et._failed_ids       # main pass failure
    assert "00000002000000000000000000000000" in et._failed_ids       # no-ISRC failure
    msgs = [r.getMessage() for r in caplog.records]
    assert any("Error processing 'T1'" in m and "decode failed" in m for m in msgs)
    assert not any("Notion" in m and "attempted" in m for m in msgs)


def test_module_has_no_notion_api():
    src = open(et.__file__, encoding="utf-8").read()
    assert "api.notion.com" not in src
    for gone in ("def write_spotify_fields", "def post_notion_comment",
                 "def query_spotify_candidates", "def process_spotify_track", "TRACKS_DB_ID"):
        assert gone not in src


# ── masters stored as a Dropbox PATH, not a link (2026-11-16 prod logs) ─────
# Onboarding submissions ("onboard-..." ids) carry master_url="/Artists/...".
# requests.get can't fetch that, so the key pass claimed, failed and released
# the same rows every 5 minutes. They must be skipped in the queue, unclaimed.

_PATH = "/Artists/Someone/Masters/song.wav"


@pytest.mark.parametrize("url,ok", [
    ("https://www.dropbox.com/s/x/a.wav?dl=0", True),
    ("HTTP://d/a.wav", True),
    ("  https://d/a.wav", True),
    (_PATH, False), ("TNH/x.wav", False), ("", False), ("   ", False), (None, False),
])
def test_is_fetchable_master(url, ok):
    assert et._is_fetchable_master(url) is ok


def _key_rows():
    return [{"notion_page_id": "onboard-%d" % i, "isrc": None, "title": f"P{i}",
             "master_url": _PATH} for i in range(3)] + \
           [{"notion_page_id": "u1", "isrc": None, "title": "U1",
             "master_url": "https://d/u1.wav?dl=0"}]


def test_key_pass_skips_path_masters_and_never_claims_them(monkeypatch, caplog):
    fake = FakeSupabase(_key_rows())
    monkeypatch.setattr(et, "_get_supabase", lambda: fake)
    monkeypatch.setattr(et, "DRY_RUN", False)
    monkeypatch.setattr(et, "_failed_ids", set())
    monkeypatch.setattr(et, "_key_done_ids", set())
    monkeypatch.setattr(et, "sweep_stale_tmp", lambda *a, **k: None)
    for q in ("query_tracks", "query_rename_candidates", "query_no_isrc_candidates",
              "query_waveform_candidates"):
        monkeypatch.setattr(et, q, lambda *a, **k: [])
    downloaded = []

    def fake_download(url):
        downloaded.append(url)
        raise RuntimeError("dl")

    monkeypatch.setattr(et, "download_dropbox_file", fake_download)

    with caplog.at_level("INFO"):
        et.poll_cycle()

    assert downloaded == ["https://d/u1.wav?dl=0"]          # URL row still processed
    claimed = {eq[1] for eq, _ in fake.writes}
    assert claimed == {"u1"}                                 # path rows never claimed
    assert not any(pid.startswith("onboard-") for pid in et._key_done_ids)
    msgs = [r.getMessage() for r in caplog.records]
    skip = [m for m in msgs if "skipped: master is a Dropbox path, not a link" in m]
    assert skip == ["Key-only: 3 tracks skipped: master is a Dropbox path, not a link"]
    assert not any("Key-only error for onboard-" in m for m in msgs)


def test_key_pass_path_rows_cannot_fill_the_cap(monkeypatch):
    rows = [{"notion_page_id": "onboard-%d" % i, "master_url": _PATH} for i in range(5)] + \
           [{"notion_page_id": "u%d" % i, "master_url": f"https://d/{i}.wav"} for i in range(5)]
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    monkeypatch.setattr(et, "_key_done_ids", set())
    out = et.query_key_candidates(limit=5)
    assert [r["notion_page_id"] for r in out] == [f"u{i}" for i in range(5)]


def test_waveform_queue_skips_path_masters(monkeypatch, caplog):
    rows = [{"isrc": "GBP1", "master_url": _PATH}, {"isrc": "GBU1", "master_url": "https://d/1.wav"}]
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    monkeypatch.setattr(et, "_failed_waveform_isrcs", set())
    with caplog.at_level("INFO"):
        out = et.query_waveform_candidates()
    assert [r["isrc"] for r in out] == ["GBU1"]
    assert any(r.getMessage() == "Waveform-only: 1 tracks skipped: master is a Dropbox path, not a link"
               for r in caplog.records)


def test_fetch_track_queues_skip_path_masters(monkeypatch, caplog):
    rows = [_row(1, bpm=None), _row(2, bpm=None, master_url=_PATH),          # main
            _row(3), _row(4, master_url=_PATH),                                # rename
            _row(5, isrc="", bpm=None), _row(6, isrc="", bpm=None, master_url=_PATH)]  # no-ISRC
    monkeypatch.setattr(et, "_get_supabase", lambda: FakeSupabase(rows))
    monkeypatch.setattr(et, "_failed_ids", set())
    with caplog.at_level("INFO"):
        assert [r["title"] for r in et.query_tracks()] == ["T1"]
        assert [r["title"] for r in et.query_rename_candidates()] == ["T3"]
        assert [r["title"] for r in et.query_no_isrc_candidates()] == ["T5"]
    msgs = [r.getMessage() for r in caplog.records]
    for name in ("Main pass", "Rename-only", "No-ISRC"):
        assert f"{name}: 1 tracks skipped: master is a Dropbox path, not a link" in msgs
