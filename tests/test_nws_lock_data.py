"""The lock records of an NWS entry on disk, and what is done with a damaged file (#316).

``providers/nws_lock_data.py`` keeps an entry's lock records between
restarts. Each record kept is a place whose offset is not drawn again, so a
damaged file is repaired and never thrown away whole. These tests write the
file with Home Assistant's own ``Store``, damage it on disk the ways a file
gets damaged, and read it back: the records the damage missed must still be
there and still give the request they gave, the file must be whole again
afterwards, and nothing in a file may fail the entry.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import storage
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.cap_alerts.providers import nws_lock_data
from custom_components.cap_alerts.providers.nws_lock_data import LockRecordFile
from custom_components.cap_alerts.providers.nws_offset import LockStore
from tests.ha_testing import async_fire_time_changed

ENTRY = "entry1"
_PLACES = [(35.0 + 0.9 * step, -100.0 + 1.3 * step) for step in range(12)]


def _file_store_io() -> type:
    """Core's own ``_FileStoreIO``, from under the harness's stand-in for it.

    The harness patches in a subclass that keeps the files in memory, so the
    class core defines is the one in the module that defines it.
    """
    for cls in storage._FileStoreIO.__mro__:
        if cls.__module__ == storage.__name__ and cls.__name__ == "_FileStoreIO":
            return cls
    raise AssertionError("core's _FileStoreIO is not found")


# Taken when this module is imported, before the harness puts its own in.
_STORE_LOAD = Store._async_load


@contextmanager
def real_storage(hass, tmp_path: Path) -> Iterator[Path]:
    """Home Assistant's storage on a real disk, in a directory of the test's own.

    The test harness keeps what ``Store`` writes in memory. The lock records
    are read from the file itself, so here ``Store`` writes and removes real
    files again, through its own writer: atomic, and readable by the owner
    only. Undone on leaving, before the harness undoes its own stand-ins.

    From core 2026.11 a ``Store`` does its file work through
    ``storage._FileStoreIO``, which the harness replaces; the real class is
    put back for the stores made inside this block. Before it, ``Store``
    wrote through ``_write_data`` and the harness replaced
    ``_async_write_data``, ``async_remove`` and ``_async_load``, so those are
    pointed back at the disk. The choice goes by what core has, not by its
    version.
    """
    hass.config.config_dir = str(tmp_path)
    (tmp_path / ".storage").mkdir()
    if hasattr(storage, "_FileStoreIO"):
        with patch.object(storage, "_FileStoreIO", _file_store_io()):
            yield tmp_path / ".storage"
        return

    async def write(store: Store, data: dict[str, Any]) -> None:
        await store.hass.async_add_executor_job(store._write_data, data)

    async def remove(store: Store) -> None:
        with suppress(FileNotFoundError):
            await store.hass.async_add_executor_job(os.unlink, store.path)

    with (
        patch.object(Store, "_async_write_data", write),
        patch.object(Store, "async_remove", remove),
        patch.object(Store, "_async_load", _STORE_LOAD),
    ):
        yield tmp_path / ".storage"


@pytest.fixture
def path(hass, tmp_path) -> Iterator[Path]:
    with real_storage(hass, tmp_path) as storage:
        yield storage / "cap_alerts.nws_locks"


def _lock(locks: LockStore, place: tuple[float, float], day: int = 30):
    return locks.lock_for(*place, radius_km=100.0, hysteresis_pct=50.0, today=day)


async def _written(hass, count: int = 12) -> tuple[LockStore, list[Any]]:
    """A file of ``count`` records, written the way it is in use."""
    locks = LockStore(rng=random.Random(9))
    made = [_lock(locks, place) for place in _PLACES[:count]]
    await LockRecordFile(hass).async_save_now(locks)
    return locks, made


def _rows(path: Path) -> list[list[float]]:
    return json.loads(path.read_text())["data"]["records"]


def _spans(whole: bytes) -> list[tuple[int, int]]:
    """Where each record is written in the file, as Home Assistant wrote it."""
    text = whole.decode()
    first = text.index("[", text.index('"records"')) + 1
    return [
        (first + found.start(), first + found.end())
        for found in re.finditer(r"\[[^\[\]]*\]", text[first:])
    ]


def _warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "lock records" in record.getMessage()
    ]


async def _reloaded(hass, caplog, **kwargs: Any) -> tuple[LockStore, list[str]]:
    caplog.clear()
    locks = await LockRecordFile(hass).async_load(**kwargs)
    return locks, _warnings(caplog)


# ---------------------------------------------------------------------------
# A file in good order
# ---------------------------------------------------------------------------


async def test_with_no_file_the_entry_starts_empty_and_nothing_is_written(
    hass, path, caplog
):
    locks, warnings = await _reloaded(hass, caplog)

    assert len(locks) == 0
    assert warnings == []
    assert not path.exists()


async def test_what_was_written_is_what_is_read_back(hass, path, caplog):
    """Through Home Assistant's own writer and this module's reader: the
    same records, the same one in force, and so the same request."""
    saved, made = await _written(hass)

    locks, warnings = await _reloaded(hass, caplog)

    assert warnings == []
    assert locks.as_dict() == saved.as_dict()
    assert [_lock(locks, place) for place in _PLACES] == made
    assert len(locks) == 12  # nothing was drawn again


@pytest.mark.skipif(os.name != "posix", reason="file modes")
async def test_the_file_is_readable_by_its_owner_only(hass, path):
    """The records give the area away."""
    await _written(hass)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_a_change_is_written_after_a_delay_and_an_unchanged_set_is_not(
    hass, path
):
    file = LockRecordFile(hass)
    locks = await file.async_load()
    assert file.async_save_if_changed(locks) is False

    _lock(locks, _PLACES[0])
    assert file.async_save_if_changed(locks) is True
    assert not path.exists(), "the write is coalesced, not immediate"

    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=nws_lock_data.LOCK_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()
    assert len(_rows(path)) == 1
    assert locks.changed is False
    assert file.async_save_if_changed(locks) is False


async def test_removing_the_entry_removes_the_file(hass, path):
    await _written(hass)
    assert path.exists()

    await LockRecordFile(hass).async_remove()

    assert not path.exists()


async def test_with_remembering_off_only_the_record_in_force_is_kept(
    hass, path, caplog
):
    _saved, made = await _written(hass)

    locks, _ = await _reloaded(hass, caplog, remember=False)

    assert len(locks) == 1
    assert _lock(locks, _PLACES[-1]) == made[-1]
    assert len(_rows(path)) == 1  # and the rest are gone from the disk


# ---------------------------------------------------------------------------
# Damaged records
# ---------------------------------------------------------------------------


async def test_damaged_records_are_left_out_and_the_rest_still_give_their_requests(
    hass, path, caplog
):
    """Four records are damaged four ways. The other eight are kept, each
    still gives the request it gave, the file is rewritten without the four,
    and one warning says what was done. Read again, there is nothing to
    say."""
    _saved, made = await _written(hass)
    document = json.loads(path.read_text())
    rows = document["data"]["records"]
    rows[1][3] = 0.0  # no offset: the request would be on the true position
    rows[4][0] = "35.0"  # a number that became text
    rows[7] = rows[7][:5]  # two numbers lost
    rows[10][1] = 1e9  # a longitude that is not one
    path.write_text(json.dumps(document))

    locks, warnings = await _reloaded(hass, caplog)

    good = [index for index in range(12) if index not in (1, 4, 7, 10)]
    assert len(locks) == 8
    assert len(warnings) == 1
    assert "4 unreadable record(s) left out" in warnings[0]
    assert "8 record(s) in use" in warnings[0]
    for index in good:
        assert _lock(locks, _PLACES[index]) == made[index]
    assert len(locks) == 8  # none of the eight was drawn again
    assert _rows(path) == [row for index, row in enumerate(rows) if index in good]

    again, warnings = await _reloaded(hass, caplog)
    assert warnings == []
    assert len(again) == 8

    # A place whose record was lost is drawn once more, and only it.
    _lock(again, _PLACES[4])
    assert len(again) == 9


async def test_the_warning_gives_counts_and_never_a_record(hass, path, caplog):
    await _written(hass)
    document = json.loads(path.read_text())
    document["data"]["records"][2][3] = 0.0
    path.write_text(json.dumps(document))

    _locks, warnings = await _reloaded(hass, caplog)

    assert len(warnings) == 1
    for row in document["data"]["records"]:
        for value in row[:2] + row[3:5]:
            assert str(value) not in warnings[0]


# ---------------------------------------------------------------------------
# A file that no longer reads as a document
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("keep", [0.25, 0.5, 0.75, 0.97])
async def test_a_file_cut_short_keeps_the_records_before_the_cut(
    hass, path, caplog, keep
):
    """Home Assistant's own reader sets such a file aside whole and starts
    from nothing. Here the records written before the cut are recovered and
    the file is made whole again."""
    _saved, made = await _written(hass)
    whole = path.read_bytes()
    rows = _rows(path)
    cut = int(len(whole) * keep)
    path.write_bytes(whole[:cut])
    survivors = [index for index, (_, end) in enumerate(_spans(whole)) if end <= cut]
    assert 0 < len(survivors) < 12

    locks, warnings = await _reloaded(hass, caplog)

    assert len(warnings) == 1
    assert f"{len(survivors)} record(s) recovered" in warnings[0]
    for index in survivors:
        assert _lock(locks, _PLACES[index]) == made[index]
    assert len(locks) == len(survivors)
    assert _rows(path) == [rows[index] for index in survivors]  # valid JSON again
    assert (await _reloaded(hass, caplog))[1] == []


async def test_a_file_overwritten_in_part_keeps_the_records_on_either_side(
    hass, path, caplog
):
    """A stretch of the file replaced by bytes that are not even text."""
    _saved, made = await _written(hass)
    whole = path.read_bytes()
    rows = _rows(path)
    spans = _spans(whole)
    assert len(spans) == 12
    start, end = spans[3][0] + 5, spans[6][0] + 5
    path.write_bytes(whole[:start] + bytes([0xFF, 0x00, 0xC3]) * 40 + whole[end:])

    locks, warnings = await _reloaded(hass, caplog)

    survivors = [0, 1, 2, 7, 8, 9, 10, 11]
    assert len(warnings) == 1
    assert "8 record(s) recovered" in warnings[0]
    for index in survivors:
        assert _lock(locks, _PLACES[index]) == made[index]
    assert len(locks) == 8
    assert _rows(path) == [rows[index] for index in survivors]


@pytest.mark.parametrize(
    "content",
    [b"", b"\x00" * 4096, b"not a file of ours", b"[]", b"{}", b'{"data": 7}', b"nul"],
    ids=["empty", "zeros", "text", "list", "braces", "no-records", "word"],
)
async def test_a_file_with_nothing_in_it_to_recover_is_replaced_by_an_empty_one(
    hass, path, caplog, content
):
    path.write_bytes(content)

    locks, warnings = await _reloaded(hass, caplog)

    assert len(locks) == 0
    assert len(warnings) == 1
    assert "0 record(s) recovered" in warnings[0]
    assert _rows(path) == []
    assert (await _reloaded(hass, caplog))[1] == []


@pytest.mark.parametrize(
    "damage",
    [
        lambda document: document["data"].pop("version"),
        lambda document: document["data"].update(version=True),
        lambda document: document["data"].update(version="1"),
        lambda document: document["data"].update(version=0),
        lambda document: document["data"].update(version=1.0),
        lambda document: document["data"].update(
            recordz=document["data"].pop("records")
        ),
        lambda document: document.update(dat=document.pop("data")),
        lambda document: document.update(version=99, key="something else"),
    ],
    ids=[
        "no-version",
        "version-true",
        "version-text",
        "version-zero",
        "version-float",
        "records-renamed",
        "data-renamed",
        "wrapper-changed",
    ],
)
async def test_a_document_damaged_around_its_records_still_gives_them_all_back(
    hass, path, caplog, damage
):
    """The records are whole and what holds them is not. All twelve are
    kept."""
    _saved, made = await _written(hass)
    document = json.loads(path.read_text())
    damage(document)
    path.write_text(json.dumps(document))

    locks, _ = await _reloaded(hass, caplog)

    assert [_lock(locks, place) for place in _PLACES] == made
    assert len(locks) == 12
    assert len(_rows(path)) == 12
    assert (await _reloaded(hass, caplog))[1] == []


async def test_a_file_from_a_newer_version_is_not_guessed_at(hass, path, caplog):
    """Its records may not mean what these mean. The entry starts empty and
    says so, and the file is left as it is until there is a record to
    write."""
    await _written(hass)
    document = json.loads(path.read_text())
    document["data"]["version"] = 2
    path.write_text(json.dumps(document))
    before = path.read_bytes()

    locks, warnings = await _reloaded(hass, caplog)

    assert len(locks) == 0
    assert len(warnings) == 1
    assert "version" in warnings[0]
    assert path.read_bytes() == before


async def test_a_file_far_too_large_is_read_as_far_as_the_ceiling(
    hass, path, caplog, monkeypatch
):
    _saved, made = await _written(hass)
    whole = path.read_bytes()
    ceiling = _spans(whole)[5][0] + 3
    monkeypatch.setattr(nws_lock_data, "MAX_LOCK_FILE_BYTES", ceiling)

    locks, warnings = await _reloaded(hass, caplog)

    assert len(warnings) == 1
    assert "larger than any lock record file" in warnings[0]
    assert "5 record(s) recovered" in warnings[0]
    assert [_lock(locks, place) for place in _PLACES[:5]] == made[:5]
    assert len(_rows(path)) == 5


async def test_a_file_that_cannot_be_opened_fails_nothing_and_is_not_touched(
    hass, path, caplog
):
    """Something else is where the file should be. It has not been read, so
    it is not replaced."""
    path.mkdir()
    (path / "kept").write_text("x")

    locks, warnings = await _reloaded(hass, caplog)

    assert len(locks) == 0
    assert len(warnings) == 1
    assert "is not a file" in warnings[0]
    assert (path / "kept").read_text() == "x"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes")
async def test_a_pipe_left_at_the_path_does_not_hold_the_entry_up(hass, path, caplog):
    """Opening a pipe for reading waits for a writer that never comes. The
    entry's setup would wait with it."""
    os.mkfifo(path)

    locks, warnings = await asyncio.wait_for(_reloaded(hass, caplog), timeout=10)

    assert len(locks) == 0
    assert len(warnings) == 1
    assert "is not a file" in warnings[0]
    assert stat.S_ISFIFO(path.stat().st_mode)  # and it is left where it was


async def test_a_file_that_may_not_be_read_is_left_as_it_is(
    hass, path, caplog, monkeypatch
):
    """Permission refused: the file may be whole, and what has not been
    read is not replaced with an empty one."""
    await _written(hass)
    before = path.read_bytes()
    opening = os.open

    def refuse(target: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(target) == path and not flags & (os.O_WRONLY | os.O_RDWR):
            raise PermissionError(13, "Permission denied")
        return opening(target, flags, *args, **kwargs)

    monkeypatch.setattr(nws_lock_data.os, "open", refuse)
    locks, warnings = await _reloaded(hass, caplog)
    monkeypatch.undo()

    assert len(locks) == 0
    assert len(warnings) == 1
    assert "could not be opened (PermissionError)" in warnings[0]
    assert path.read_bytes() == before


async def test_no_file_is_set_aside_and_no_repair_is_raised(hass, path, caplog):
    """Home Assistant's ``Store`` renames a file that is not valid JSON to
    ``.corrupt`` and raises a critical repair advising a restore from
    backup. Neither happens here: the file is mended in place."""
    await _written(hass)
    path.write_bytes(path.read_bytes()[:300])

    await _reloaded(hass, caplog)

    assert sorted(found.name for found in path.parent.iterdir()) == [path.name]
    assert not ir.async_get(hass).issues


@pytest.mark.parametrize("seed", range(40))
async def test_whatever_is_done_to_the_file_loading_gives_a_store_that_works(
    hass, path, caplog, seed
):
    """Random damage: bytes changed, stretches removed, repeated or
    replaced. The entry always gets a store it can use, the file is always
    valid afterwards, and a second reading has nothing to repair."""
    await _written(hass)
    rnd = random.Random(seed)
    content = bytearray(path.read_bytes())
    for _ in range(rnd.randrange(1, 6)):
        at = rnd.randrange(len(content))
        span = rnd.randrange(1, 60)
        match rnd.randrange(4):
            case 0:
                content[at] = rnd.randrange(256)
            case 1:
                del content[at : at + span]
            case 2:
                content[at:at] = content[at : at + span]
            case _:
                content[at : at + span] = bytes(rnd.randrange(256) for _ in range(span))
    path.write_bytes(bytes(content))

    locks, _ = await _reloaded(hass, caplog)

    kept = len(locks)
    assert 0 <= kept <= 13
    _lock(locks, (10.0, 10.0))
    assert len(locks) == kept + 1
    await LockRecordFile(hass).async_save_now(locks)
    assert len(_rows(path)) == kept + 1
    again, warnings = await _reloaded(hass, caplog)
    assert warnings == []
    assert again.as_dict() == locks.as_dict()


# ---------------------------------------------------------------------------
# The mark left when the last entry in local mode is removed
# ---------------------------------------------------------------------------


def _marked(path: Path, day: Any) -> None:
    document = json.loads(path.read_text())
    document["data"]["retired_on"] = day
    path.write_text(json.dumps(document))


@pytest.mark.parametrize(
    "day", [True, False, 0, -1, 1.5, "738000", None, [738000], 10**9]
)
async def test_a_mark_that_is_not_a_day_keeps_the_file(hass, path, freezer, day):
    """A damaged mark errs on the side of keeping the records."""
    await _written(hass)
    _marked(path, day)
    freezer.move_to(dt_util.utcnow() + timedelta(days=10 * 365))

    assert await nws_lock_data.LockData(hass).async_drop_if_expired() is False
    assert len(_rows(path)) == 12


async def test_a_repaired_file_keeps_its_mark(hass, path, caplog):
    await _written(hass)
    document = json.loads(path.read_text())
    document["data"]["records"][0][0] = "damaged"
    document["data"]["retired_on"] = 739000
    path.write_text(json.dumps(document))

    locks, _ = await _reloaded(hass, caplog)

    assert len(locks) == 11
    stored = json.loads(path.read_text())["data"]
    assert len(stored["records"]) == 11
    assert stored["retired_on"] == 739000


async def test_the_records_in_use_are_never_dropped(hass, path, freezer):
    await _written(hass)
    _marked(path, 1)
    holder = nws_lock_data.LockData(hass)
    await holder.async_acquire("entry-a")
    freezer.move_to(dt_util.utcnow() + timedelta(days=10 * 365))

    assert await holder.async_drop_if_expired() is False
    stored = json.loads(path.read_text())["data"]
    assert "retired_on" not in stored  # taken up: the mark went at once
    assert len(stored["records"]) == 12


async def test_with_nothing_to_keep_no_file_is_left(hass, path):
    holder = nws_lock_data.LockData(hass)
    await holder.async_forget("entry-a", was_local=True, others_local=False)

    assert not path.exists()
