"""仅使用本地合成音频及内存 115。"""

import pytest
from test_release_0432 import _sample
from test_release_0435 import disk  # noqa: F401
from test_release_0436 import _call
from test_writeback import library  # noqa: F401
from write_batch_probe import prepare, simulate

from zmusic import (
    copy_tags,
    drive_check,
    drive_recovery,
    drive_sync,
    id3_dates,
    original_store,
    source_match,
    writeback,
)
from zmusic.settings import Failure


def test_unique():
    row = {"n": "AuBrey.MP3", "fid": "7"}
    assert drive_check.unique([row], "aubrey.mp3", True) == row
    assert not drive_check.unique([row], "aubrey.flac", True)
    dup = [row, {"n": "AUBREY.mp3", "fid": "8"}]
    with pytest.raises(Failure):
        drive_check.unique(dup, "aubrey.mp3", True)
    assert drive_check.unique(dup, "aubrey.mp3", True, {"id": "7"}) == row
    with pytest.raises(Failure):
        drive_check.unique(
            [row, {"n": "Aubrey.mp3", "cid": "8"}], "aubrey.mp3", True, {"id": "7"}
        )


def test_staged_retry(disk, monkeypatch):  # noqa: F811
    q, _, folder = prepare(disk, monkeypatch, 3)
    for parent in (1, 2, 3):
        for row in disk.rows[parent]:
            row["n"] = row["n"].upper()

    async def upload(*args):
        fid = await disk.upload(*args)
        disk.rows[3][-1]["n"] = disk.rows[3][-1]["n"].upper()
        return fid

    async def post(client, op, data):
        await simulate(disk, client, op, data)

    monkeypatch.setattr(drive_sync, "_upload", upload)
    monkeypatch.setattr(drive_recovery, "_post", post)
    unique = drive_check.unique

    def strict(rows, name, *args):
        hit = unique(rows, name, *args)
        if hit and name.startswith("z302-new") and hit["n"] != name:
            raise Failure(409, "旧版大小写冲突")
        return hit

    monkeypatch.setattr(drive_check, "unique", strict)
    assert q.step() and not q.step()
    assert _call(q, "status")["counts"] == {"failed": 3}
    assert disk.uploads == 3
    stamps = [p.stat().st_mtime_ns for p in sorted(folder.iterdir())]
    monkeypatch.setattr(drive_check, "unique", unique)
    _call(q, "retry", job=1)
    assert q.step() and not q.step()
    result = _call(q, "detail", job=2)
    assert result["counts"] == {"done": 3}, result["rows"]
    assert disk.uploads == 3
    assert stamps == [p.stat().st_mtime_ns for p in sorted(folder.iterdir())]
    assert sorted(r["n"] for r in disk.rows[3]) == [f"{n}.FLAC" for n in range(3)]
    for row in disk.rows[3]:
        assert row["sha"] == original_store._hash(folder / row["n"].lower())


@pytest.mark.parametrize("other", [True, False])
@pytest.mark.parametrize(
    "year,legacy", [(b"20xx", None), (b"2001", b"1999"), (b"2001", None)]
)
def test_year(tmp_path, other, year, legacy):
    path = _sample(tmp_path, 4, year, legacy)
    if year == b"2001" and legacy is None:
        from mutagen import id3

        tags = id3.ID3(path)
        tags.add(id3.TDRC(encoding=3, text=["2001-10-31"]))
        tags.save(path, v2_version=4, v1=0)
    before = id3_dates.inspect(path).protected()
    index = source_match.Index(tmp_path, (("", "test"),), "scope")
    values = {"year": "2024"}
    if other:
        values["title"] = "New Title"
    info = {
        "id": 1,
        "identity": next(iter(index.matches)),
        "values": values,
        "summary": "{}",
        "locked": list(values),
        "detail": {},
    }
    row, changes = writeback._preview(info, index, tmp_path, "sid")
    assert "year" not in changes
    if other:
        assert row["skippedYear"] and row["token"]
        copy_tags.write_copy(path, changes)
        assert copy_tags.read(path)[0]["title"] == "New Title"
        assert id3_dates.inspect(path).protected() == before
    else:
        assert row["status"] == "待复核" and "token" not in row


def test_case_lyrics(tmp_path):
    path = tmp_path / "Aubrey.mp3"
    path.touch()
    side = tmp_path / "AUBREY.LRC"
    side.write_text("test")
    assert original_store.sidecar(path).name == side.name


def test_index_alias(library):  # noqa: F811
    from test_writeback import SCOPE, catalog, digest, scan

    service, db, source, _ = library
    local = source.parent / "Artist" / "Adult Crap.flac"
    local.parent.mkdir()
    local.write_bytes(source.read_bytes())
    name = "/Music/ARTIST/adult crap.FLAC"
    size = local.stat().st_size
    db.run(
        catalog._put,
        SCOPE,
        "case",
        "getSong",
        {"title": "Adult Crap", "path": name, "size": size},
        digest(name, str(size)),
    )
    result = scan(service)
    assert result["rows"][-1]["path"] == "Artist/Adult Crap.flac"
    assert service.index.aliases[digest(name, str(size))] == {"/Music"}


def test_partial_year_queue(disk):  # noqa: F811
    from test_release_0436 import Queue, _finish, _start
    from test_writeback import digest, edit

    source = _sample(disk.file.parent, 4, b"20xx")
    original = source.read_bytes()
    identity = digest("/Music/" + source.name, str(len(original)))
    disk.db.run(
        lambda db: db.execute(
            "UPDATE tracks SET identity=? WHERE sid='song'", (identity,)
        )
    )
    edit(disk.db, "year", "2020")
    disk.add(1, source.name.upper(), source)
    q = Queue(disk.service)
    job = _start(q, "write")
    assert _finish(q)["partial"] == 1
    row = _call(q, "detail", job=job["id"])["rows"][0]
    assert "保留原年份" in row["detail"]
    assert copy_tags.read(source)[0]["title"] == "确认标题"
    assert b"20xx" in source.read_bytes()
    assert disk.rows[1][0]["n"] == source.name.upper()
    assert disk.rows[1][0]["sha"] == original_store._hash(source)
