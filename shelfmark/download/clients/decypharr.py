"""Decypharr as a stream-only torrent client (fork: gptme-thomas/shelfmark).

Decypharr speaks the qBittorrent Web API and hands torrents to a debrid service. A finished
torrent is a set of symlinks into Decypharr's debrid mount; players read it from there (for
example through a Decypharr virtual folder), so Shelfmark must not copy it into the library.
``stream_handoff`` tells the shared handler to finish the task once Decypharr reports the
torrent complete, without touching the files.

Not registered with ``register_client``: it is never the protocol-wide torrent client, only a
per-release route chosen by ``shelfmark.download.clients.routing``.

Authentication: Decypharr accepts its own API token as the qBittorrent password (any username).
The category decides where Decypharr files the symlinks and which virtual folders show them.
"""

from __future__ import annotations

from shelfmark.download.clients._coercion import normalize_http_config_url
from shelfmark.download.clients.qbittorrent import QBittorrentClient
from shelfmark.download.network import get_ssl_verify


class DecypharrClient(QBittorrentClient):
    """qBittorrent-compatible client for Decypharr; completes by handoff, never by copy."""

    protocol = "torrent"
    name = "decypharr"
    stream_handoff = True

    def __init__(self, url: str, password: str, category: str, username: str = "shelfmark") -> None:
        from qbittorrentapi import Client

        base_url = normalize_http_config_url(url, require_string=True)
        if not base_url:
            msg = "DECYPHARR_URL is invalid"
            raise ValueError(msg)
        self._base_url = base_url
        self._api_key = ""
        self._client = Client(
            host=base_url,
            username=username,
            password=password,
            VERIFY_WEBUI_CERTIFICATE=get_ssl_verify(base_url),
            FORCE_SCHEME_FROM_HOST=base_url.lower().startswith("https://"),
        )
        self._category = category
        self._download_dir = ""
        self._separate_download_dirs = False
        self._download_dir_book = ""
        self._download_dir_audiobook = ""
        self._tags = []
        self._primary_hashes = {}

    @staticmethod
    def is_configured() -> bool:
        """Never the protocol-wide client; routing builds it directly."""
        return False

    def add_download(
        self,
        url: str,
        name: str,
        category: str | None = None,
        expected_hash: str | None = None,
        **kwargs: object,
    ) -> str:
        """Add to Decypharr in its own category; share limits mean nothing to a debrid service."""
        kwargs.pop("seeding_time_limit", None)
        kwargs.pop("ratio_limit", None)
        return super().add_download(
            url, name, category=self._category, expected_hash=expected_hash, **kwargs
        )
