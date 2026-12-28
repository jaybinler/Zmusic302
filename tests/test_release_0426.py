"""还原极音乐详情与原曲乱码并存的封面复核场景。"""

import pytest
from test_release_042 import _service
from test_release_0425 import ART, _save, _seed

from zmusic import album_match, catalog, enrichment


def _album(db, raw_album="ÒÀÈ»·¶ÌØÎ÷", raw_artist=""):
    for sid in ("菊花台", "听妈妈的话", "千里之外", "红模仿"):
        _seed(db, sid, title=sid, albumArtist="周杰伦" if raw_artist else "")
        catalog._put(
            db,
            "a",
            sid,
            "原曲",
            {
                "album": raw_album,
                "artist": "ÖÜ½ÜÂ×",
                "year": "2006",
                "albumArtist": raw_artist,
            },
        )


@pytest.mark.parametrize("artist", ["", "ÖÜ½ÜÂ×"])
def test_exact_encoding_match_only_for_covers(tmp_path, artist):
    c = _service(tmp_path).library.catalog
    c.run(_album, "ÒÀÈ»·¶ÌØÎ÷", artist)
    assert c.run(_save, "菊花台")["coverSynced"] == 3
    for title in ("听妈妈的话", "千里之外", "红模仿"):
        snap = c.run(enrichment.snapshot, "a", title)
        assert snap["raw"]["album"] == "ÒÀÈ»·¶ÌØÎ÷"
        assert snap["local"]["coverArt"] == ART
        assert set(snap["current"]) == {"coverArt"}
    assert c.run(_save, "菊花台", "撤销")["coverReverted"] == 3


@pytest.mark.parametrize(
    "raw", ["依然范特西 豪华版", "范特西".encode("gbk").decode("latin1"), "ÒÀÈ»·¶ÌØÎ"]
)
def test_unverified_encoding_or_edition_still_blocked(tmp_path, raw):
    c = _service(tmp_path).library.catalog
    c.run(_album, raw)
    assert c.run(_save, "菊花台")["coverSynced"] == 0


def test_confirmed_before_upgrade(tmp_path):
    c = _service(tmp_path).library.catalog
    c.run(lambda db: _seed(db, "菊花台", title="菊花台"))
    c.run(_save, "菊花台")
    c.run(_album)

    def select(db):
        snap = enrichment.snapshot(db, "a", "红模仿")
        return album_match.Book(db, "a").select(snap, ["coverArt"], strict=True)

    assert c.run(select)["coverArt"]["coverArt"] == ART
