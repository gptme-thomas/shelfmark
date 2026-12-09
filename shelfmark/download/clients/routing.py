"""Per-release torrent routing (fork: gptme-thomas/shelfmark).

Upstream Shelfmark sends every torrent to one client. With ``ROUTING_ENABLED=true`` each torrent
release picks its own route when it is grabbed:

* **Private** (Prowlarr indexer ids in ``ROUTING_PRIVATE_INDEXERS``, e.g. MyAnonamouse) →
  qBittorrent with the private tracker's seeding rule (``ROUTING_PRIVATE_SEED_MINUTES``,
  ``ROUTING_PRIVATE_RATIO``), force-started so qBittorrent's queue cannot starve its seed time.
* **Public, cached on AllDebrid** → Decypharr, which links the debrid copy; the task finishes
  without Shelfmark copying anything (stream only), then the configured players rescan.
* **Public, not cached** → qBittorrent with seeding off (ratio 0, seed time 0); once Shelfmark
  has imported the files, the torrent and its data are removed.

Soulseek, usenet and direct downloads are not torrents and keep their own handlers. With routing
off, or for anything it cannot decide, the protocol-wide client is used as upstream does.

All settings are environment variables (read at grab time), so the fork adds no settings UI:

``ROUTING_ENABLED``                 ``true`` to turn routing on
``ROUTING_PRIVATE_INDEXERS``        Prowlarr indexer ids, comma-separated (``12``)
``ROUTING_PRIVATE_SEED_MINUTES``    seed time per private torrent (default 20160 = 14 days)
``ROUTING_PRIVATE_RATIO``           ratio limit per private torrent (default none)
``ROUTING_PRIVATE_FORCE_START``     force-start private torrents (default true)
``ROUTING_PUBLIC_REMOVE_AFTER_IMPORT`` remove uncached public torrents + data after import (true)
``DECYPHARR_URL`` / ``DECYPHARR_TOKEN`` / ``DECYPHARR_CATEGORY`` (default ``shelfmark``)
``ALLDEBRID_API_KEY``               (Shelfmark's own setting) for the cache check
``ABS_URL`` / ``ABS_API_KEY`` / ``ABS_LIBRARY_IDS``             rescan Audiobookshelf
``BOOKORBIT_URL`` / ``BOOKORBIT_API_KEY`` / ``BOOKORBIT_LIBRARY_IDS`` rescan BookOrbit
``ROUTING_SCAN_DELAY_SECONDS``      wait before the rescans (default 15)
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import requests

from shelfmark.core.config import config
from shelfmark.core.logger import setup_logger
from shelfmark.download.clients.adcache import info_hash_from_magnet, normalize_hash, shared_cache
from shelfmark.download.network import get_session

if TYPE_CHECKING:
    from shelfmark.core.models import DownloadTask
    from shelfmark.download.clients import DownloadClient

logger = setup_logger(__name__)

PRIVATE = "private"
CACHED = "cached"
PUBLIC = "public"

DEFAULT_PRIVATE_SEED_MINUTES = 14 * 24 * 60  # MAM asks 72 h within 30 days; keep a wide margin


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, *, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_number(name: str, default: float | None) -> float | None:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def enabled() -> bool:
    return _env_bool("ROUTING_ENABLED", default=False)


def private_indexer_ids() -> set[int]:
    ids = set()
    for part in _env("ROUTING_PRIVATE_INDEXERS").split(","):
        part = part.strip()  # noqa: PLW2901
        if part.isdigit():
            ids.add(int(part))
    return ids


def alldebrid_key() -> str:
    value = config.get("ALLDEBRID_API_KEY", "")
    key = value.strip() if isinstance(value, str) else ""
    return key or _env("ALLDEBRID_API_KEY")


def decypharr_configured() -> bool:
    return bool(_env("DECYPHARR_URL") and _env("DECYPHARR_TOKEN"))


@dataclass(frozen=True)
class Route:
    """Where one torrent goes and how it is treated there."""

    kind: str  # PRIVATE, CACHED or PUBLIC
    client: DownloadClient
    label: str
    seeding_time_limit: int | None = None  # minutes; 0 = stop at completion
    ratio_limit: float | None = None
    force_start: bool = False
    remove_after_import: bool = False


# task_id -> route chosen for it, for the after-add and post-import hooks.
_routes: dict[str, Route] = {}
_routes_lock = threading.Lock()


def route_for(task_id: str) -> Route | None:
    with _routes_lock:
        return _routes.get(task_id)


def forget(task_id: str) -> None:
    with _routes_lock:
        _routes.pop(task_id, None)


def is_private_release(source: str, indexer_id: object) -> bool:
    if source not in {"prowlarr", "jackett"}:
        return False
    try:
        return int(str(indexer_id)) in private_indexer_ids()
    except ValueError:
        return False


def label_for(kind: str) -> str:
    if kind == CACHED:
        return "⚡ AllDebrid (stream)"
    if kind == PRIVATE:
        days = (
            _env_number("ROUTING_PRIVATE_SEED_MINUTES", DEFAULT_PRIVATE_SEED_MINUTES) or 0
        ) / 1440
        seed = f"seeds {days:g} d" if days > 0 else "seeds"
        return f"MAM → NAS ({seed})"
    return "qBittorrent → NAS (no seeding)"


def classify(*, source: str, indexer_id: object, cached: bool | None) -> str:
    """Route kind for a torrent release, without contacting any client."""
    if is_private_release(source, indexer_id):
        return PRIVATE
    if cached and decypharr_configured():
        return CACHED
    return PUBLIC


def task_info_hash(url: str, expected_hash: str | None) -> str | None:
    """The torrent's info hash from what the request carries, fetching a .torrent if needed."""
    known = normalize_hash(expected_hash) or info_hash_from_magnet(url)
    if known:
        return known
    if url.startswith(("http://", "https://")):
        from shelfmark.download.clients.torrent_utils import extract_torrent_info

        try:
            return normalize_hash(extract_torrent_info(url).info_hash)
        except Exception:  # noqa: BLE001
            logger.debug("Routing: could not read the info hash of %s", url[:60])
    return None


def _build_qbittorrent() -> DownloadClient | None:
    from shelfmark.download.clients.qbittorrent import QBittorrentClient

    try:
        return QBittorrentClient()
    except ValueError as e:
        logger.warning("Routing: qBittorrent is not configured (%s)", e)
        return None


def _build_decypharr() -> DownloadClient:
    from shelfmark.download.clients.decypharr import DecypharrClient

    return DecypharrClient(
        url=_env("DECYPHARR_URL"),
        password=_env("DECYPHARR_TOKEN"),
        category=_env("DECYPHARR_CATEGORY", "shelfmark") or "shelfmark",
    )


def choose(task: DownloadTask, url: str, expected_hash: str | None) -> Route | None:
    """Pick and remember the route for a torrent task; None leaves upstream behaviour."""
    if not enabled():
        return None
    context = task.retry_source_context if isinstance(task.retry_source_context, dict) else {}
    indexer_id = context.get("indexer_id")
    cached: bool | None = None
    if not is_private_release(task.source, indexer_id) and decypharr_configured():
        key = alldebrid_key()
        info_hash = task_info_hash(url, expected_hash)
        if key and info_hash:
            cached = shared_cache(key).check([info_hash]).get(info_hash)
    kind = classify(source=task.source, indexer_id=indexer_id, cached=cached)

    route: Route | None
    if kind == CACHED:
        route = Route(kind=kind, client=_build_decypharr(), label=label_for(kind))
    else:
        qbit = _build_qbittorrent()
        if qbit is None:
            return None
        if kind == PRIVATE:
            seed = _env_number("ROUTING_PRIVATE_SEED_MINUTES", DEFAULT_PRIVATE_SEED_MINUTES)
            ratio = _env_number("ROUTING_PRIVATE_RATIO", None)
            route = Route(
                kind=kind,
                client=qbit,
                label=label_for(kind),
                # 0 or negative: no per-torrent limit, the client's global rule applies.
                seeding_time_limit=int(seed) if seed and seed > 0 else None,
                ratio_limit=ratio if ratio and ratio > 0 else None,
                force_start=_env_bool("ROUTING_PRIVATE_FORCE_START", default=True),
            )
        else:
            route = Route(
                kind=kind,
                client=qbit,
                label=label_for(kind),
                seeding_time_limit=0,
                ratio_limit=0.0,
                remove_after_import=_env_bool("ROUTING_PUBLIC_REMOVE_AFTER_IMPORT", default=True),
            )
    logger.info("Routing %s (%s) -> %s", task.task_id, task.source, route.label)
    with _routes_lock:
        _routes[task.task_id] = route
    return route


def after_add(route: Route, download_id: str) -> None:
    """Client-side settings that the add call cannot carry."""
    if not route.force_start:
        return
    qbit = getattr(route.client, "_client", None)
    try:
        qbit.torrents_set_force_start(enable=True, torrent_hashes=download_id)  # type: ignore[union-attr]
    except Exception as e:  # noqa: BLE001
        logger.warning("Routing: could not force-start %s: %s", download_id, type(e).__name__)


def after_stream_handoff(task: DownloadTask, names: list[str] | None = None) -> None:
    """In the background, once Decypharr has linked a book: ask the players to rescan, then
    give the new item proper metadata (``library_fix``). ``names`` are the folder names the
    book has in Decypharr's virtual folders (the torrent name)."""
    from shelfmark.download.clients import library_fix

    jobs = _scan_jobs()
    fix = bool(names) and library_fix.configured()
    if not jobs and not fix:
        return
    delay = _env_number("ROUTING_SCAN_DELAY_SECONDS", 15.0) or 0.0

    def run() -> None:
        time.sleep(delay)
        for name, scan_url, headers in jobs:
            try:
                response = get_session().post(scan_url, headers=headers, timeout=20)
                logger.info("Routing: %s rescan -> HTTP %s", name, response.status_code)
            except requests.RequestException as e:
                logger.warning("Routing: %s rescan failed: %s", name, type(e).__name__)
        if fix:
            library_fix.fix_stream_book(task, names or [])

    threading.Thread(target=run, name=f"rescan-{task.task_id[:8]}", daemon=True).start()


def stream_names(client: object, download_id: str) -> list[str]:
    """The folder names a Decypharr torrent gets: its name and its content folder."""
    names: list[str] = []
    try:
        torrent, _error = client._get_torrent_info(download_id)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return names
    if torrent is None:
        return names
    values = (getattr(torrent, "name", None), getattr(torrent, "content_path", None))
    names.extend(
        value.rstrip("/").rsplit("/", 1)[-1]
        for value in values
        if isinstance(value, str) and value.strip()
    )
    return list(dict.fromkeys(names))


def _ids(name: str) -> list[str]:
    return [part.strip() for part in _env(name).split(",") if part.strip()]


def _scan_jobs() -> list[tuple[str, str, dict[str, str]]]:
    jobs = []
    abs_url, abs_key = _env("ABS_URL").rstrip("/"), _env("ABS_API_KEY")
    if abs_url and abs_key:
        jobs.extend(
            (
                "Audiobookshelf",
                f"{abs_url}/api/libraries/{library_id}/scan",
                {"Authorization": f"Bearer {abs_key}"},
            )
            for library_id in _ids("ABS_LIBRARY_IDS")
        )
    bo_url, bo_key = _env("BOOKORBIT_URL").rstrip("/"), _env("BOOKORBIT_API_KEY")
    if bo_url and bo_key:
        jobs.extend(
            (
                "BookOrbit",
                f"{bo_url}/api/v1/scanner/libraries/{library_id}/scan",
                {"Authorization": f"Bearer {bo_key}"},
            )
            for library_id in _ids("BOOKORBIT_LIBRARY_IDS")
        )
    return jobs
