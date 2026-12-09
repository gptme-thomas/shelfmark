"""The "Best" tab: AudioBook Bay, Prowlarr and Soulseek at once, ranked (fork only).

Each result keeps its own source, so tapping it queues it with that source's handler exactly as
in its own tab; per-release routing (``shelfmark.download.clients.routing``) then sends it to
AllDebrid/Decypharr, qBittorrent or slskd. Before ranking, the top public torrents are checked
against AllDebrid's cache (AudioBook Bay needs its detail page for the info hash).

Enabled with ``BEST_SOURCE_ENABLED=true``; ``BEST_CACHE_CHECK_LIMIT`` (default 8) caps how many
torrents are checked per search.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, ClassVar

from shelfmark.core.logger import setup_logger
from shelfmark.download.clients import routing
from shelfmark.download.clients.adcache import info_hash_from_magnet, normalize_hash, shared_cache
from shelfmark.release_sources import (
    ColumnAlign,
    ColumnColorHint,
    ColumnRenderType,
    ColumnSchema,
    LeadingCellConfig,
    LeadingCellType,
    Release,
    ReleaseColumnConfig,
    ReleaseSource,
    SourceActionButton,
    get_source,
    register_source,
)
from shelfmark.release_sources.best import ranking

if TYPE_CHECKING:
    from shelfmark.core.search_plan import ReleaseSearchPlan
    from shelfmark.metadata_providers import BookMetadata

logger = setup_logger(__name__)

SOURCE_NAME = "best"
SUB_SOURCES = ("audiobookbay", "prowlarr", "slskd")
SOURCE_LABELS = {"audiobookbay": "AudioBook Bay", "slskd": "Soulseek"}


def _enabled() -> bool:
    return os.environ.get("BEST_SOURCE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _cache_check_limit() -> int:
    try:
        return max(0, int(os.environ.get("BEST_CACHE_CHECK_LIMIT", "8")))
    except ValueError:
        return 8


def _info_hash(release: Release) -> str | None:
    """The info hash of a public torrent result, reading AudioBook Bay's detail page if needed."""
    extra = release.extra or {}
    known = normalize_hash(extra.get("info_hash"))
    if known:
        return known
    if release.source == "prowlarr":
        from shelfmark.release_sources.prowlarr.cache import get_release

        raw = get_release(release.source_id) or {}
        return normalize_hash(raw.get("infoHash")) or info_hash_from_magnet(
            str(raw.get("magnetUrl") or raw.get("downloadUrl") or "")
        )
    if release.source == "audiobookbay":
        from shelfmark.release_sources.audiobookbay import scraper
        from shelfmark.release_sources.audiobookbay.handler import (
            _resolve_allowed_detail_hostname,
        )

        detail_url = str(extra.get("detail_url") or release.download_url or "")
        if not detail_url:
            return None
        try:
            magnet = scraper.extract_magnet_link(detail_url, _resolve_allowed_detail_hostname())
        except Exception:  # noqa: BLE001
            logger.debug("Best: no magnet for %s", detail_url)
            return None
        return info_hash_from_magnet(magnet)
    return None


def _source_label(release: Release) -> str:
    if release.source == "slskd":
        return f"Soulseek: {release.indexer or '?'}"
    return SOURCE_LABELS.get(release.source) or release.indexer or release.source


def _route_label(candidate: ranking.Candidate) -> str:
    release = candidate.release
    if release.source == "slskd":
        availability = (release.extra or {}).get("availability") or ""
        return f"Soulseek → NAS ({availability})" if availability else "Soulseek → NAS"
    kind = routing.classify(
        source=release.source,
        indexer_id=(release.extra or {}).get("indexer_id"),
        cached=candidate.cached,
    )
    return routing.label_for(kind)


def _seeds_text(release: Release) -> str:
    if release.source == "slskd":
        speed = int((release.extra or {}).get("upload_speed") or 0)
        return f"{speed / 1_000_000:.1f} MB/s" if speed else ""
    return "" if release.seeders is None else str(release.seeders)


@register_source(SOURCE_NAME)
class BestSource(ReleaseSource):
    """AudioBook Bay + Prowlarr + Soulseek, AllDebrid-aware ranking."""

    name = SOURCE_NAME
    display_name = "Best"
    supported_content_types: ClassVar[list[str]] = ["audiobook"]

    def is_available(self) -> bool:
        if not _enabled():
            return False
        return any(self._sub_available(name) for name in SUB_SOURCES)

    @staticmethod
    def _sub_available(name: str) -> bool:
        try:
            return get_source(name).is_available()
        except Exception:  # noqa: BLE001
            return False

    def get_column_config(self) -> ReleaseColumnConfig:
        return ReleaseColumnConfig(
            columns=[
                ColumnSchema(
                    key="extra.route",
                    label="Goes to",
                    render_type=ColumnRenderType.TEXT,
                    align=ColumnAlign.LEFT,
                    width="minmax(120px, 1fr)",
                    hide_mobile=False,
                ),
                ColumnSchema(
                    key="extra.best_source",
                    label="Source",
                    render_type=ColumnRenderType.TEXT,
                    align=ColumnAlign.LEFT,
                    width="minmax(90px, 1fr)",
                    hide_mobile=True,
                ),
                ColumnSchema(
                    key="format",
                    label="Format",
                    render_type=ColumnRenderType.BADGE,
                    align=ColumnAlign.CENTER,
                    width="70px",
                    hide_mobile=False,
                    color_hint=ColumnColorHint(type="map", value="format"),
                    uppercase=True,
                    sortable=True,
                ),
                ColumnSchema(
                    key="extra.best_seeds",
                    label="Seeds",
                    render_type=ColumnRenderType.TEXT,
                    align=ColumnAlign.CENTER,
                    width="70px",
                    hide_mobile=True,
                ),
                ColumnSchema(
                    key="size",
                    label="Size",
                    render_type=ColumnRenderType.SIZE,
                    align=ColumnAlign.CENTER,
                    width="80px",
                    hide_mobile=False,
                    sortable=True,
                    sort_key="size_bytes",
                ),
            ],
            grid_template="minmax(0,2fr) minmax(120px,1fr) minmax(90px,1fr) 70px 70px 80px",
            leading_cell=LeadingCellConfig(type=LeadingCellType.NONE),
            cache_ttl_seconds=600,
            supported_filters=["format"],
            action_button=SourceActionButton(label="Search again"),
            preserve_order=True,
        )

    def _search_one(
        self, name: str, book: BookMetadata, plan: ReleaseSearchPlan, content_type: str
    ) -> list[Release]:
        if not self._sub_available(name):
            return []
        try:
            return get_source(name).search(book, plan, content_type=content_type)
        except Exception as e:  # noqa: BLE001
            logger.warning("Best: %s search failed: %s", name, e)
            return []

    def search(
        self,
        book: BookMetadata,
        plan: ReleaseSearchPlan,
        *,
        expand_search: bool = False,
        content_type: str = "ebook",
    ) -> list[Release]:
        if content_type != "audiobook":
            return []
        with ThreadPoolExecutor(max_workers=len(SUB_SOURCES), thread_name_prefix="best") as pool:
            futures = {
                name: pool.submit(self._search_one, name, book, plan, content_type)
                for name in SUB_SOURCES
            }
            found = {name: future.result() for name, future in futures.items()}

        wanted_title = book.search_title or book.title
        if plan.manual_query:
            wanted_title = plan.manual_query
        releases = [r for batch in found.values() for r in batch if ranking.keep(r, wanted_title)]
        if not releases:
            # Too strict for this query (e.g. a series name): keep everything but abridged.
            releases = [r for batch in found.values() for r in batch if not ranking.is_abridged(r)]

        private_ids = routing.private_indexer_ids()
        candidates: list[ranking.Candidate] = []
        for release in releases:
            if release.source == "slskd":
                candidates.append(ranking.Candidate(release))
                continue
            if release.protocol is not None and str(release.protocol) != "torrent":
                continue  # usenet results have no route here
            indexer_id = (release.extra or {}).get("indexer_id")
            private = release.source == "prowlarr" and ranking._int(indexer_id) in private_ids
            candidates.append(ranking.Candidate(release, private=private))

        candidates = self._check_cache(candidates)
        ranked = ranking.rank(candidates)
        out = []
        for position, candidate in enumerate(ranked):
            release = candidate.release
            release.extra = {
                **(release.extra or {}),
                "route": _route_label(candidate),
                "best_source": _source_label(release),
                "best_seeds": _seeds_text(release),
                "best_rank": position,
                "alldebrid_cached": candidate.cached,
            }
            out.append(release)
        logger.info(
            "Best: %d results (%s), %d cached on AllDebrid",
            len(out),
            ", ".join(f"{name} {len(batch)}" for name, batch in found.items()),
            sum(1 for c in ranked if c.cached),
        )
        return out

    def _check_cache(self, candidates: list[ranking.Candidate]) -> list[ranking.Candidate]:
        key = routing.alldebrid_key()
        limit = _cache_check_limit()
        if not key or not limit or not routing.decypharr_configured():
            return candidates
        public = [c for c in candidates if c.release.source != "slskd" and not c.private]
        # The ones most likely to win: best format, then most seeders (AudioBook Bay: unknown).
        public.sort(
            key=lambda c: (
                ranking.FORMAT_ORDER.get(ranking.release_format(c.release) or "", 9),
                -(c.release.seeders if c.release.seeders is not None else 5),
            )
        )
        chosen = public[:limit]
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="best-hash") as pool:
            hashes = list(pool.map(lambda c: _info_hash(c.release), chosen))
        by_release = {id(c.release): h for c, h in zip(chosen, hashes, strict=True) if h}
        answers = shared_cache(key).check(list(by_release.values())) if by_release else {}
        out = []
        for candidate in candidates:
            info_hash = by_release.get(id(candidate.release))
            if info_hash is None:
                out.append(candidate)
                continue
            extra = candidate.release.extra or {}
            extra.setdefault("info_hash", info_hash)
            candidate.release.extra = extra
            out.append(
                ranking.Candidate(
                    candidate.release, cached=answers.get(info_hash), private=candidate.private
                )
            )
        return out
