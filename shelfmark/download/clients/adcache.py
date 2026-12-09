"""Ask AllDebrid whether it already has a torrent (fork: gptme-thomas/shelfmark).

AllDebrid removed its cache-lookup endpoint (``/v4/magnet/instant``), so the only reliable
answer is to add the magnet and read ``ready``. For a batch of info hashes:

1. Read the account's magnet list. A hash already in the account is answered from its status
   ("Ready" = cached) and is never touched: adding a hash that is already there returns the
   existing magnet, and deleting that would remove the user's own item.
2. Upload the remaining hashes in one ``magnet/upload`` call and read ``ready``.
3. Delete only the magnets this check created. AllDebrid's cache is shared, so a cached file
   stays cached after the delete; a not-ready magnet is cancelled by the delete.

Results are remembered in memory (ready: 7 days, not ready: 6 hours). The API key is never
logged.
"""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import parse_qs, urlparse

import requests

from shelfmark.core.logger import setup_logger
from shelfmark.download.network import get_session

logger = setup_logger(__name__)

API = "https://api.alldebrid.com"
AGENT = "shelfmark"
TTL_READY = 7 * 86400
TTL_NOT_READY = 6 * 3600
MAX_PER_CHECK = 10
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_BASE32 = re.compile(r"^[A-Z2-7]{32}$")


def info_hash_from_magnet(url: str | None) -> str | None:
    """The lower-case hex v1 info hash of a magnet link, or None."""
    if not url or not url.startswith("magnet:"):
        return None
    for xt in parse_qs(urlparse(url).query).get("xt", []):
        if not xt.lower().startswith("urn:btih:"):
            continue
        value = xt[9:]
        if _HEX40.match(value.lower()):
            return value.lower()
        if _BASE32.match(value.upper()):
            import base64

            return base64.b32decode(value.upper()).hex()
    return None


def normalize_hash(value: object) -> str | None:
    text = str(value or "").strip().lower()
    return text if _HEX40.match(text) else None


class AllDebridCache:
    """Cache-state lookups with an in-memory memo; safe to share between threads."""

    def __init__(self, api_key: str, session: requests.Session | None = None) -> None:
        self._key = api_key
        self._session = session or get_session()
        self._lock = threading.Lock()
        self._results: dict[str, tuple[bool, float]] = {}

    # ---- AllDebrid API -----------------------------------------------------
    def _api(self, path: str, params: list[tuple[str, str]] | None = None) -> dict:
        response = self._session.post(
            f"{API}/{path}",
            data=[("agent", AGENT), *(params or [])],
            headers={"Authorization": f"Bearer {self._key}", "User-Agent": AGENT},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") != "success":
            code = (payload.get("error") or {}).get("code", "error")
            msg = f"AllDebrid {path}: {code}"
            raise RuntimeError(msg)
        return payload.get("data") or {}

    def account_magnets(self) -> dict[str, tuple[int, bool]]:
        """hash -> (magnet id, ready) for everything in the account."""
        magnets = self._api("v4.1/magnet/status").get("magnets", [])
        if isinstance(magnets, dict):
            magnets = list(magnets.values())
        out: dict[str, tuple[int, bool]] = {}
        for magnet in magnets:
            info_hash = normalize_hash(magnet.get("hash"))
            if info_hash and magnet.get("id") is not None:
                ready = magnet.get("status") == "Ready" or magnet.get("statusCode") == 4
                out[info_hash] = (int(magnet["id"]), ready)
        return out

    def _upload(self, hashes: list[str]) -> list[dict]:
        return self._api("v4/magnet/upload", [("magnets[]", h) for h in hashes]).get("magnets", [])

    def _delete(self, magnet_id: int) -> None:
        self._api("v4/magnet/delete", [("id", str(magnet_id))])

    # ---- memo ----------------------------------------------------------------
    def known(self, info_hash: str) -> bool | None:
        with self._lock:
            entry = self._results.get(info_hash.lower())
        if entry is None:
            return None
        ready, at = entry
        ttl = TTL_READY if ready else TTL_NOT_READY
        return ready if time.time() - at < ttl else None

    def _record(self, info_hash: str, ready: bool) -> None:
        with self._lock:
            self._results[info_hash] = (ready, time.time())

    def check(self, hashes: list[str]) -> dict[str, bool]:
        """Cached state for each hash (up to MAX_PER_CHECK new ones; the rest from the memo).

        A hash AllDebrid could not be asked about is left out of the answer.
        """
        wanted = [h for h in dict.fromkeys(normalize_hash(x) for x in hashes) if h]
        out: dict[str, bool] = {}
        todo: list[str] = []
        for info_hash in wanted:
            memo = self.known(info_hash)
            if memo is not None:
                out[info_hash] = memo
            elif len(todo) < MAX_PER_CHECK:
                todo.append(info_hash)
        if not todo:
            return out

        created: list[int] = []
        try:
            account = self.account_magnets()
            existing_ids = {magnet_id for magnet_id, _ in account.values()}
            to_upload = []
            for info_hash in todo:
                if info_hash in account:
                    out[info_hash] = account[info_hash][1]
                    self._record(info_hash, account[info_hash][1])
                else:
                    to_upload.append(info_hash)
            if to_upload:
                for magnet in self._upload(to_upload):
                    info_hash = normalize_hash(magnet.get("hash"))
                    if not info_hash or magnet.get("error"):
                        continue
                    ready = bool(magnet.get("ready"))
                    out[info_hash] = ready
                    self._record(info_hash, ready)
                    magnet_id = magnet.get("id")
                    if magnet_id is not None and int(magnet_id) not in existing_ids:
                        created.append(int(magnet_id))
            logger.info(
                "AllDebrid cache check: %d hashes, %d cached, %d temporary magnets",
                len(todo),
                sum(1 for h in todo if out.get(h)),
                len(created),
            )
        except (requests.RequestException, RuntimeError, ValueError) as e:
            logger.warning("AllDebrid cache check failed: %s", type(e).__name__)
        finally:
            for magnet_id in created:
                try:
                    self._delete(magnet_id)
                except requests.RequestException, RuntimeError, ValueError:
                    logger.warning("AllDebrid: could not delete temporary magnet %s", magnet_id)
                time.sleep(0.2)
        return out


_shared: dict[str, AllDebridCache] = {}
_shared_lock = threading.Lock()


def shared_cache(api_key: str) -> AllDebridCache:
    """One memo per API key for the whole process."""
    with _shared_lock:
        cache = _shared.get(api_key)
        if cache is None:
            cache = AllDebridCache(api_key)
            _shared[api_key] = cache
        return cache
