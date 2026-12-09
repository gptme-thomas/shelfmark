"""Fork: metadata fix for stream-only books in Audiobookshelf and BookOrbit."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shelfmark.download.clients import library_fix
from shelfmark.download.clients.library_fix import BookInfo, needs_fix

NAME = "The-Infinity-Machine-Demis-Hassabis-A.m4b"


def test_needs_fix():
    assert needs_fix(None, [], [NAME])
    assert needs_fix("The-Infinity-Machine-Demis-Hassabis-A", ["X"], [NAME])
    assert needs_fix("The Infinity Machine", [], [NAME])
    assert needs_fix("Untitled", ["Unknown author"], [NAME])
    assert not needs_fix("The Infinity Machine", ["Sebastian Mallaby"], [NAME])


def test_title_loses_its_subtitle():
    task = SimpleNamespace(
        title="The Infinity Machine: Demis Hassabis, DeepMind",
        author="Sebastian Mallaby",
        subtitle="Demis Hassabis, DeepMind",
        series_name=None,
        series_position=None,
        year=None,
        narrator=None,
    )
    assert BookInfo.from_task(task).title == "The Infinity Machine"


def test_book_info_from_task():
    task = SimpleNamespace(
        title="The Infinity Machine",
        author="Sebastian Mallaby",
        subtitle="Demis Hassabis",
        series_name=None,
        series_position=None,
        year="2026",
        narrator=None,
    )
    info = BookInfo.from_task(task)
    assert info.title == "The Infinity Machine"
    assert info.authors == ["Sebastian Mallaby"]
    assert info.year == "2026"


class _Response:
    def __init__(self, data):
        self._data = data
        self.content = b"x" if data is not None else b""

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeSession:
    """Answers like Audiobookshelf and BookOrbit, and records what was sent."""

    def __init__(self, *, abs_meta, bo_book):
        self.calls = []
        self.abs_meta = abs_meta
        self.bo_book = bo_book

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.calls.append((method, url.split("//", 1)[1].split("/", 1)[1], json))
        if "/api/libraries/" in url:
            item = {"id": "abs1", "path": f"/mnt/decypharr/Shelfmark/{NAME}"}
            item["media"] = {"metadata": self.abs_meta}
            return _Response({"results": [item]})
        if url.endswith("/match"):
            meta = {"title": "The Infinity Machine", "narrators": ["Vidish Athavale"]}
            return _Response({"updated": True, "libraryItem": {"media": {"metadata": meta}}})
        if "/api/items/" in url:
            return _Response({})
        if url.endswith("/books/query"):
            return _Response({"items": [{"id": 78}]})
        if url.endswith("/refresh-metadata"):
            return _Response({"title": "The Infinity Machine", "audioMetadata": {"narrators": []}})
        if "/books/78" in url and method == "GET":
            return _Response(self.bo_book)
        return _Response({})


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ABS_URL", "http://abs")
    monkeypatch.setenv("ABS_API_KEY", "k")
    monkeypatch.setenv("ABS_LIBRARY_IDS", "lib")
    monkeypatch.setenv("BOOKORBIT_URL", "http://bo:3000")
    monkeypatch.setenv("BOOKORBIT_API_KEY", "k2")
    monkeypatch.delenv("ABS_MATCH_PROVIDERS", raising=False)


def _task():
    return SimpleNamespace(
        title="The Infinity Machine",
        author="Sebastian Mallaby",
        subtitle=None,
        series_name=None,
        series_position=None,
        year="2026",
        narrator=None,
    )


def test_untitled_book_is_fixed_in_both(monkeypatch, env):
    session = _FakeSession(
        abs_meta={"title": NAME, "authorName": "", "asin": "B0FXMXT3RN"},
        bo_book={
            "id": 78,
            "folderPath": f"/mnt/decypharr/Books/{NAME}",
            "title": None,
            "authors": [],
        },
    )
    monkeypatch.setattr(library_fix, "get_session", lambda: session)
    library_fix.fix_stream_book(_task(), [NAME], timeout=5, poll=0)
    sent = [(m, p) for m, p, _ in session.calls]
    assert ("PATCH", "api/items/abs1/media") in sent
    match = next(body for m, p, body in session.calls if p.endswith("/match"))
    assert match["provider"] == "audible.uk"
    assert match["asin"] == "B0FXMXT3RN"
    assert match["overrideDetails"] is True
    patch = next(body for m, p, body in session.calls if p == "api/v1/books/78/metadata")
    assert patch == {
        "title": "The Infinity Machine",
        "authors": ["Sebastian Mallaby"],
        "publishedYear": 2026,
    }
    assert ("POST", "api/v1/books/78/refresh-metadata") in sent
    narr = [body for m, p, body in session.calls if p == "api/v1/books/78/metadata"][-1]
    assert narr == {"audioMetadata": {"narrators": ["Vidish Athavale"]}}


def test_good_tags_are_not_overwritten(monkeypatch, env):
    session = _FakeSession(
        abs_meta={"title": "Dune", "authorName": "Frank Herbert", "asin": None},
        bo_book={
            "id": 78,
            "folderPath": f"/mnt/decypharr/Books/{NAME}",
            "title": "Dune",
            "authors": ["Frank Herbert"],
        },
    )
    monkeypatch.setattr(library_fix, "get_session", lambda: session)
    library_fix.fix_stream_book(_task(), [NAME], timeout=5, poll=0)
    sent = [(m, p) for m, p, _ in session.calls]
    assert ("PATCH", "api/items/abs1/media") not in sent
    match = next(body for m, p, body in session.calls if p.endswith("/match"))
    assert match["overrideDetails"] is False
    assert not any(p.startswith("api/v1/books/78/") and m != "GET" for m, p in sent)


def test_gives_up_quietly_when_not_found(monkeypatch, env):
    session = _FakeSession(abs_meta={}, bo_book={"id": 78, "folderPath": "/other", "title": None})
    monkeypatch.setattr(session, "request", lambda *a, **k: _Response({"results": [], "items": []}))
    monkeypatch.setattr(library_fix, "get_session", lambda: session)
    library_fix.fix_stream_book(_task(), [NAME], timeout=0.01, poll=0)
