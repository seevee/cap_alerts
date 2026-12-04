"""The NWS lock records on disk, read back whatever state they are in (#316).

An entry in local mode asks NWS about zones around an offset position, and
the offsets drawn are the lock records (``nws_offset.py``). They are kept
between restarts because each one kept is a place whose offset is not drawn
again: a place seen through two offsets is narrowed to where the two could
both have come from, and every further one narrows it more. Losing the file
costs one such draw at every place returned to, so a damaged file is
repaired here and never thrown away whole.

One file for the installation, ``.storage/cap_alerts.nws_locks``, shared by
every entry in local mode, so that two devices in one house ask from the
same centre. ``async_get_lock_data`` returns the one holder of it. Written through Home Assistant's ``Store``: atomically, readable by the
owner only, coalesced after a short delay, and flushed when Home Assistant
stops. It is read here and not by ``Store``, because ``Store`` answers a
file that is not valid JSON by setting the whole of it aside and raising a
repair that advises restoring from backup. What this does with a file:

* a record that could not have been made (a damaged number, a missing one,
  an offset too small to hide anything) is left out and the rest are kept;
* a file that no longer reads as a document (cut short, overwritten in
  part) has every record still written whole recovered from its text;
* a file larger than any lock record file is read as far as the ceiling;
* a file written by a newer version is not guessed at: the entries start
  with no records;
* a file that cannot be opened is reported, and the entries start with no
  records.

Whenever anything was left out, the repaired set is written back at once,
so the file on disk is whole again, and one warning says what was done. The
warning carries counts and never a record: the records give the area away.
Nothing here raises for anything in the file.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from .nws_offset import STORE_VERSION, LockStore

_LOGGER = logging.getLogger(__name__)

# The version of the wrapper ``Store`` writes. The records carry their own
# (``nws_offset.STORE_VERSION``), which is the one that decides how they read.
LOCK_STORAGE_VERSION: Final = 1
# A new record is made when a tracker leaves its hold, at most once a poll.
LOCK_SAVE_DELAY: Final = 10  # seconds
# 20,000 records are a little over a megabyte as written. Nothing longer than
# this is read, so a wrong or runaway file cannot ask for more memory.
MAX_LOCK_FILE_BYTES: Final = 8 * 1024 * 1024


def _joined(*problems: str | None) -> str | None:
    said = [problem for problem in problems if problem]
    return "; ".join(said) if said else None


def _parse(text: str, remember: bool) -> tuple[LockStore, str | None]:
    """The records in a file's text, repaired as far as they can be."""
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        return LockStore.salvage(text, remember=remember)
    data = document.get("data") if isinstance(document, dict) else None
    if not isinstance(data, dict):
        return LockStore.salvage(text, remember=remember)
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        return LockStore.salvage(text, remember=remember)
    if version != STORE_VERSION and version <= 0:
        return LockStore.salvage(text, remember=remember)
    if version == STORE_VERSION and not isinstance(data.get("records"), list):
        return LockStore.salvage(text, remember=remember)
    # This version's document, read record by record; or a newer version's,
    # which is reported and not guessed at.
    return LockStore.from_dict(data, remember=remember)


def _unread(remember: bool, problem: str) -> tuple[LockStore, str | None, bool]:
    """No records, for a file that was not read. It is not rewritten: what has
    not been seen may be whole."""
    return LockStore(remember=remember), f"{problem}; starting empty", False


def _load(path: Path, remember: bool) -> tuple[LockStore, str | None, bool]:
    """Read one file. Returns the records, what was wrong, and whether to rewrite.

    Runs in the executor: it reads the disk, and a full file takes a moment
    to check.
    """
    # Opened without waiting and read only if it is an ordinary file, as the
    # zone dataset is: a pipe left at the path would otherwise hold the
    # entry's setup for ever.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return LockStore(remember=remember), None, False
    except OSError as err:
        return _unread(remember, f"the file could not be opened ({type(err).__name__})")
    try:
        ordinary = stat.S_ISREG(os.fstat(descriptor).st_mode)
        if ordinary:
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = -1  # the handle closes it from here on
                stored = handle.read(MAX_LOCK_FILE_BYTES + 1)
    except OSError as err:
        return _unread(remember, f"the file could not be read ({type(err).__name__})")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not ordinary:
        return _unread(remember, "what is at the file's path is not a file")
    oversize = None
    if len(stored) > MAX_LOCK_FILE_BYTES:
        oversize = (
            "the file is larger than any lock record file, so only its start was read"
        )
    locks, problem = _parse(stored.decode("utf-8", "replace"), remember)
    return locks, _joined(oversize, problem), locks.changed or oversize is not None


class LockRecordFile:
    """The installation's lock records at ``.storage/cap_alerts.nws_locks``."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Bind the file; nothing is read until ``async_load``."""
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass,
            LOCK_STORAGE_VERSION,
            f"{DOMAIN}.nws_locks",
            private=True,
            atomic_writes=True,
        )
        self._scheduled = False

    async def async_load(self, *, remember: bool = True) -> LockStore:
        """The lock records, repaired if the file needed it. Never raises.

        ``remember=False`` keeps only the records in force and the seeded
        ones. The shared holder reads with it on: whether records are
        remembered is then decided by the entries that claim the store. A
        repaired set is written back before this returns.
        """
        locks, problem, rewrite = await self._hass.async_add_executor_job(
            _load, Path(self._store.path), remember
        )
        if problem is not None:
            _LOGGER.warning(
                "NWS lock records in %s: %s. %d record(s) in use",
                self._store.key,
                problem,
                len(locks),
            )
        if rewrite:
            await self._store.async_save(locks.as_dict())
        return locks

    @callback
    def async_save_if_changed(self, locks: LockStore) -> bool:
        """Schedule a write if a record was made or taken up; say whether it was."""
        if not locks.changed:
            return False
        if self._scheduled:
            # Several entries poll against the same records. A write already
            # waiting takes what they change with it, and asking again would
            # only put it off.
            return True

        def document() -> dict[str, Any]:
            # Called at the time of writing, so the file holds the records
            # as they are then, and ``as_dict`` marks them saved.
            self._scheduled = False
            return locks.as_dict()

        self._scheduled = True
        self._store.async_delay_save(document, LOCK_SAVE_DELAY)
        return True

    async def async_save_now(self, locks: LockStore) -> None:
        """Write at once if anything changed, for unload."""
        if locks.changed:
            self._scheduled = False
            await self._store.async_save(locks.as_dict())

    async def async_remove(self) -> None:
        """Delete the file, when the last entry in local mode is removed."""
        await self._store.async_remove()


class LockData:
    """The one set of lock records every entry in local mode uses.

    Read from disk when the first entry takes it up and held while any entry
    has it, so that every entry polls against the same records. When the
    last entry lets go it is written and dropped, and the file is read again
    the next time: what is on disk is then what is used.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Bind to the installation; nothing is read until an entry asks."""
        self._file = LockRecordFile(hass)
        self._locks: LockStore | None = None
        self._holders: set[str] = set()
        self._reading = asyncio.Lock()

    async def async_acquire(self, entry_id: str) -> LockStore:
        """The shared records, for an entry being set up. Never raises for the file."""
        async with self._reading:
            if self._locks is None:
                self._locks = await self._file.async_load()
            self._holders.add(entry_id)
            return self._locks

    @callback
    def async_save_if_changed(self) -> bool:
        """Schedule a write if a poll made a record or took up another."""
        if self._locks is None:
            return False
        return self._file.async_save_if_changed(self._locks)

    async def async_release(self, entry_id: str) -> None:
        """An entry is unloaded: it stops claiming the records, and what has
        changed is written now. Its record in force is kept for its return."""
        async with self._reading:
            self._holders.discard(entry_id)
            if self._locks is None:
                return
            self._locks.release(entry_id)
            await self._file.async_save_now(self._locks)
            if not self._holders:
                self._locks = None

    async def async_forget(self, entry_id: str, *, last: bool) -> None:
        """An entry is removed for good.

        Its record in force is given up. When it was the last entry in local
        mode the file goes too: the records give the area away, so they do
        not outlive the entries that used them.
        """
        async with self._reading:
            self._holders.discard(entry_id)
            if last:
                self._locks = None
                await self._file.async_remove()
                return
            locks = self._locks
            if locks is None:
                locks = await self._file.async_load()
            locks.forget(entry_id)
            await self._file.async_save_now(locks)


_DATA_KEY: Final = "nws_lock_data"


@callback
def async_get_lock_data(hass: HomeAssistant) -> LockData:
    """The installation's lock records, the same object for every caller."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    holder = domain_data.get(_DATA_KEY)
    if not isinstance(holder, LockData):
        holder = domain_data[_DATA_KEY] = LockData(hass)
    return holder
