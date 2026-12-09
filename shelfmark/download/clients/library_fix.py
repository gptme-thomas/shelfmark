"""Give stream-only books proper metadata in the players (fork: gptme-thomas/shelfmark).

A book that streams from Decypharr is never copied, so Shelfmark's renaming and folder layout
never touch it: the players see the torrent's own folder and tags. A file without title/artist
tags shows up as "Untitled" by "Unknown author". After the rescan this finds the new item in
Audiobookshelf and BookOrbit by its folder name and:

* when the item has no usable title or author (missing, or just the folder/file name), writes
  the book Shelfmark knows (the metadata provider's title, author, subtitle, series, year) and
  then lets the app fetch full metadata and cover, allowed to replace what is there;
* when the item already has a real title and author (good tags), only lets the app fill gaps.

Audiobookshelf: ``PATCH /api/items/{id}/media`` then ``POST /api/items/{id}/match`` with the
providers in ``ABS_MATCH_PROVIDERS`` (default ``audible.uk,audible``) and the ASIN from the file's
tags when there is one. BookOrbit: ``PATCH /api/v1/books/{id}/metadata`` then
``POST /api/v1/books/{id}/refresh-metadata`` (its provider pipeline), and the narrator from
Audiobookshelf's match when BookOrbit has none.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

import requests

from shelfmark.core.logger import setup_logger
from shelfmark.download.network import get_session

if TYPE_CHECKING:
    from shelfmark.core.models import DownloadTask

logger = setup_logger(__name__)

_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError)
_PLACEHOLDERS = {"", "untitled", "unknown", "unknown title", "unknown author"}


@dataclass
class BookInfo:
    """What Shelfmark knows about the book a task fetched."""

    title: str | None = None
    authors: list[str] = field(default_factory=list)
    subtitle: str | None = None
    series_name: str | None = None
    series_position: float | None = None
    year: str | None = None
    narrator: str | None = None

    @classmethod
    def from_task(cls, task: DownloadTask) -> BookInfo:
        authors = [
            a.strip()
            for a in re.split(r",|&| and ", task.author or "")
            if a.strip() and a.strip().lower() not in _PLACEHOLDERS
        ]
        title = (task.title or "").strip() or None
        subtitle = (task.subtitle or "").strip() or None
        if title and subtitle and title.lower().endswith(subtitle.lower()):
            # Metadata providers often give "Title: Subtitle" as the title.
            title = title[: -len(subtitle)].rstrip(" :-\u2013\u2014") or title
        if title and title.lower() in _PLACEHOLDERS:
            title = None
        return cls(
            title=title,
            authors=authors,
            subtitle=subtitle,
            series_name=(task.series_name or "").strip() or None,
            series_position=task.series_position,
            year=(str(task.year).strip() if task.year else None) or None,
            narrator=(task.narrator or "").strip() or None,
        )


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _stem(name: str) -> str:
    stem = PurePosixPath(name).name
    return re.sub(r"\.(m4b|m4a|mp3|flac|ogg|opus|aac|epub|pdf)$", "", stem, flags=re.IGNORECASE)


def needs_fix(title: str | None, authors: list[str], names: list[str]) -> bool:
    """True when an item's title or author is missing or is just the folder/file name."""
    if not title or _norm(title) in {_norm(p) for p in _PLACEHOLDERS}:
        return True
    if not [a for a in authors if _norm(a) not in {"", "unknown", "unknownauthor"}]:
        return True
    return _norm(title) in {_norm(_stem(n)) for n in names}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _year(value: str | None) -> str | None:
    match = re.search(r"\d{4}", value or "")
    return match.group(0) if match else None


# ---- Audiobookshelf ----------------------------------------------------------------------------


class ABS:
    def __init__(self, url: str, key: str, library_ids: list[str]) -> None:
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {key}"}
        self.library_ids = library_ids

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        response = get_session().request(
            method, f"{self.url}{path}", headers=self.headers, json=body, timeout=120
        )
        response.raise_for_status()
        return response.json() if response.content else None

    def find(self, names: list[str]) -> dict | None:
        wanted = {n for n in names if n}
        for library_id in self.library_ids:
            data = self._call(
                "GET", f"/api/libraries/{library_id}/items?sort=addedAt&desc=1&limit=25"
            )
            for item in (data or {}).get("results", []):
                if PurePosixPath(str(item.get("path") or "")).name in wanted:
                    return item
        return None

    def fix(self, item: dict, book: BookInfo, names: list[str]) -> str | None:
        """Fix one item; returns the narrator the match found, if any."""
        meta = (item.get("media") or {}).get("metadata") or {}
        authors = [a.strip() for a in str(meta.get("authorName") or "").split(",") if a.strip()]
        bad = needs_fix(meta.get("title"), authors, names)
        item_id = item["id"]
        if bad and book.title:
            patch: dict[str, Any] = {"title": book.title}
            if book.authors:
                patch["authors"] = [{"name": a} for a in book.authors]
            if book.subtitle:
                patch["subtitle"] = book.subtitle
            if book.series_name:
                sequence = "" if book.series_position is None else f"{book.series_position:g}"
                patch["series"] = [{"name": book.series_name, "sequence": sequence}]
            if _year(book.year):
                patch["publishedYear"] = _year(book.year)
            if book.narrator:
                patch["narrators"] = [book.narrator]
            self._call("PATCH", f"/api/items/{item_id}/media", {"metadata": patch})
            logger.info("Library fix: Audiobookshelf %s set to '%s'", item_id, book.title)
        asin = str(meta.get("asin") or "").strip() or None
        providers = [
            p.strip() for p in _env("ABS_MATCH_PROVIDERS", "audible.uk,audible").split(",")
        ]
        for provider in [p for p in providers if p]:
            body: dict[str, Any] = {
                "provider": provider,
                "title": book.title or meta.get("title"),
                "author": (book.authors or authors or [None])[0],
                "overrideDetails": bad,
                "overrideCover": bad,
            }
            if asin:
                body["asin"] = asin
            result = self._call("POST", f"/api/items/{item_id}/match", body) or {}
            matched = ((result.get("libraryItem") or {}).get("media") or {}).get("metadata") or {}
            if result.get("updated") or (asin and matched.get("asin") == asin):
                logger.info(
                    "Library fix: Audiobookshelf %s matched via %s ('%s')",
                    item_id,
                    provider,
                    matched.get("title"),
                )
                narrators = matched.get("narrators") or []
                return narrators[0] if narrators else None
        return None


# ---- BookOrbit ---------------------------------------------------------------------------------


class BookOrbit:
    def __init__(self, url: str, key: str) -> None:
        self.url = url.rstrip("/") + "/api/v1"
        self.headers = {"Authorization": f"Bearer {key}"}

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        response = get_session().request(
            method, f"{self.url}{path}", headers=self.headers, json=body, timeout=180
        )
        response.raise_for_status()
        return response.json() if response.content else None

    def find(self, names: list[str]) -> dict | None:
        wanted = {n for n in names if n}
        query = {
            "sort": [{"field": "addedAt", "dir": "desc"}],
            "pagination": {"page": 0, "size": 10},
        }
        for item in (self._call("POST", "/books/query", query) or {}).get("items", []):
            book = self._call("GET", f"/books/{item['id']}")
            if PurePosixPath(str(book.get("folderPath") or "")).name in wanted:
                return book
        return None

    def fix(self, book_row: dict, book: BookInfo, names: list[str], narrator: str | None) -> None:
        authors = [
            a if isinstance(a, str) else a.get("name", "") for a in book_row.get("authors", [])
        ]
        bad = needs_fix(book_row.get("title"), authors, names)
        book_id = book_row["id"]
        if not bad:
            return  # good tags: leave the book as BookOrbit read it
        if book.title:
            patch: dict[str, Any] = {"title": book.title}
            if book.authors:
                patch["authors"] = book.authors
            if book.subtitle:
                patch["subtitle"] = book.subtitle
            if book.series_name:
                patch["seriesName"] = book.series_name
                if book.series_position is not None:
                    patch["seriesIndex"] = book.series_position
            if _year(book.year):
                patch["publishedYear"] = int(_year(book.year) or 0)
            self._call("PATCH", f"/books/{book_id}/metadata", patch)
            logger.info("Library fix: BookOrbit %s set to '%s'", book_id, book.title)
        refreshed = self._call("POST", f"/books/{book_id}/refresh-metadata") or {}
        logger.info("Library fix: BookOrbit %s refreshed ('%s')", book_id, refreshed.get("title"))
        have = ((refreshed.get("audioMetadata") or {}).get("narrators")) or []
        narrator = book.narrator or narrator
        if not have and narrator:
            self._call(
                "PATCH", f"/books/{book_id}/metadata", {"audioMetadata": {"narrators": [narrator]}}
            )


# ---- entry point -------------------------------------------------------------------------------


def configured() -> bool:
    return bool(
        (_env("ABS_URL") and _env("ABS_API_KEY"))
        or (_env("BOOKORBIT_URL") and _env("BOOKORBIT_API_KEY"))
    )


def fix_stream_book(
    task: DownloadTask, names: list[str], *, timeout: float | None = None, poll: float = 10.0
) -> None:
    """Wait for the players to list the new book, then fix its metadata. Never raises."""
    book = BookInfo.from_task(task)
    names = [n for n in dict.fromkeys(names) if n]
    if not names:
        return
    limit = timeout if timeout is not None else float(_env("LIBRARY_FIX_TIMEOUT_SECONDS", "600"))
    abs_client = (
        ABS(
            _env("ABS_URL"),
            _env("ABS_API_KEY"),
            [i.strip() for i in _env("ABS_LIBRARY_IDS").split(",") if i.strip()],
        )
        if _env("ABS_URL") and _env("ABS_API_KEY")
        else None
    )
    bo_client = (
        BookOrbit(_env("BOOKORBIT_URL"), _env("BOOKORBIT_API_KEY"))
        if _env("BOOKORBIT_URL") and _env("BOOKORBIT_API_KEY")
        else None
    )
    deadline = time.monotonic() + limit
    narrator: str | None = None
    abs_done = abs_client is None
    bo_done = bo_client is None
    while not (abs_done and bo_done) and time.monotonic() < deadline:
        if not abs_done and abs_client is not None:
            try:
                item = abs_client.find(names)
                if item is not None:
                    narrator = abs_client.fix(item, book, names)
                    abs_done = True
            except _ERRORS as e:
                logger.warning("Library fix: Audiobookshelf failed: %s", type(e).__name__)
                abs_done = True
        if not bo_done and bo_client is not None:
            try:
                row = bo_client.find(names)
                if row is not None:
                    bo_client.fix(row, book, names, narrator)
                    bo_done = True
            except _ERRORS as e:
                logger.warning("Library fix: BookOrbit failed: %s", type(e).__name__)
                bo_done = True
        if not (abs_done and bo_done):
            time.sleep(poll)
    if not (abs_done and bo_done):
        logger.info(
            "Library fix: gave up waiting for %s (Audiobookshelf found=%s, BookOrbit found=%s)",
            names[0],
            abs_done,
            bo_done,
        )
