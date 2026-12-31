"""Tests for the cascade — m2's source-mutation invalidation.

Headless: no live Ollama, no macOS APIs. The URL-source re-fetch is faked
(a controllable fetcher returns the "current" content); the file-source
path uses a real temp file mutated between re-checks, exercising the
genuine :class:`~suji.cascade.FileFetcher`. The end-to-end test mirrors
the demo GIF flow: capture → ask → edit source → ``stale``.
"""

from __future__ import annotations

import contextlib
import http.server
import os
import socketserver
import tempfile
import threading

import pytest

from suji.cascade import (
    Cascade,
    DocIdFetcher,
    FileFetcher,
    UrlFetcher,
    make_fetcher,
    summarize_recheck,
)
from suji.capture import CapturedText, ingest_capture
from suji.llm import RuleBasedExtractor
from suji.provenance import SourceKind, fingerprint, make_source_ref, source_diff
from suji.store import SuJiStore


# --------------------------------------------------------------------------- #
# Test doubles
# --------------------------------------------------------------------------- #
class _FakeFetcher:
    """Returns a fixed "current" content for any source (URL re-fetch stand-in)."""

    def __init__(self, content: str):
        self._content = content

    def fetch(self, source):
        return self._content


class _SequenceFetcher:
    """Returns successive contents to model an article being edited mid-test."""

    def __init__(self, contents):
        self._contents = list(contents)
        self._i = 0

    def fetch(self, source):
        if self._i >= len(self._contents):
            return self._contents[-1]
        out = self._contents[self._i]
        self._i += 1
        return out


class _FileCapturer:
    """A capturer that reads a local file's text (FILE source)."""

    def __init__(self, path: str, app_bundle: str = "com.kingsoft.writer"):
        self._path = path
        self._app = app_bundle

    def capture(self) -> CapturedText:
        with open(self._path, "r", encoding="utf-8") as fh:
            text = fh.read()
        return CapturedText(
            text=text,
            app_bundle=self._app,
            doc_url_or_id=self._path,
            doc_title=os.path.basename(self._path),
            capture_context="ax",
        )


class _RecordingFetcher:
    """Counts how many times the source was actually read."""

    def __init__(self, content: str):
        self._content = content
        self.calls = 0

    def fetch(self, source):
        self.calls += 1
        return self._content


class _UrlCapturer:
    """A capturer for a 公众号-shaped URL source.

    ``text`` is what the AX walk yields for the rendered page — a *different*
    representation of the same document than the page's HTML, which is exactly
    the situation the shipped re-check got wrong.
    """

    def __init__(self, text: str, url: str):
        self._text = text
        self._url = url

    def capture(self) -> CapturedText:
        return CapturedText(
            text=self._text,
            app_bundle="com.apple.Safari",
            doc_url_or_id=self._url,
            doc_title="Q3 财报速递",
            capture_context="ax",
        )


_ARTICLE_V1 = (
    "Q3 营收 4.2 亿，同比增长 12%。\n"
    "用户规模达到 5000 万。\n"
)
_ARTICLE_V2 = (
    "Q3 营收 4.3 亿，同比增长 15%。\n"  # number revised
    "用户规模达到 5000 万。\n"
)


# --------------------------------------------------------------------------- #
# No mutation → facts stay fresh
# --------------------------------------------------------------------------- #
def test_recheck_no_mutation_keeps_facts_fresh(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        # Seed a URL source + a fact captured from C1.
        ref = make_source_ref(
            "com.apple.Safari", "https://mp.weixin.qq.com/s/abc", "Q3 财报"
        )
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        cascade = Cascade(store, fetcher_for=lambda _s: _FakeFetcher(_ARTICLE_V1))
        result = cascade.recheck_source(source_id)

        assert not result.mutated
        assert result.stale_count == 0
        assert store.list_facts(source_id=source_id)[0].status == "fresh"
        assert store.list_stale() == []
    finally:
        store.close()


def test_recheck_no_mutation_refreshes_last_checked_at(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref(
            "com.apple.Safari", "https://mp.weixin.qq.com/s/abc", "Q3 财报"
        )
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        # Pin an obviously-old timestamp; a clean recheck must advance it
        # (v0.1.0 claimed this in a comment but never performed the update).
        with store._conn:
            store._conn.execute(
                "UPDATE sources SET last_checked_at = '2000-01-01T00:00:00+00:00' "
                "WHERE id = ?",
                (source_id,),
            )

        cascade = Cascade(store, fetcher_for=lambda _s: _FakeFetcher(_ARTICLE_V1))
        assert not cascade.recheck_source(source_id).mutated

        row = store._conn.execute(
            "SELECT last_checked_at FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        assert row["last_checked_at"] > "2000-01-01"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Missed-mutation heal: a re-capture between the edit and the recheck must
# not leave old facts fresh forever (the menu-bar loop's common path)
# --------------------------------------------------------------------------- #
def test_recheck_heals_facts_when_recapture_advanced_the_fingerprint(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref(
            "com.apple.Safari", "https://mp.weixin.qq.com/s/abc", "Q3 财报"
        )
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        # The article was edited to V2, and the capture loop re-captured V2
        # before any recheck ran — the stored fingerprint jumps to fp(V2)
        # with no cascade in between.
        store.upsert_source(ref, _ARTICLE_V2)
        store.add_fact(source_id, "Q3 营收 4.3 亿", fingerprint(_ARTICLE_V2))

        # `suji stale` re-verifies while the article sits at V2: no NEW
        # mutation is detected, but the V1-captured fact must still cascade
        # to stale — v0.1.0 left it fresh forever (early "not mutated"
        # return without sweeping mismatched facts).
        cascade = Cascade(store, fetcher_for=lambda _s: _FakeFetcher(_ARTICLE_V2))
        result = cascade.recheck_source(source_id)

        assert result.mutated is False
        assert result.stale_count == 1
        statuses = {f.text: f.status for f in store.list_facts(source_id=source_id)}
        assert statuses["Q3 营收 4.2 亿"] == "stale"
        assert statuses["Q3 营收 4.3 亿"] == "fresh"
    finally:
        store.close()


def test_recheck_heal_is_idempotent(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref(
            "com.apple.Safari", "https://mp.weixin.qq.com/s/abc", "Q3 财报"
        )
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))
        store.upsert_source(ref, _ARTICLE_V2)

        cascade = Cascade(store, fetcher_for=lambda _s: _FakeFetcher(_ARTICLE_V2))
        first = cascade.recheck_source(source_id)
        assert first.stale_count == 1

        second = cascade.recheck_source(source_id)
        assert not second.mutated
        assert second.stale_count == 0  # already stale — no double-mark
        assert len(store.list_stale()) == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# URL mutation → cascade-stale + diff
# --------------------------------------------------------------------------- #
def test_recheck_url_mutation_marks_facts_stale_with_diff(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref(
            "com.apple.Safari", "https://mp.weixin.qq.com/s/abc", "Q3 财报"
        )
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))
        store.add_fact(source_id, "用户规模 5000 万", fingerprint(_ARTICLE_V1))

        # The article was edited externally → re-fetch now yields V2.
        cascade = Cascade(store, fetcher_for=lambda _s: _FakeFetcher(_ARTICLE_V2))
        result = cascade.recheck_source(source_id)

        assert result.mutated is True
        assert result.stale_count == 2
        assert result.new_fingerprint == fingerprint(_ARTICLE_V2)
        # Both facts captured from V1 are now stale, carrying the diff.
        stales = store.list_stale()
        assert len(stales) == 2
        assert all(s.diff for s in stales)
        assert "4.2 亿" in stales[0].diff
        assert "4.3 亿" in stales[0].diff
        # The source's current fingerprint advanced to V2.
        assert store.source_fingerprint(source_id) == fingerprint(_ARTICLE_V2)
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Idempotency: a second re-check of the now-stable content adds nothing
# --------------------------------------------------------------------------- #
def test_recheck_is_idempotent_after_mutation(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref("com.apple.Safari", "https://mp.weixin.qq.com/s/x", "x")
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        seq = _SequenceFetcher([_ARTICLE_V2, _ARTICLE_V2])  # edited, then stable
        cascade = Cascade(store, fetcher_for=lambda _s: seq)

        first = cascade.recheck_source(source_id)
        assert first.mutated and first.stale_count == 1

        second = cascade.recheck_source(source_id)
        assert not second.mutated
        assert second.stale_count == 0  # already stale, no double-mark
        assert len(store.list_stale()) == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# File source: real FileFetcher reads a mutated temp file (WPS-style)
# --------------------------------------------------------------------------- #
def test_recheck_file_source_marks_stale_on_real_file_edit(tmp_path):
    path = tmp_path / "report.docx"
    path.write_text(_ARTICLE_V1, encoding="utf-8")

    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref("com.kingsoft.writer", str(path), "report")
        assert ref.source_kind is SourceKind.FILE
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        # The genuine FileFetcher re-reads the file from disk.
        cascade = Cascade(store)  # default fetcher_for → make_fetcher → FileFetcher
        # No edit yet → fresh.
        assert not cascade.recheck_source(source_id).mutated

        # Now the WPS file is edited externally.
        path.write_text(_ARTICLE_V2, encoding="utf-8")
        result = cascade.recheck_source(source_id)

        assert result.mutated is True
        assert result.stale_count == 1
        stale = store.list_stale()[0]
        assert stale.status == "stale"
        assert "4.2 亿" in stale.diff and "4.3 亿" in stale.diff
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Doc-id source (钉钉 cloud doc) → unverifiable, facts untouched
# --------------------------------------------------------------------------- #
def test_recheck_doc_id_source_is_unverifiable_and_leaves_facts_fresh(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref(
            "com.alibaba.DingTalk", "dingtalk-doc-98765432", "项目纪要"
        )
        assert ref.source_kind is SourceKind.DOC_ID
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        cascade = Cascade(store)  # DocIdFetcher for DOC_ID sources
        result = cascade.recheck_source(source_id)

        assert result.error == "unverifiable"
        assert not result.mutated
        assert store.list_facts(source_id=source_id)[0].status == "fresh"
    finally:
        store.close()


def test_make_fetcher_dispatch():
    assert make_fetcher(make_source_ref("a", "https://x.com/y", "t")).__class__.__name__ == "UrlFetcher"
    assert make_fetcher(make_source_ref("a", "/tmp/f.docx", "t")).__class__.__name__ == "FileFetcher"
    assert make_fetcher(make_source_ref("a", "doc-1", "t")).__class__.__name__ == "DocIdFetcher"


def test_doc_id_fetcher_returns_none():
    assert DocIdFetcher().fetch(make_source_ref("a", "doc-1", "t")) is None


# --------------------------------------------------------------------------- #
# recheck_all sweeps every source
# --------------------------------------------------------------------------- #
def test_recheck_all_rechecks_every_source(tmp_path):
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        s1 = store.upsert_source(
            make_source_ref("com.apple.Safari", "https://mp.weixin.qq.com/s/a", "a"),
            _ARTICLE_V1,
        )
        s2 = store.upsert_source(
            make_source_ref("com.apple.Safari", "https://mp.weixin.qq.com/s/b", "b"),
            _ARTICLE_V1,
        )
        store.add_fact(s1, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))
        store.add_fact(s2, "用户规模 5000 万", fingerprint(_ARTICLE_V1))

        cascade = Cascade(store, fetcher_for=lambda _s: _FakeFetcher(_ARTICLE_V2))
        results = cascade.recheck_all()

        assert len(results) == 2
        assert all(r.mutated for r in results)
        assert sum(r.stale_count for r in results) == 2
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# End-to-end m2 demo flow: capture → ask → edit source → stale
# --------------------------------------------------------------------------- #
def test_end_to_end_capture_ask_edit_stale(tmp_path):
    path = tmp_path / "article.wps"
    path.write_text(_ARTICLE_V1, encoding="utf-8")

    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        # 1. capture the article (m1) — file capturer + rule-based extractor
        n = ingest_capture(_FileCapturer(str(path)), RuleBasedExtractor(), store)
        assert n >= 1

        # 2. ask — provenance traces back to the file path
        hits = store.search_facts("4.2")
        assert hits and hits[0].status == "fresh"
        source = store.get_source(hits[0].source_id)
        assert source.doc_url_or_id == str(path)

        # 3. the source is edited externally
        path.write_text(_ARTICLE_V2, encoding="utf-8")

        # 4. stale — cascade re-reads the file, marks the prior fact stale
        cascade = Cascade(store)
        result = cascade.recheck_source(hits[0].source_id)
        assert result.mutated

        stales = store.list_stale()
        assert stales
        assert all("4.3 亿" in s.diff for s in stales)

        # And `ask` now reports the fact as stale (status surfaced to user).
        again = store.search_facts("4.2")[0]
        assert again.status == "stale"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# URL sources: the re-check must compare the source's own representation, not
# the captured window text (v0.3.0)
# --------------------------------------------------------------------------- #
_AX_TEXT_V1 = "Q3 财报速递\nQ3 营收 4.2 亿，同比增长 12%。"
_HTML_V1 = (
    "<html><head><title>Q3 财报速递</title></head><body>"
    "<div class='rich_media_content'><p>Q3 营收 4.2 亿，同比增长 12%。</p></div>"
    "</body></html>"
)
_HTML_V2 = _HTML_V1.replace("4.2 亿", "4.3 亿").replace("12%", "15%")


@contextlib.contextmanager
def _serving(html: str):
    """Serve one HTML page over a real local socket (UrlFetcher's target)."""
    directory = tempfile.mkdtemp(prefix="suji-serve-")
    page = os.path.join(directory, "index.html")
    with open(page, "w", encoding="utf-8") as fh:
        fh.write(html)

    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=directory, **kwargs)

        def log_message(self, *args):  # keep test output clean
            pass

    try:
        server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    except OSError as exc:  # a sandbox without sockets is not this contract
        pytest.skip(f"cannot bind a local socket: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def rewrite(new_html: str) -> None:
            with open(page, "w", encoding="utf-8") as fh:
                fh.write(new_html)

        yield f"http://127.0.0.1:{server.server_address[1]}/index.html", rewrite
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_recapture_of_an_unchanged_window_does_not_re_read_the_source(tmp_path):
    """The 5-second loop must not probe the source while the window text is stable.

    This is the gate that keeps a URL source from being fetched on every tick.
    """
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        fetcher = _RecordingFetcher(_HTML_V1)

        def inject(_ref):
            return fetcher

        cap = _UrlCapturer(_AX_TEXT_V1, "https://mp.weixin.qq.com/s/abc")
        assert ingest_capture(cap, RuleBasedExtractor(), store, fetcher_for=inject) >= 1
        assert fetcher.calls == 1

        # Same window text again (the loop's steady state): no second read.
        assert ingest_capture(cap, RuleBasedExtractor(), store, fetcher_for=inject) == 0
        assert fetcher.calls == 1
    finally:
        store.close()


def test_url_recheck_does_not_false_stale_an_unchanged_article(tmp_path):
    """The first `suji stale` of an UNEDITED 公众号 article must not stale anything.

    On v0.2.0 the captured window text was fingerprinted as the source's content,
    so the re-fetched raw HTML never matched and every fact was staled.
    """
    with _serving(_HTML_V1) as (url, _rewrite):
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            cap = _UrlCapturer(_AX_TEXT_V1, url)
            assert ingest_capture(
                cap, RuleBasedExtractor(), store, fetcher_for=lambda _ref: UrlFetcher()
            ) >= 1
            source_id = store.list_sources()[0].id

            result = Cascade(
                store, fetcher_for=lambda _ref: UrlFetcher()
            ).recheck_source(source_id)  # type: ignore[arg-type]

            assert result.error == ""
            assert result.mutated is False
            assert result.stale_count == 0
            assert {f.status for f in store.list_facts(source_id=source_id)} == {"fresh"}  # type: ignore[arg-type]
            assert store.list_stale() == []
        finally:
            store.close()


def test_url_recheck_stales_after_the_served_page_changes(tmp_path):
    """An actually edited 公众号 article must still cascade to stale."""
    with _serving(_HTML_V1) as (url, rewrite):
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            cap = _UrlCapturer(_AX_TEXT_V1, url)
            assert ingest_capture(
                cap, RuleBasedExtractor(), store, fetcher_for=lambda _ref: UrlFetcher()
            ) >= 1
            source_id = store.list_sources()[0].id

            rewrite(_HTML_V2)
            result = Cascade(
                store, fetcher_for=lambda _ref: UrlFetcher()
            ).recheck_source(source_id)  # type: ignore[arg-type]

            assert result.mutated is True
            assert result.stale_count >= 1
            stales = store.list_stale()
            assert stales
            assert all("4.3 亿" in s.diff for s in stales)
        finally:
            store.close()


def test_recapture_then_recheck_heals_through_the_capture_path(tmp_path):
    """The v0.2.0 heal must hold on the real ingest_capture path, not just on upsert.

    Sequence: capture V1 -> article edited -> the loop re-captures V2 (advancing
    the source's stored fingerprint) -> `suji stale`. No NEW mutation is detected,
    yet the facts captured from V1 must cascade to stale.
    """
    path = tmp_path / "article.txt"
    path.write_text(_ARTICLE_V1, encoding="utf-8")

    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ingest_capture(_FileCapturer(str(path)), RuleBasedExtractor(), store)
        path.write_text(_ARTICLE_V2, encoding="utf-8")
        ingest_capture(_FileCapturer(str(path)), RuleBasedExtractor(), store)

        source_id = store.list_sources()[0].id
        result = Cascade(store).recheck_source(source_id)  # type: ignore[arg-type]

        assert result.mutated is False
        assert result.stale_count == 2
        statuses = {f.text: f.status for f in store.list_facts(source_id=source_id)}  # type: ignore[arg-type]
        assert statuses["Q3 营收 4.2 亿，同比增长 12%。"] == "stale"
        assert statuses["Q3 营收 4.3 亿，同比增长 15%。"] == "fresh"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Unchanged window after a cascade: the capture gate must mean "nothing new
# to ingest", not re-mint the stale fact under the advanced source revision
# (v0.5.0)
# --------------------------------------------------------------------------- #
class _StaleWindowCapturer:
    """A capturer whose window still shows the pre-edit text.

    Models the menu-bar loop's next tick after an external edit + cascade:
    the AX window has not refreshed, so it keeps reporting V1 while the file
    on disk is already V2.
    """

    def __init__(self, path: str, text: str, app_bundle: str = "com.kingsoft.writer"):
        self._path = path
        self._text = text
        self._app = app_bundle

    def capture(self) -> CapturedText:
        return CapturedText(
            text=self._text,
            app_bundle=self._app,
            doc_url_or_id=self._path,
            doc_title=os.path.basename(self._path),
            capture_context="ax",
        )


class _FlakyExtractor:
    """Fails the first extraction, then delegates to the rule-based extractor."""

    def __init__(self):
        self.calls = 0
        self._inner = RuleBasedExtractor()

    def extract(self, text: str):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("extractor unavailable")
        return self._inner.extract(text)


def test_unchanged_window_after_url_cascade_does_not_mint_a_fresh_fact(tmp_path):
    """Re-capturing the stale window text must not undo the cascade verdict.

    After the cascade advances the source to HTML_V2, the next capture tick
    still sees the old AX_V1 window text. The unchanged-window gate must
    return 0 without inserting the pre-edit fact again under fp(HTML_V2).
    """
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        url = "https://mp.weixin.qq.com/s/abc"
        cap = _UrlCapturer(_AX_TEXT_V1, url)
        assert ingest_capture(
            cap,
            RuleBasedExtractor(),
            store,
            fetcher_for=lambda _r: _RecordingFetcher(_HTML_V1),
        ) == 1
        source_id = store.list_sources()[0].id

        result = Cascade(
            store, fetcher_for=lambda _r: _RecordingFetcher(_HTML_V2)
        ).recheck_source(source_id)  # type: ignore[arg-type]
        assert result.mutated is True
        assert result.stale_count == 1

        # Same unchanged window text; the source is now at HTML_V2.
        later = _RecordingFetcher(_HTML_V2)
        n = ingest_capture(
            cap, RuleBasedExtractor(), store, fetcher_for=lambda _r: later
        )
        assert n == 0
        assert later.calls == 0

        facts = store.list_facts(source_id=source_id)  # type: ignore[arg-type]
        assert len(facts) == 1
        assert facts[0].status == "stale"
        assert facts[0].source_fingerprint == fingerprint(_HTML_V1)
        assert all(f.status != "fresh" for f in store.search_facts("4.2"))
    finally:
        store.close()


def test_unchanged_window_after_file_cascade_does_not_mint_a_fresh_fact(tmp_path):
    """The FILE path has the same capture-gate contract as URL sources."""
    path = tmp_path / "report.txt"
    path.write_text(_ARTICLE_V1, encoding="utf-8")

    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        cap = _StaleWindowCapturer(str(path), _ARTICLE_V1)
        assert ingest_capture(cap, RuleBasedExtractor(), store) == 2
        source_id = store.list_sources()[0].id

        path.write_text(_ARTICLE_V2, encoding="utf-8")
        result = Cascade(store).recheck_source(source_id)  # type: ignore[arg-type]
        assert result.mutated is True
        assert result.stale_count == 2

        # The window buffer still holds V1; re-capturing it adds nothing.
        assert ingest_capture(cap, RuleBasedExtractor(), store) == 0
        facts = store.list_facts(source_id=source_id)  # type: ignore[arg-type]
        assert len(facts) == 2
        assert {f.status for f in facts} == {"stale"}
        assert {f.source_fingerprint for f in facts} == {fingerprint(_ARTICLE_V1)}
    finally:
        store.close()


def test_new_window_text_after_cascade_adds_a_fresh_fact_under_the_new_fingerprint(tmp_path):
    """The control: a genuinely changed window still ingests under the new revision."""
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        url = "https://mp.weixin.qq.com/s/abc"
        assert ingest_capture(
            _UrlCapturer(_AX_TEXT_V1, url),
            RuleBasedExtractor(),
            store,
            fetcher_for=lambda _r: _RecordingFetcher(_HTML_V1),
        ) == 1
        source_id = store.list_sources()[0].id

        result = Cascade(
            store, fetcher_for=lambda _r: _RecordingFetcher(_HTML_V2)
        ).recheck_source(source_id)  # type: ignore[arg-type]
        assert result.mutated is True
        assert result.stale_count == 1

        ax_v2 = _AX_TEXT_V1.replace("4.2 亿", "4.3 亿").replace("12%", "15%")
        n = ingest_capture(
            _UrlCapturer(ax_v2, url),
            RuleBasedExtractor(),
            store,
            fetcher_for=lambda _r: _RecordingFetcher(_HTML_V2),
        )
        assert n == 1

        facts = store.list_facts(source_id=source_id)  # type: ignore[arg-type]
        assert len(facts) == 2
        fresh = [f for f in facts if f.status == "fresh"]
        stale = [f for f in facts if f.status == "stale"]
        assert len(fresh) == 1 and "4.3 亿" in fresh[0].text
        assert fresh[0].source_fingerprint == fingerprint(_HTML_V2)
        assert len(stale) == 1 and "4.2 亿" in stale[0].text
    finally:
        store.close()


def test_failed_extraction_is_retried_on_the_next_unchanged_capture(tmp_path):
    """record_capture runs after extraction, so a failed extraction is retried."""
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        fetcher = _RecordingFetcher(_HTML_V1)
        inject = lambda _r: fetcher  # noqa: E731
        cap = _UrlCapturer(_AX_TEXT_V1, "https://mp.weixin.qq.com/s/abc")

        with pytest.raises(RuntimeError):
            ingest_capture(cap, _FlakyExtractor(), store, fetcher_for=inject)

        source_id = store.list_sources()[0].id
        assert store.source_capture_fingerprint(source_id) == ""  # type: ignore[arg-type]
        assert store.list_facts(source_id=source_id) == []  # type: ignore[arg-type]
        assert fetcher.calls == 1

        # The next tick sees the same window text; because the capture gate
        # did not advance, extraction is retried and the facts are stored.
        assert ingest_capture(cap, RuleBasedExtractor(), store, fetcher_for=inject) == 1
        assert fetcher.calls == 2
        assert len(store.list_facts(source_id=source_id)) == 1  # type: ignore[arg-type]
        assert store.source_capture_fingerprint(source_id) == fingerprint(_AX_TEXT_V1)  # type: ignore[arg-type]
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Error paths on the fingerprint comparison: a read that yields nothing must
# never be mistaken for source content (v0.4.0)
# --------------------------------------------------------------------------- #
class _Unreachable:
    """A fetcher for a source that cannot be read right now (offline)."""

    def fetch(self, source):
        return None


def test_capture_while_the_source_is_unreadable_keeps_the_known_revision(tmp_path):
    """An offline capture must not stamp the window text over the source revision.

    The window text is the *other* representation the re-check compares
    against, so recording it as the source's content made the next successful
    re-check of an unchanged page report the whole document as rewritten.
    """
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        url = "https://mp.weixin.qq.com/s/abc"
        # The page is readable: the source records the fetched HTML, not AX text.
        assert ingest_capture(
            _UrlCapturer(_AX_TEXT_V1, url), RuleBasedExtractor(), store,
            fetcher_for=lambda _r: _RecordingFetcher(_HTML_V1),
        ) >= 1
        source_id = store.list_sources()[0].id

        # The loop captures a different window text while the network is down.
        ingest_capture(
            _UrlCapturer(_AX_TEXT_V1 + "\nQ3 财报速递（续）", url),
            RuleBasedExtractor(), store,
            fetcher_for=lambda _r: _Unreachable(),
        )
        assert store.source_last_content(source_id) == _HTML_V1  # type: ignore[arg-type]

        # The page never changed, so the re-check must stay clean.
        result = Cascade(
            store, fetcher_for=lambda _r: _RecordingFetcher(_HTML_V1)
        ).recheck_source(source_id)  # type: ignore[arg-type]
        assert result.mutated is False
        assert result.stale_count == 0
    finally:
        store.close()


def test_blank_reread_is_unverifiable_and_keeps_the_revision(tmp_path):
    """A 0-byte read is a failed read, not a mutation to empty.

    An editor's truncate-then-write save exposes an empty file for a moment and
    the watchdog fires inside that window; treating it as content stamped the
    source empty, staled every fact and destroyed the revision the diff is
    built from.
    """
    path = tmp_path / "report.txt"
    path.write_text(_ARTICLE_V1, encoding="utf-8")

    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ingest_capture(_FileCapturer(str(path)), RuleBasedExtractor(), store)
        source_id = store.list_sources()[0].id

        path.write_text("", encoding="utf-8")
        result = Cascade(store).recheck_source(source_id)  # type: ignore[arg-type]

        assert result.error == "unverifiable"
        assert result.mutated is False
        assert result.stale_count == 0
        assert store.source_last_content(source_id) == _ARTICLE_V1  # type: ignore[arg-type]
        assert {
            f.status for f in store.list_facts(source_id=source_id)  # type: ignore[arg-type]
        } == {"fresh"}

        # The revision survived, so restoring the same content is no mutation.
        path.write_text(_ARTICLE_V1, encoding="utf-8")
        assert not Cascade(store).recheck_source(source_id).mutated  # type: ignore[arg-type]
    finally:
        store.close()


def test_summarize_recheck_classifies_what_was_read(tmp_path):
    """One definition of "verified", shared by every reporter."""
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        store.upsert_source(make_source_ref("a", "https://x.com/a", "a"), _ARTICLE_V1)
        store.upsert_source(
            make_source_ref("b", "dingtalk-doc-1", "b"), _ARTICLE_V1
        )

        def fetcher_for(source):
            return _FakeFetcher(_ARTICLE_V2) if source.source_kind is SourceKind.URL else DocIdFetcher()

        summary = summarize_recheck(Cascade(store, fetcher_for=fetcher_for).recheck_all())

        assert summary.sources == 2
        assert summary.verified == 1
        assert summary.unverifiable == 1
        assert summary.mutated == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# URL responses decode with their declared charset (v0.5.0)
# --------------------------------------------------------------------------- #
_GBK_V1 = "Q3 的营收 4.2 亿"
_GBK_V2 = "Q3 是营收 4.2 亿"
_GBK_HTML_V1 = f"<html><body><p>{_GBK_V1}</p></body></html>"
_GBK_HTML_V2 = f"<html><body><p>{_GBK_V2}</p></body></html>"


@contextlib.contextmanager
def _serving_raw(content_type: str):
    """Serve mutable raw bytes with an explicit Content-Type (charset tests)."""
    state = {"body": b"", "content_type": content_type}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = state["body"]
            self.send_response(200)
            self.send_header("Content-Type", state["content_type"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    except OSError as exc:
        pytest.skip(f"cannot bind a local socket: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/article.html", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_gbk_page_decodes_with_its_declared_charset_and_detects_a_real_edit(tmp_path):
    """A same-byte-length GBK edit must move the fingerprint and print real text."""
    with _serving_raw("text/html; charset=gbk") as (url, state):
        state["body"] = _GBK_HTML_V1.encode("gbk")
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            assert ingest_capture(
                _UrlCapturer(_GBK_V1, url), RuleBasedExtractor(), store,
                fetcher_for=lambda _r: UrlFetcher(),
            ) >= 1
            source_id = store.list_sources()[0].id
            cascade = Cascade(store, fetcher_for=lambda _r: UrlFetcher())

            # Control: an unchanged GBK page is not a mutation.
            unchanged = cascade.recheck_source(source_id)
            assert unchanged.mutated is False
            assert unchanged.stale_count == 0

            # "的" → "是": the same GBK byte length, a visible edit.
            state["body"] = _GBK_HTML_V2.encode("gbk")
            edited = cascade.recheck_source(source_id)
            assert edited.mutated is True
            assert edited.stale_count == 1

            stored = store.source_last_content(source_id)
            assert _GBK_V2 in stored
            assert "\ufffd" not in stored
            stale = store.list_stale()[0]
            assert stale.status == "stale"
            assert _GBK_V2 in stale.diff
            assert "\ufffd" not in stale.diff
        finally:
            store.close()


def test_the_same_page_served_as_utf8_is_not_a_mutation(tmp_path):
    """Decoding by the declared charset makes an encoding change invisible."""
    with _serving_raw("text/html; charset=gbk") as (url, state):
        state["body"] = _GBK_HTML_V1.encode("gbk")
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            ingest_capture(
                _UrlCapturer(_GBK_V1, url), RuleBasedExtractor(), store,
                fetcher_for=lambda _r: UrlFetcher(),
            )
            source_id = store.list_sources()[0].id

            state["content_type"] = "text/html; charset=utf-8"
            state["body"] = _GBK_HTML_V1.encode("utf-8")
            result = Cascade(
                store, fetcher_for=lambda _r: UrlFetcher()
            ).recheck_source(source_id)
            assert result.mutated is False
            assert result.stale_count == 0
        finally:
            store.close()


def test_gbk_page_ascii_edit_changes_the_fingerprint(tmp_path):
    """A plain ASCII edit to a GBK page still cascades to stale."""
    with _serving_raw("text/html; charset=gbk") as (url, state):
        state["body"] = _GBK_HTML_V1.encode("gbk")
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            ingest_capture(
                _UrlCapturer(_GBK_V1, url), RuleBasedExtractor(), store,
                fetcher_for=lambda _r: UrlFetcher(),
            )
            source_id = store.list_sources()[0].id

            state["body"] = _GBK_HTML_V1.replace("4.2", "4.3").encode("gbk")
            result = Cascade(
                store, fetcher_for=lambda _r: UrlFetcher()
            ).recheck_source(source_id)
            assert result.mutated is True
            assert result.stale_count == 1
            assert "4.3 亿" in store.list_stale()[0].diff
        finally:
            store.close()


def test_a_body_that_cannot_be_decoded_is_unverifiable(tmp_path):
    """Bytes that do not decode under the declared charset are a failed read."""
    with _serving_raw("text/html; charset=utf-8") as (url, state):
        state["body"] = _GBK_HTML_V1.encode("utf-8")
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            ingest_capture(
                _UrlCapturer(_GBK_V1, url), RuleBasedExtractor(), store,
                fetcher_for=lambda _r: UrlFetcher(),
            )
            source_id = store.list_sources()[0].id

            state["body"] = b"\xff\xfe\xfa"  # invalid UTF-8
            source = store.get_source(source_id)
            assert source is not None and UrlFetcher().fetch(source) is None
            result = Cascade(
                store, fetcher_for=lambda _r: UrlFetcher()
            ).recheck_source(source_id)
            assert result.error == "unverifiable"
            assert result.mutated is False
            assert {
                f.status for f in store.list_facts(source_id=source_id)  # type: ignore[arg-type]
            } == {"fresh"}
        finally:
            store.close()


# --------------------------------------------------------------------------- #
# ~/... file keys expand at the file-access boundary (v0.5.0)
# --------------------------------------------------------------------------- #
def test_tilde_file_source_rechecks_and_stales_like_the_absolute_path(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    (home / "suji-probe").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    path = home / "suji-probe" / "notes.txt"
    path.write_text(_ARTICLE_V1, encoding="utf-8")

    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        ref = make_source_ref("com.kingsoft.writer", "~/suji-probe/notes.txt", "notes")
        assert ref.source_kind is SourceKind.FILE
        source_id = store.upsert_source(ref, _ARTICLE_V1)
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        path.write_text(_ARTICLE_V2, encoding="utf-8")
        result = Cascade(store).recheck_source(source_id)

        assert result.error == ""
        assert result.mutated is True
        assert result.stale_count == 1
        stale = store.list_stale()[0]
        assert stale.status == "stale"
        assert "4.2 亿" in stale.diff and "4.3 亿" in stale.diff
    finally:
        store.close()


def test_missing_tilde_file_source_is_unverifiable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = SuJiStore(str(tmp_path / "suji.db"))
    try:
        source_id = store.upsert_source(
            make_source_ref("com.kingsoft.writer", "~/suji-probe/missing.txt", "notes"),
            _ARTICLE_V1,
        )
        store.add_fact(source_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))

        result = Cascade(store).recheck_source(source_id)
        assert result.error == "unverifiable"
        assert result.mutated is False
        assert store.list_facts(source_id=source_id)[0].status == "fresh"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Transport failures are per-source unverifiable (v0.5.0)
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def _serving_truncated():
    """Announce a 100-byte body, send 6 bytes and close (IncompleteRead)."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"Q3 4.2")
            self.close_connection = True

        def log_message(self, *args):
            pass

    try:
        server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    except OSError as exc:
        pytest.skip(f"cannot bind a local socket: {exc}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/page.html"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_truncated_response_is_unverifiable_and_later_sources_are_still_rechecked(
    tmp_path,
):
    path = tmp_path / "article.txt"
    path.write_text(_ARTICLE_V1, encoding="utf-8")
    with _serving_truncated() as url:
        store = SuJiStore(str(tmp_path / "suji.db"))
        try:
            url_id = store.upsert_source(
                make_source_ref("com.apple.Safari", url, "page"), _HTML_V1
            )
            store.add_fact(url_id, "Q3 营收 4.2 亿", fingerprint(_HTML_V1))
            file_id = store.upsert_source(
                make_source_ref("com.kingsoft.writer", str(path), "file"), _ARTICLE_V1
            )
            store.add_fact(file_id, "Q3 营收 4.2 亿", fingerprint(_ARTICLE_V1))
            path.write_text(_ARTICLE_V2, encoding="utf-8")

            source = store.get_source(url_id)
            assert source is not None and UrlFetcher().fetch(source) is None

            results = Cascade(store).recheck_all()

            assert len(results) == 2
            by_id = {r.source_id: r for r in results}
            assert by_id[url_id].error == "unverifiable"
            assert by_id[url_id].mutated is False
            assert by_id[file_id].mutated is True
            assert by_id[file_id].stale_count == 1
            assert store.list_facts(source_id=file_id)[0].status == "stale"
        finally:
            store.close()
