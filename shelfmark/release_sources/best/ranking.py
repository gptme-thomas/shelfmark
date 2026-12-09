"""Ranking for the combined "Best" audiobook source (fork: gptme-thomas/shelfmark).

Order, best first:

0. a public torrent AllDebrid already has (streams at once, nothing stored)
1. a private-tracker torrent (MyAnonamouse): good copies, downloads to the NAS and seeds
2. a Soulseek peer with a free upload slot and a decent speed
3. a public torrent with seeders (or unknown seeders, as on AudioBook Bay)
4. a Soulseek peer that queues or is slow
5. a public torrent nobody seeds

Within a tier: M4B before M4A before MP3 before anything else, then the higher bitrate, then
seeders or upload speed. Abridged copies, bundles and results whose title does not carry the
book's title are dropped. A longer title that holds the book's title ("Children of Dune" for
"Dune") still passes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from shelfmark.core.text_match import is_bundle_title, title_tokens_match, tokens

if TYPE_CHECKING:
    from shelfmark.release_sources import Release

TIER_CACHED = 0
TIER_PRIVATE = 1
TIER_SOULSEEK_FAST = 2
TIER_PUBLIC = 3
TIER_SOULSEEK_SLOW = 4
TIER_DEAD = 5

FAST_UPLOAD_BYTES_PER_SECOND = 300_000
FORMAT_ORDER = {"m4b": 0, "m4a": 1, "mp3": 2}
_ABRIDGED = re.compile(r"(?<!un)abridged", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    """A release with what ranking needs to know about it."""

    release: Release
    cached: bool | None = None
    private: bool = False


def release_text(release: Release) -> str:
    extra = release.extra or {}
    parts = [
        release.title,
        extra.get("title_raw"),
        extra.get("book_title"),
        extra.get("directory_name"),
    ]
    files = extra.get("files")
    if release.source == "slskd" and isinstance(files, list) and len(files) == 1:
        parts.append(str((files[0] or {}).get("filename") or ""))
    return " ".join(str(part) for part in parts if part)


def is_abridged(release: Release) -> bool:
    return bool(_ABRIDGED.search(release_text(release)))


def matches_title(release: Release, book_title: str | None) -> bool:
    if not book_title:
        return True
    haystack = set(tokens(release_text(release)))
    if release.source == "slskd":
        haystack |= set(tokens(str((release.extra or {}).get("directory") or "")))
    return title_tokens_match(book_title, haystack)


def release_format(release: Release) -> str | None:
    extra = release.extra or {}
    formats = extra.get("formats")
    if release.format:
        return str(release.format).lower()
    if isinstance(formats, list) and formats:
        return str(formats[0]).lower()
    text = release_text(release).lower()
    for fmt in FORMAT_ORDER:
        if re.search(rf"\b{fmt}\b", text):
            return fmt
    return None


def _int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return 0


def tier(candidate: Candidate) -> int:
    release = candidate.release
    extra = release.extra or {}
    if release.source == "slskd":
        fast = (
            bool(extra.get("has_free_upload_slot"))
            and _int(extra.get("upload_speed")) >= FAST_UPLOAD_BYTES_PER_SECOND
        )
        return TIER_SOULSEEK_FAST if fast else TIER_SOULSEEK_SLOW
    if candidate.private:
        return TIER_PRIVATE
    if candidate.cached:
        return TIER_CACHED
    if release.seeders is not None and release.seeders <= 0:
        return TIER_DEAD
    return TIER_PUBLIC


def sort_key(candidate: Candidate) -> tuple:
    release = candidate.release
    extra = release.extra or {}
    fmt = release_format(release)
    strength = (
        _int(extra.get("upload_speed")) if release.source == "slskd" else _int(release.seeders)
    )
    return (
        tier(candidate),
        FORMAT_ORDER.get(fmt or "", len(FORMAT_ORDER)),
        -_int(extra.get("bitrate_value")),
        -strength,
        release.title.lower(),
    )


def keep(release: Release, book_title: str | None) -> bool:
    """Drop abridged copies, bundles of several books and results for another title."""
    return (
        not is_abridged(release)
        and not is_bundle_title(release.title, book_title)
        and matches_title(release, book_title)
    )


def rank(candidates: list[Candidate]) -> list[Candidate]:
    return sorted(candidates, key=sort_key)
