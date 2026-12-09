"""Fork: per-release torrent routing and the AllDebrid cache check."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shelfmark.download.clients import adcache, routing


@pytest.fixture(autouse=True)
def _routing_env(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith(("ROUTING_", "DECYPHARR_", "ABS_", "BOOKORBIT_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ROUTING_ENABLED", "true")
    monkeypatch.setenv("ROUTING_PRIVATE_INDEXERS", "12, 99")
    monkeypatch.setenv("DECYPHARR_URL", "http://decypharr:8282")
    monkeypatch.setenv("DECYPHARR_TOKEN", "token")
    monkeypatch.setattr(routing, "alldebrid_key", lambda: "ad-key")
    routing._routes.clear()


HASH = "0123456789abcdef0123456789abcdef01234567"
MAGNET = f"magnet:?xt=urn:btih:{HASH.upper()}&dn=Book"


def _task(source="audiobookbay", indexer_id=None, task_id="t1"):
    context = {"indexer_id": indexer_id} if indexer_id is not None else {}
    return SimpleNamespace(task_id=task_id, source=source, retry_source_context=context)


class _FakeCache:
    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    def check(self, hashes):
        self.asked.extend(hashes)
        return dict.fromkeys(hashes, self.answer) if self.answer is not None else {}


@pytest.fixture
def fake_clients(monkeypatch):
    qbit = SimpleNamespace(name="qbittorrent", _client=SimpleNamespace(calls=[]))
    deci = SimpleNamespace(name="decypharr", stream_handoff=True)
    monkeypatch.setattr(routing, "_build_qbittorrent", lambda: qbit)
    monkeypatch.setattr(routing, "_build_decypharr", lambda: deci)
    return qbit, deci


def _use_cache(monkeypatch, answer):
    cache = _FakeCache(answer)
    monkeypatch.setattr(routing, "shared_cache", lambda key: cache)
    return cache


def test_magnet_hash_hex_and_base32():
    assert adcache.info_hash_from_magnet(MAGNET) == HASH
    b32 = "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH"
    assert adcache.info_hash_from_magnet(b32) == "0123456789abcdef0123456789abcdef01234567"
    assert adcache.info_hash_from_magnet("https://x/y.torrent") is None


def test_disabled_routing_leaves_upstream(monkeypatch, fake_clients):
    monkeypatch.setenv("ROUTING_ENABLED", "false")
    assert routing.choose(_task(), MAGNET, None) is None


def test_mam_goes_to_qbittorrent_with_seed_rule(monkeypatch, fake_clients):
    cache = _use_cache(monkeypatch, True)
    route = routing.choose(_task("prowlarr", indexer_id=12), "https://prowlarr/dl", HASH)
    assert route.kind == routing.PRIVATE
    assert route.client is fake_clients[0]
    assert route.seeding_time_limit == 14 * 24 * 60
    assert route.ratio_limit is None
    assert route.force_start
    assert not route.remove_after_import
    assert cache.asked == []  # private torrents never touch AllDebrid
    assert "MAM" in route.label


def test_private_seed_time_is_configurable(monkeypatch, fake_clients):
    monkeypatch.setenv("ROUTING_PRIVATE_SEED_MINUTES", "0")
    monkeypatch.setenv("ROUTING_PRIVATE_RATIO", "2")
    route = routing.choose(_task("prowlarr", indexer_id="12"), MAGNET, None)
    assert route.seeding_time_limit is None
    assert route.ratio_limit == 2.0


def test_cached_public_goes_to_decypharr(monkeypatch, fake_clients):
    cache = _use_cache(monkeypatch, True)
    route = routing.choose(_task("audiobookbay"), MAGNET, None)
    assert route.kind == routing.CACHED
    assert route.client is fake_clients[1]
    assert cache.asked == [HASH]
    assert routing.route_for("t1") is route


def test_uncached_public_does_not_seed(monkeypatch, fake_clients):
    _use_cache(monkeypatch, False)
    route = routing.choose(_task("prowlarr", indexer_id=1), MAGNET, None)
    assert route.kind == routing.PUBLIC
    assert route.client is fake_clients[0]
    assert route.seeding_time_limit == 0
    assert route.ratio_limit == 0.0
    assert route.remove_after_import


def test_unknown_cache_state_is_public(monkeypatch, fake_clients):
    _use_cache(monkeypatch, None)
    assert routing.choose(_task(), MAGNET, None).kind == routing.PUBLIC


def test_without_decypharr_nothing_is_checked(monkeypatch, fake_clients):
    monkeypatch.delenv("DECYPHARR_TOKEN")
    cache = _use_cache(monkeypatch, True)
    assert routing.choose(_task(), MAGNET, None).kind == routing.PUBLIC
    assert cache.asked == []


def test_force_start_after_add(fake_clients):
    calls = []
    client = SimpleNamespace(
        _client=SimpleNamespace(torrents_set_force_start=lambda **kw: calls.append(kw))
    )
    route = routing.Route(kind=routing.PRIVATE, client=client, label="x", force_start=True)
    routing.after_add(route, HASH)
    assert calls == [{"enable": True, "torrent_hashes": HASH}]


def test_scan_jobs_need_url_key_and_ids(monkeypatch):
    assert routing._scan_jobs() == []
    monkeypatch.setenv("ABS_URL", "http://abs:80/")
    monkeypatch.setenv("ABS_API_KEY", "k")
    monkeypatch.setenv("ABS_LIBRARY_IDS", "lib1")
    monkeypatch.setenv("BOOKORBIT_URL", "http://bo:3000")
    monkeypatch.setenv("BOOKORBIT_API_KEY", "k2")
    monkeypatch.setenv("BOOKORBIT_LIBRARY_IDS", "1,2")
    urls = [url for _, url, _ in routing._scan_jobs()]
    assert urls == [
        "http://abs:80/api/libraries/lib1/scan",
        "http://bo:3000/api/v1/scanner/libraries/1/scan",
        "http://bo:3000/api/v1/scanner/libraries/2/scan",
    ]


class _FakeAD(adcache.AllDebridCache):
    def __init__(self, account, ready):
        super().__init__("k", session=object())
        self.account = account
        self.ready = ready
        self.deleted = []
        self.uploaded = []

    def account_magnets(self):
        return self.account

    def _upload(self, hashes):
        self.uploaded.extend(hashes)
        return [
            {"hash": h, "id": 100 + i, "ready": self.ready.get(h, False)}
            for i, h in enumerate(hashes)
        ]

    def _delete(self, magnet_id):
        self.deleted.append(magnet_id)


def test_cache_check_never_deletes_account_magnets(monkeypatch):
    monkeypatch.setattr(adcache.time, "sleep", lambda s: None)
    other = "f" * 40
    ad = _FakeAD(account={HASH: (7, True)}, ready={other: True})
    out = ad.check([HASH, other.upper(), "not-a-hash"])
    assert out == {HASH: True, other: True}
    assert ad.uploaded == [other]
    assert ad.deleted == [100]
    # memoised: no second upload
    assert ad.check([other]) == {other: True}
    assert ad.uploaded == [other]


# --- the shared handler with routing ---------------------------------------------------


def _run_prowlarr(route, *, existing=None):
    from threading import Event
    from unittest.mock import MagicMock, patch

    from shelfmark.core.models import DownloadTask
    from shelfmark.download.clients import DownloadState, DownloadStatus
    from shelfmark.release_sources import HandoffResult
    from shelfmark.release_sources.prowlarr.handler import ProwlarrHandler

    done = DownloadStatus(
        progress=100, state=DownloadState.COMPLETE, message=None, complete=True, file_path=None
    )
    client = route.client
    client.find_existing.return_value = ("dl", done) if existing else None
    client.add_download.return_value = "dl"
    client.get_status.return_value = done
    default_client = MagicMock()
    release = {"protocol": "torrent", "magnetUrl": MAGNET, "indexerId": 1}
    task = DownloadTask(task_id="t9", source="prowlarr", title="Book")
    with (
        patch("shelfmark.release_sources.prowlarr.handler.get_release", return_value=release),
        patch("shelfmark.release_sources.prowlarr.handler.get_client", return_value=default_client),
        patch("shelfmark.release_sources.prowlarr.handler.POLL_INTERVAL", 0.01),
        patch.object(routing, "choose", return_value=route),
        patch.object(routing, "after_stream_handoff") as scans,
    ):
        result = ProwlarrHandler().download(
            task=task,
            cancel_flag=Event(),
            progress_callback=lambda _p: None,
            status_callback=lambda *_a: None,
        )
    return result, client, default_client, scans, HandoffResult


def test_cached_route_hands_off_without_copy():
    from unittest.mock import MagicMock

    client = MagicMock()
    client.name = "decypharr"
    client.stream_handoff = True
    route = routing.Route(kind=routing.CACHED, client=client, label="stream")
    result, client, default_client, scans, handoff = _run_prowlarr(route)
    assert isinstance(result, handoff)
    assert client.add_download.call_args.kwargs["seeding_time_limit"] is None
    default_client.add_download.assert_not_called()
    client.get_download_path.assert_not_called()
    scans.assert_called_once()


def test_cached_route_already_in_decypharr_hands_off():
    from unittest.mock import MagicMock

    client = MagicMock()
    client.name = "decypharr"
    client.stream_handoff = True
    route = routing.Route(kind=routing.CACHED, client=client, label="stream")
    result, client, _, _scans, handoff = _run_prowlarr(route, existing=True)
    assert isinstance(result, handoff)
    client.add_download.assert_not_called()


def test_public_route_passes_zero_seed_limits_and_is_removed_after_import(tmp_path):
    from unittest.mock import MagicMock

    from shelfmark.core.models import DownloadTask
    from shelfmark.release_sources.prowlarr.handler import ProwlarrHandler

    client = MagicMock()
    client.name = "qbittorrent"
    client.stream_handoff = False
    route = routing.Route(
        kind=routing.PUBLIC,
        client=client,
        label="public",
        seeding_time_limit=0,
        ratio_limit=0.0,
        remove_after_import=True,
    )
    kwargs = {}

    def add_download(**kw):
        kwargs.update(kw)
        return "dl"

    client.add_download.side_effect = add_download
    client.get_download_path.return_value = str(tmp_path)
    client.get_expected_files.return_value = None
    routing._routes["t9"] = route
    handler = ProwlarrHandler()
    handler._cleanup_refs["t9"] = (client, "dl", "torrent", True)
    handler.post_process_cleanup(
        DownloadTask(task_id="t9", source="prowlarr", title="B"), success=True
    )
    client.remove.assert_called_once_with("dl", delete_files=True)
    assert routing.route_for("t9") is None


def test_private_route_force_starts_after_add(tmp_path):
    from unittest.mock import MagicMock

    client = MagicMock()
    client.name = "qbittorrent"
    client.stream_handoff = False
    route = routing.Route(
        kind=routing.PRIVATE, client=client, label="mam", seeding_time_limit=20160, force_start=True
    )
    (tmp_path / "book.m4b").write_bytes(b"x")
    client.get_download_path.return_value = str(tmp_path)
    client.get_expected_files.return_value = None
    from unittest.mock import patch

    with patch.object(routing, "after_add") as after_add:
        _run_prowlarr(route)
    after_add.assert_called_once_with(route, "dl")
    assert client.add_download.call_args.kwargs["seeding_time_limit"] == 20160
