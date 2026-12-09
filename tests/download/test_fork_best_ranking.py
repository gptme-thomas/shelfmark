"""Fork: ranking and filtering for the combined "Best" audiobook source."""

from __future__ import annotations

from shelfmark.release_sources import Release, ReleaseProtocol
from shelfmark.release_sources.best import ranking
from shelfmark.release_sources.best.ranking import Candidate


def _torrent(title, source="prowlarr", fmt="m4b", seeders=10, bitrate=None, **extra):
    return Release(
        source=source,
        source_id=title + source + str(seeders),
        title=title,
        format=fmt,
        protocol=ReleaseProtocol.TORRENT,
        seeders=seeders,
        extra={"bitrate_value": bitrate, **extra},
    )


def _peer(title, *, free=True, speed=2_000_000, fmt="m4b", queue=0):
    return Release(
        source="slskd",
        source_id=f"{title}{free}{speed}",
        title=title,
        format=fmt,
        protocol=ReleaseProtocol.SOULSEEK,
        extra={"has_free_upload_slot": free, "upload_speed": speed, "queue_length": queue},
    )


def _order(candidates):
    return [c.release.source_id for c in ranking.rank(candidates)]


def test_tiers_in_order():
    cached = Candidate(_torrent("Dune", source="audiobookbay", seeders=None), cached=True)
    mam = Candidate(_torrent("Dune", seeders=50), private=True)
    fast_peer = Candidate(_peer("Dune"))
    public = Candidate(_torrent("Dune", seeders=100), cached=False)
    slow_peer = Candidate(_peer("Dune", free=False, queue=4))
    dead = Candidate(_torrent("Dune", seeders=0), cached=False)
    shuffled = [dead, slow_peer, public, fast_peer, mam, cached]
    assert _order(shuffled) == [
        c.release.source_id for c in (cached, mam, fast_peer, public, slow_peer, dead)
    ]


def test_free_but_slow_peer_counts_as_slow():
    slow = Candidate(_peer("Dune", speed=50_000))
    public = Candidate(_torrent("Dune", seeders=3))
    assert ranking.tier(slow) == ranking.TIER_SOULSEEK_SLOW
    assert _order([slow, public])[0] == public.release.source_id


def test_m4b_before_mp3_then_bitrate_then_seeders():
    mp3 = Candidate(_torrent("Dune mp3", fmt="mp3", seeders=500))
    m4b_low = Candidate(_torrent("Dune low", fmt="m4b", bitrate=64, seeders=5))
    m4b_high = Candidate(_torrent("Dune high", fmt="m4b", bitrate=128, seeders=1))
    m4b_high_more = Candidate(_torrent("Dune high2", fmt="m4b", bitrate=128, seeders=9))
    assert _order([mp3, m4b_low, m4b_high, m4b_high_more]) == [
        m4b_high_more.release.source_id,
        m4b_high.release.source_id,
        m4b_low.release.source_id,
        mp3.release.source_id,
    ]


def test_format_from_title_when_missing():
    release = _torrent("Dune [M4B] unabridged", fmt=None)
    assert ranking.release_format(release) == "m4b"


def test_abridged_dropped_unabridged_kept():
    assert not ranking.keep(_torrent("Dune (Abridged)"), "Dune")
    assert ranking.keep(_torrent("Dune Unabridged"), "Dune")


def test_wrong_title_dropped():
    assert not ranking.keep(_torrent("Children of Dune"), "Project Hail Mary")
    assert ranking.keep(_torrent("Project Hail Mary - Andy Weir"), "Project Hail Mary")


def test_soulseek_title_from_folder():
    peer = _peer("01 - Chapter 1 (12 files)")
    peer.extra["directory"] = "Audiobooks\\Andy Weir\\Project Hail Mary"
    assert ranking.keep(peer, "Project Hail Mary")


def test_best_source_merges_checks_cache_and_labels(monkeypatch):
    from types import SimpleNamespace

    from shelfmark.download.clients import routing
    from shelfmark.release_sources.best import source as best

    monkeypatch.setenv("ROUTING_PRIVATE_INDEXERS", "12")
    monkeypatch.setenv("DECYPHARR_URL", "http://decypharr:8282")
    monkeypatch.setenv("DECYPHARR_TOKEN", "t")
    monkeypatch.setattr(routing, "alldebrid_key", lambda: "k")
    abb = _torrent("Dune", source="audiobookbay", seeders=None, info_hash="a" * 40)
    mam = _torrent("Dune", seeders=40, indexer_id=12)
    public = _torrent("Dune", seeders=90, indexer_id=1, info_hash="b" * 40)
    wrong = _torrent("Foundation and Empire", seeders=900, indexer_id=1)
    bundle = _torrent("Dune Chronicles Books 1-6", seeders=900, indexer_id=1)
    abridged = _torrent("Dune (Abridged)", seeders=900, indexer_id=1)
    peer = _peer("Dune")
    results = {
        "audiobookbay": [abb],
        "prowlarr": [mam, public, wrong, abridged, bundle],
        "slskd": [peer],
    }

    class _Sub:
        def __init__(self, name):
            self.name = name

        def is_available(self):
            return True

        def search(self, book, plan, **kw):
            return results[self.name]

    monkeypatch.setattr(best, "get_source", _Sub)
    checked = []

    class _Cache:
        def check(self, hashes):
            checked.extend(hashes)
            return {"a" * 40: True, "b" * 40: False}

    monkeypatch.setattr(best, "shared_cache", lambda key: _Cache())
    book = SimpleNamespace(search_title="Dune", title="Dune")
    plan = SimpleNamespace(manual_query=None)
    out = best.BestSource().search(book, plan, content_type="audiobook")
    assert [r.source for r in out] == ["audiobookbay", "prowlarr", "slskd", "prowlarr"]
    assert sorted(checked) == ["a" * 40, "b" * 40]  # MAM never checked
    assert out[0].extra["route"].startswith("⚡ AllDebrid")
    assert out[1].extra["route"].startswith("MAM")
    assert out[2].extra["route"].startswith("Soulseek")
    assert "no seeding" in out[3].extra["route"]
    assert [r.extra["best_rank"] for r in out] == [0, 1, 2, 3]
