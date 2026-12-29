"""用合成 MPEG 帧和可控的原始 ID3 标签验证副本保护。"""

import pytest
from mutagen import id3

from zmusic import copy_tags, id3_dates
from zmusic.copy_check import CopyError


def _sample(tmp_path, version, year, legacy=None):
    path = tmp_path / "sample.mp3"
    payload = (b"\xff\xfb\x90\x00" + bytes(413)) * 10
    if legacy:
        payload += b"TAG" + b"test".ljust(90, b"\0") + legacy + bytes(30) + b"\xff"
    path.write_bytes(payload)
    if version:
        tags = id3.ID3()
        tags.add(id3.TIT2(encoding=0, text=["test"]))
        if version == 3:
            tags.add(id3.TYER(encoding=0, text=["1987"]))
        else:
            tags.add(id3.TDRC(encoding=0, text=["1987"]))
        tags.save(path, v2_version=version, v1=0)
        path.write_bytes(path.read_bytes().replace(b"1987", year, 1))
        if legacy:
            with path.open("ab") as stream:
                stream.write(payload[-128:])
    return path


@pytest.mark.parametrize("version", [3, 4])
@pytest.mark.parametrize("year", [b"    ", b"????", b"20xx", b"2007"])
@pytest.mark.parametrize("legacy", [None, b"2001"])
def test_lyrics_preserve_dates(tmp_path, version, year, legacy):
    path = _sample(tmp_path, version, year, legacy)
    before = id3_dates.inspect(path)
    assert year in before.frames[0]
    audio = copy_tags.audio_hash(path)
    copy_tags.write_copy(path, {"lyrics": "测试"})
    assert id3_dates.inspect(path) == before
    assert copy_tags.read(path)[0]["lyrics"] == "测试"
    assert copy_tags.audio_hash(path) == audio


@pytest.mark.parametrize("version", [None, 3, 4])
@pytest.mark.parametrize("change", [True, False])
def test_legacy(tmp_path, version, change):
    path = _sample(tmp_path, version, b"2001", b"2001")
    copy_tags.write_copy(path, {"year": "2007"} if change else {"lyrics": "测试"})
    expected = "2007" if change else "2001"
    assert copy_tags.read(path)[0]["year"] == expected
    dates = id3_dates.inspect(path)
    assert dates.year == expected.encode()
    if change:
        assert dates.matches(expected, True)


@pytest.mark.parametrize("version", [3, 4])
def test_full_date(tmp_path, version):
    path = _sample(tmp_path, version, b"2007")
    tags = id3.ID3(path, translate=False)
    if version == 3:
        tags.add(id3.TDAT(encoding=0, text=["2512"]))
        tags.add(id3.TIME(encoding=0, text=["1015"]))
    else:
        tags.add(id3.TDRC(encoding=0, text=["2007-12-25T10:15"]))
    tags.save(path, v2_version=version)
    before = id3_dates.inspect(path)
    copy_tags.write_copy(path, {"lyrics": "测试"})
    assert id3_dates.inspect(path) == before
    with pytest.raises(CopyError) as exc:
        copy_tags.write_copy(path, {"year": "2008"})
    assert exc.value.detail["comparison"]["after"] == "未写入"


@pytest.mark.parametrize("year", [b"    ", b"????", b"2007"])
def test_lost_frame(tmp_path, monkeypatch, year):
    path = _sample(tmp_path, 4, year)
    save = copy_tags._save

    def drop(*args):
        save(*args)
        tags = id3.ID3(path)
        tags.delall("TDRC")
        tags.save(path)

    monkeypatch.setattr(copy_tags, "_save", drop)
    if not year.strip():
        copy_tags.write_copy(path, {"lyrics": "测试"})
        return
    with pytest.raises(CopyError) as exc:
        copy_tags.write_copy(path, {"lyrics": "测试"})
    detail = exc.value.detail
    assert not detail["stop"] and "测试" not in str(detail)
    comparison = detail["comparison"]
    assert comparison["dateAfter"] == "无日期帧"
    assert comparison["fields"][0]["planned"] is False
    assert comparison["fields"][0]["field"] == "year"


@pytest.mark.parametrize("year,legacy", [(b"20xx", None), (b"2007", b"2001")])
def test_unsafe_year_blocked_before_write(tmp_path, year, legacy):
    path = _sample(tmp_path, 4, year, legacy)
    before = path.read_bytes()
    with pytest.raises(CopyError) as exc:
        copy_tags.write_copy(path, {"year": "2020"})
    field = exc.value.detail["comparison"]["fields"][0]
    assert field["planned"] and field["expected"] == "2020"
    assert field["actual"] == "未写入" and path.read_bytes() == before


def test_multiple_artists_blocked(tmp_path):
    path = _sample(tmp_path, 4, b"2007")
    tags = id3.ID3(path)
    tags.add(id3.TPE1(encoding=3, text=["甲", "乙"]))
    tags.save(path)
    with pytest.raises(CopyError) as exc:
        copy_tags.write_copy(path, {"artist": "丙"})
    detail = exc.value.detail
    assert detail["comparison"]["fields"][0]["conflict"]
    assert "甲" not in str(detail) and "丙" not in str(detail)


def test_audio_change_still_blocked(tmp_path, monkeypatch):
    path = _sample(tmp_path, 3, b"    ")
    save = copy_tags._save

    def damage(*args):
        save(*args)
        with path.open("ab") as stream:
            stream.write(b"unexpected")

    monkeypatch.setattr(copy_tags, "_save", damage)
    with pytest.raises(CopyError) as exc:
        copy_tags.write_copy(path, {"lyrics": "测试"})
    assert exc.value.detail["stage"] == "校验音频区"
