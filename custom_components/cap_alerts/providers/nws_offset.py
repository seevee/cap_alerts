"""Where the NWS zone request is calculated from, in place of the true position (#316).

The local mode asks ``alerts/active?zone=`` about every zone within the
radius. A list calculated from the exact position can be worked back to it by
anyone who holds the zone shapes: measured at six places, the area from which
an identical list is sent was 2 to 430 square kilometres. So the list is
calculated from an apparent centre instead, some distance from the true
position, and the circle is enlarged so that it still covers every point
within the radius of the true position. What lies outside the true radius is
discarded after the reply arrives.

**The offset.** A random direction and a random distance. The distance is
between 15% and 35% of the radius, and never from a range below 24 to 56
km, since a percentage of a small radius hides little. It is drawn uniform
by area, so no part of the ring is more likely than another.

**The request radius** is the radius, plus the largest offset that could have
been drawn, plus the hold distance. It does not use the distance that was
drawn, so the size of the request says nothing about the draw.

**The hold.** A record serves a position while the position is within the
hold distance of the record's point. The hold distance is the hysteresis, a
percentage of the radius, and it is the asker's own: the same record reaches
as far as each entry's setting says. No entry's hold is shorter than a
minimum, 50 km in the integration, for two reasons. A phone lying still
reports positions tens of metres apart, and a hold shorter than that drift
would draw again for the same place. And records lie a hold apart, so a short
hold puts several around one house, each a ring that can be laid over the
others. The hold has no part in which alerts are shown. Those are placed
against the true position on every poll, so a long hold cannot widen what a
small radius lets through.

**Lock records.** A fresh draw each time a place is revisited would give the
place away: it must lie where all the rings overlap, and in simulation fifty
visits left under five square kilometres. So each draw is kept as a record of
the point and its offset, and a new record is made only where no record
reaches. Records are therefore points more than a hold distance apart, and
their number grows with ground covered, not with time. Remembering can be
switched off; the records in force are still kept, so a restart does not
cause a new draw.

**What a record keeps of the place.** Not the place itself, but the middle of
the 2 km square it falls in. The records are written to storage, copied into
every backup, and kept long after their last use, so together they list the
places a device has been. Kept to the square, they place each one to about a
kilometre and not to the metre. A record reaches as far from the middle of
its square as it would from the place, plus a slack that covers the
difference, so nothing it would have covered is lost. The same is done to a
file written before, as it is read.

**One store, and the nearest record.** Every entry of an installation uses
the same records. Two phones in one house that each drew for themselves
would show two centres for it, and four would leave it in a thirteenth of
the area one ring does. Sharing the records is not enough by itself. The
record in force at a position is the nearest one within reach, so it depends
on where a device is and not on the road it came by. An earlier rule kept a
record until its hold was left and then took up the first made: in
simulation two phones coming home from different sides then sat on the same
record on 73% of evenings, four on 52%, and a single phone used two centres
at home within a month. With the nearest record it was one centre every
evening in every household. A record in use is given up only for one nearer
by a margin, or a device at rest between two would alternate on the drift of
its position. The price is that a record made later and nearer takes a spot
over, once.

**Fixed points.** ``seed`` puts a record on each place the installation has
configured, the home first, before any device arrives there. Every approach
then ends on that record, and no later one can be nearer. A point within a
hold distance of a record already there is left to it, so a house and a
garage down the road share one. A seeded record is in no request until a
device is near it.

**Offset ranges.** Above a radius of 160 km the range widens with the
radius, and a new record is drawn from the widest range any entry using the
store has. A place that has a record keeps it, whatever range it was drawn
from and whatever radius the entry asking has now. A second draw for a place
already asked about would show a second ring around it, and the place is
then where the two overlap: raising the radius from 0 to 300 km that way
left a median of 4,600 square km of the 8,000 one ring gives, and five such
steps left 740. A seeded record no device has been near keeps its range as
well. It was in no request, so a second draw for it would show nothing, but
the store does not note which records have been used.

**What a journey gives away.** Each record's offset is drawn on its own, so
along a drive the apparent centres scatter to every side of the road and
their average falls back toward it. Measured over 400 simulated drives of 130
km with the 50 km minimum hold, the centroid of the centres landed a median
of 22 km from the centroid of the places themselves at any radius up to 100
km (3 records) and 30 km at 160 km (2 records); over 1,150 km, 7 and 9 km.
The more records a journey makes, the nearer it comes. So the offset hides
where the position is at a given moment, and where it rests. It does not
hide the line of a long journey from someone who collects the requests, and
approaches to one place from several sides narrow it: four devices arriving
from four sides left a seeded home in about 5,800 square km where one ring
is 8,000. Making a journey again adds nothing while records are remembered,
because no new centre is drawn: five round trips left the 22 km where it was.
With remembering off they brought it down to 8 km.

No Home Assistant imports and no I/O. The caller supplies the day number and
stores what ``as_dict`` returns. Distances are kilometres.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from array import array
from dataclasses import dataclass
from itertools import islice
from math import asin, atan2, ceil, cos, degrees, floor, pi, radians, sin, sqrt
from typing import Any, Final, Protocol

from .nws_zones import EARTH_RADIUS_KM, KM_PER_DEGREE, haversine_km

# The offset is this share of the radius, and never from a narrower range
# than the floor: 24 to 56 km, the same 15 to 35 proportion. The two meet at
# a radius of 160 km.
OFFSET_LOW_PCT: Final = 15.0
OFFSET_HIGH_PCT: Final = 35.0
OFFSET_LOW_FLOOR_KM: Final = 24.0
OFFSET_HIGH_FLOOR_KM: Final = 56.0

# The longest hold a record at the smallest offset limit may keep, 160 km.
# A minimum hold or a seed spacing longer than this would make a record that
# is refused when read back, and drawn again on every start.
_LONGEST_HOLD_KM: Final = OFFSET_HIGH_FLOOR_KM * 100.0 / OFFSET_HIGH_PCT

# The shortest hold any entry is given, whatever its radius and hysteresis:
# 50 km. Records are drawn a hold apart, so the hold decides how many of them
# lie around a place, and each one near a home is one more ring for someone
# collecting the requests to lay over the others. At 8 km five records fit
# within 8 km of a house and four devices arriving from four sides left it in
# about 2,400 square km; at 50 km, about 5,800, and a single device in about
# 8,700, a little more than the 8,000 of one ring because the record keeps the
# middle of the house's square and not the house. It costs little: at a radius
# of 0 the request reaches 107.5 km where it reached 65.5, still one request.
# The caller passes it as ``min_hold_km``.
MIN_HOLD_KM: Final = 50.0

# A record in use is given up for a nearer one only when the other is nearer
# by this much. Without it a device at rest midway between two records would
# go back and forth between two centres on the drift of its reported
# position, which can be a kilometre for a phone, and show both for one spot.
SWITCH_MARGIN_KM: Final = 1.0

# Who is asking, when one caller has the store to itself.
_ALONE: Final = ""
_MAX_OWNERS: Final = 1_000

# A record keeps the middle of the square its place falls in, and not the
# place. The squares are this many kilometres on a side: rows that far apart
# from north to south, each cut into a whole number of squares no wider than
# that at the row's edge nearer the equator. See ``grid_point``.
POINT_GRID_KM: Final = 2.0
_GRID_ROWS: Final = ceil(180.0 * KM_PER_DEGREE / POINT_GRID_KM)

# The farthest a place lies from the middle of its square is half the square's
# diagonal, under 1.42 km. The slack lets the position that made a record
# still count as inside it. It is added to the request radius as well, so the
# cover stays exact. Distances are kept to ten metres, so that a record read
# back from storage is the record that was written.
SLACK_KM: Final = 1.5

# The most records one store keeps. Each is seven numbers: 48 bytes in
# storage, 56 in memory, so the ceiling is about a megabyte. Reaching it drops
# the records unused for longest, a twentieth of the store at a time.
MAX_RECORDS: Final = 20_000
STORE_VERSION: Final = 1

# Limits on what a stored record may claim. Half the Earth's circumference is
# as far as any distance on it can be.
_MAX_KM: Final = pi * EARTH_RADIUS_KM
_MAX_DAY: Final = 10_000_000
_FIELDS: Final = 7  # lat, lon, hold_km, offset_km, bearing, offset_max_km, day
_LAT, _LON, _HOLD, _OFFSET, _BEARING, _OFFSET_MAX, _DAY = range(_FIELDS)
_Row = tuple[float, float, float, float, float, float, int]

# One record as it is written in a saved file: seven plain numbers in square
# brackets. Used to find the records in a file that no longer reads as a
# whole. Each part matches in one way only, so a search is linear in the
# length of the text however the text is damaged.
_NUMBER: Final = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
_ROW_IN_TEXT: Final = re.compile(
    r"\[\s*(?:" + _NUMBER + r"\s*,\s*){6}" + _NUMBER + r"\s*\]"
)


class RandomSource(Protocol):
    """What the draw needs: ``random()`` in [0, 1)."""

    def random(self) -> float:
        """Return the next value."""
        ...


def _checked(value: float, low: float, high: float, what: str) -> float:
    """``value`` as a float, or ``ValueError`` when it is outside ``low..high``."""
    # Booleans are not numbers here. The comparison refuses NaN and infinity,
    # and is made before any conversion: a very long integer cannot be one.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not low <= value <= high
    ):
        raise ValueError(
            f"{what} must be a number between {low:g} and {high:g}, not {value!r}"
        )
    return float(value)


def offset_range_km(radius_km: float) -> tuple[float, float]:
    """The smallest and largest offset that may be drawn for a radius."""
    radius = _checked(radius_km, 0.0, _MAX_KM, "radius_km")
    return (
        max(radius * OFFSET_LOW_PCT / 100.0, OFFSET_LOW_FLOOR_KM),
        max(radius * OFFSET_HIGH_PCT / 100.0, OFFSET_HIGH_FLOOR_KM),
    )


def hold_km(radius_km: float, hysteresis_pct: float) -> float:
    """How far the position may move before the request is recalculated."""
    radius = _checked(radius_km, 0.0, _MAX_KM, "radius_km")
    return radius * _checked(hysteresis_pct, 0.0, 100.0, "hysteresis_pct") / 100.0


def draw_offset(radius_km: float, rng: RandomSource) -> tuple[float, float]:
    """A random offset for the radius: distance in km, bearing in degrees.

    The distance is uniform by area between the two limits, so the true
    position is equally likely anywhere in the ring around the apparent
    centre. Rounded to ten metres and a tenth of a degree, which is how a
    record keeps them.
    """
    low, high = offset_range_km(radius_km)
    distance = sqrt(low * low + _unit(rng) * (high * high - low * low))
    bearing = round(_unit(rng) * 360.0, 1) % 360.0
    return min(max(round(distance, 2), round(low, 2)), round(high, 2)), bearing


def _unit(rng: RandomSource) -> float:
    """The next value of the random source, refused unless it is in [0, 1).

    A source that returned anything else would give an offset that is not a
    number, or one outside the range, and the request would be calculated
    from it with nothing to show the fault.
    """
    value = rng.random()
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0.0 <= value < 1.0
    ):
        raise ValueError(
            f"the random source must return a number from 0 up to 1, not {value!r}"
        )
    return float(value)


def grid_point(lat: float, lon: float) -> tuple[float, float]:
    """The point a record keeps for a place: the middle of its square.

    Within half a square's diagonal of the place, under 1.42 km. Every place
    in a square has the same middle, so a point already kept is kept as it
    is. Written to five decimal places, which holds a record to 48 bytes in
    the file and moves the middle by under a metre.
    """
    step = 180.0 / _GRID_ROWS
    row = min(max(round((lat + 90.0) / step), 0), _GRID_ROWS)
    point_lat = min(max(-90.0 + row * step, -90.0), 90.0)
    # No wider than the side at the row's edge nearer the equator, so no
    # place in the row is further east or west of the middle than half a side.
    edge = max(abs(point_lat) - step / 2.0, 0.0)
    columns = max(1, ceil(360.0 * KM_PER_DEGREE * cos(radians(edge)) / POINT_GRID_KM))
    width = 360.0 / columns
    column = round((lon + 180.0) / width) % columns
    return round(point_lat, 5), round(-180.0 + column * width, 5)


def displaced(
    lat: float, lon: float, distance_km: float, bearing_deg: float
) -> tuple[float, float]:
    """The point ``distance_km`` from a position along a bearing, on a sphere.

    Longitude comes back in -180 to 180.
    """
    phi, theta = radians(lat), radians(bearing_deg)
    delta = distance_km / EARTH_RADIUS_KM
    sin_phi = sin(phi) * cos(delta) + cos(phi) * sin(delta) * cos(theta)
    phi2 = asin(min(1.0, max(-1.0, sin_phi)))
    lam = radians(lon) + atan2(
        sin(theta) * sin(delta) * cos(phi), cos(delta) - sin(phi) * sin(phi2)
    )
    return degrees(phi2), (degrees(lam) + 180.0) % 360.0 - 180.0


@dataclass(frozen=True, slots=True)
class LockRecord:
    """The record in force: where the request is calculated from, and how wide."""

    lat: float  # the middle of the square of the place the offset was drawn for
    lon: float
    hold_km: float  # the record holds while the position is within this
    offset_km: float
    bearing_deg: float
    offset_max_km: float  # the largest offset that could have been drawn

    @property
    def centre(self) -> tuple[float, float]:
        """The apparent centre: the point the zone list is calculated around."""
        return displaced(self.lat, self.lon, self.offset_km, self.bearing_deg)

    def request_radius_km(self, radius_km: float) -> float:
        """The radius to ask about, around ``centre``, to cover ``radius_km``
        around every position this record holds for.

        Built from the largest possible offset, not the one drawn.
        """
        radius = _checked(radius_km, 0.0, _MAX_KM, "radius_km")
        return radius + self.offset_max_km + self.hold_km + SLACK_KM


class LockStore:
    """The lock records of an installation, and the one each entry has in force.

    One store serves every entry in local mode, so that two devices in the
    same house ask from the same centre. Each draws nothing of its own while
    a record is in reach: the record in force for a position is the one whose
    place is nearest, if that is within the asking entry's hold distance. It
    depends on where the device is and not on how it got there, which is what
    makes devices in one place agree. ``owner`` names the entry asking.

    ``seed`` puts a record on each fixed point the installation has, a home
    or a second house, before any device arrives, so that every approach
    ends on the same record. ``claim`` tells the store which entries use it:
    a new record is drawn from the widest offset range any of them has, so
    that it suits them all, and records are remembered unless every one of
    them has that switched off.

    ``lock_for`` is the whole interface during a poll. ``as_dict`` and
    ``from_dict`` carry the store to and from storage, and ``changed`` says
    whether there is anything new to write. One lock guards every method, so
    a call from the executor and one from the event loop cannot interleave,
    and neither can two entries polling at once.
    """

    def __init__(
        self,
        *,
        remember: bool = True,
        max_records: int = MAX_RECORDS,
        rng: RandomSource | None = None,
    ) -> None:
        """An empty store.

        ``remember=False`` keeps only the records in force and the seeded
        ones. It is what a store nobody has claimed goes by; once entries
        have claimed it, their own settings decide.
        """
        if (
            isinstance(max_records, bool)
            or not isinstance(max_records, int)
            or not 1 <= max_records <= MAX_RECORDS
        ):
            raise ValueError(
                f"max_records must be a whole number between 1 and {MAX_RECORDS}, "
                f"not {max_records!r}"
            )
        self._remember = remember
        self._max_records = max_records
        self._rng: RandomSource = rng if rng is not None else secrets.SystemRandom()
        self._data: array[float] = array("d")
        self._cells: dict[tuple[int, int], list[int]] = {}
        self._in_force: dict[str, int] = {}
        self._claims: dict[str, tuple[float, bool]] = {}
        self._seeded: set[tuple[float, float]] = set()
        self._guard = threading.Lock()
        self.changed = False

    def __len__(self) -> int:
        """How many records are kept."""
        with self._guard:
            return len(self._data) // _FIELDS

    # -- the poll -----------------------------------------------------------

    def claim(self, owner: str, *, radius_km: float, remember: bool = True) -> None:
        """Say that an entry uses this store, with its radius and its setting.

        Called when the entry is set up and again when its options change.
        Raises ``ValueError`` for a radius that is not a usable number.
        """
        radius = _checked(radius_km, 0.0, _MAX_KM, "radius_km")
        with self._guard:
            self._claims[_owner(owner)] = (radius, bool(remember))

    def release(self, owner: str) -> None:
        """An entry has stopped using the store for now: it is unloaded.

        Its record in force is kept, so that it is taken up again as it was
        when the entry comes back.
        """
        with self._guard:
            self._claims.pop(_owner(owner), None)

    def forget(self, owner: str) -> bool:
        """An entry is gone for good: drop its claim and its record in force.

        Says whether it held a record in force.
        """
        with self._guard:
            self._claims.pop(_owner(owner), None)
            if self._in_force.pop(_owner(owner), None) is None:
                return False
            self.changed = True
            if not self._remembering():
                self._keep_in_use()
            return True

    def seed(
        self,
        points: Any,
        *,
        today: int,
        spacing_km: float = MIN_HOLD_KM,
    ) -> int:
        """Put a record on each fixed point that has none in reach. Returns how many.

        ``points`` are ``(lat, lon)`` pairs in order of importance, the home
        first. A point with a record within ``spacing_km`` already is left
        to that record, so a house and a garage a few km away share one and
        two houses far apart have one each. Anything in ``points`` that is
        not a position is passed over: the list comes from what a user has
        configured, and one bad entry must not stop a poll. A seeded record
        is in no request until a device is near it.

        A list read whole says which points are seeded: one it leaves out is
        seeded no longer. A list that cannot be read whole, because it is not
        a list, holds an entry that is not a position, or holds more than
        1,000 points, only adds to them: the points seeded before stay
        seeded, so that a store that does not remember keeps the home's
        record while the device is away. Raises ``ValueError`` for a spacing
        that is not a usable number or is longer than 160 km, the longest
        hold a record may keep.
        """
        spacing = _checked(spacing_km, 0.0, _LONGEST_HOLD_KM, "spacing_km")
        day = _day(today)
        placed: list[tuple[float, float]] = []
        try:
            pairs = list(islice(points, _MAX_OWNERS + 1))
        except TypeError:
            pairs = []
            whole = False
        else:
            whole = len(pairs) <= _MAX_OWNERS
        for pair in pairs[:_MAX_OWNERS]:
            try:
                lat, lon = pair
                placed.append(
                    (
                        _checked(lat, -90.0, 90.0, "lat"),
                        _checked(lon, -180.0, 180.0, "lon"),
                    )
                )
            except (TypeError, ValueError):
                whole = False
        made = 0
        with self._guard:
            before = set(self._seeded)
            seeded: set[tuple[float, float]] = set()
            for lat, lon in placed:
                index = self._nearest(lat, lon, spacing, None)
                if index is None:
                    index = self._make(lat, lon, self._widest(0.0), spacing, day)
                    made += 1
                    self.changed = True
                base = index * _FIELDS
                place = (self._data[base + _LAT], self._data[base + _LON])
                seeded.add(place)
                # Known as seeded at once, so that making room for the next
                # one cannot drop it.
                self._seeded.add(place)
            if whole:
                self._seeded = seeded
            if self._seeded != before:
                self.changed = True
        return made

    def lock_for(
        self,
        lat: float,
        lon: float,
        *,
        radius_km: float,
        hysteresis_pct: float,
        today: int,
        min_hold_km: float = 0.0,
        owner: str = _ALONE,
    ) -> LockRecord:
        """The record in force for a position, taking up or making one if needed.

        ``today`` is a day number, any that rises by one a day; it only orders
        records by when they were last used. ``min_hold_km`` is the shortest
        hold the asker may have, ``MIN_HOLD_KM`` in the integration. ``owner``
        names the entry asking, so that each has its own record in force.
        The record returned carries the asker's hold distance, whoever made
        it. Raises ``ValueError`` for a position, radius, percentage, minimum
        or day that is not a usable number.
        """
        lat = _checked(lat, -90.0, 90.0, "lat")
        lon = _checked(lon, -180.0, 180.0, "lon")
        # Rounded up to the ten metres a record keeps, so that the hold the
        # record reports is the one it was chosen by: a position at the edge
        # of the hold is then inside the request radius worked out from it.
        hold = _hundredths_up(
            max(
                hold_km(radius_km, hysteresis_pct),
                _checked(min_hold_km, 0.0, _LONGEST_HOLD_KM, "min_hold_km"),
            )
        )
        day = _day(today)
        who = _owner(owner)
        with self._guard:
            current = self._in_force.get(who)
            index = self._nearest(lat, lon, hold, current)
            if current is None and len(self._in_force) >= _MAX_OWNERS:
                raise ValueError("too many entries hold a record in this store")
            if index is None:
                index = self._make(
                    lat, lon, self._widest(radius_km), hold, day, leaving=who
                )
                current = None  # making room may have renumbered the records
            if index != current:
                self._in_force[who] = index
                self.changed = True
                if not self._remembering():
                    index = self._keep_in_use()[index]
            self._touch(index, day)
            return self._lock(index, hold)

    def _remembering(self) -> bool:
        if not self._claims:
            return self._remember
        return any(remember for _radius, remember in self._claims.values())

    def _widest(self, radius_km: float) -> float:
        """The largest radius among the entries using the store and the asker."""
        return max([radius_km, *(radius for radius, _ in self._claims.values())])

    def _nearest(
        self, lat: float, lon: float, hold: float, current: int | None
    ) -> int | None:
        """The record to use at a position: the nearest within ``hold``, or
        the one in use when no other is nearer by the margin. ``None`` when
        no record reaches. The range a record was drawn from has no say: see
        "Offset ranges" above."""
        data = self._data
        reach = hold + SLACK_KM
        reach_lat = reach / KM_PER_DEGREE
        south, north = floor(lat - reach_lat), floor(lat + reach_lat)
        widest = abs(lat) + reach_lat
        # Near a pole a short distance spans every longitude.
        reach_lon = (
            180.0 if widest >= 89.0 else reach / (KM_PER_DEGREE * cos(radians(widest)))
        )
        if reach_lon >= 180.0:
            columns: list[int] = list(range(-180, 180))
        else:
            west, east = floor(lon - reach_lon), floor(lon + reach_lon)
            columns = sorted({(x + 180) % 360 - 180 for x in range(west, east + 1)})
        best: int | None = None
        best_away = 0.0
        current_away: float | None = None
        for row in range(south, north + 1):
            for column in columns:
                for index in self._cells.get((row, column), ()):
                    base = index * _FIELDS
                    away = haversine_km(lat, lon, data[base + _LAT], data[base + _LON])
                    if away > reach:
                        continue
                    if index == current:
                        current_away = away
                    # Between two at the same distance, the first made.
                    if best is None or (away, index) < (best_away, best):
                        best, best_away = index, away
        if current_away is not None and current_away - best_away < SWITCH_MARGIN_KM:
            return current
        return best

    def _make(
        self,
        lat: float,
        lon: float,
        radius_km: float,
        hold: float,
        day: int,
        *,
        leaving: str | None = None,
    ) -> int:
        _low, high = offset_range_km(radius_km)
        # Drawn before anything is discarded: if the draw fails, the store is
        # as it was.
        distance, bearing = draw_offset(radius_km, self._rng)
        point_lat, point_lon = grid_point(lat, lon)
        self._append(
            (
                point_lat,
                point_lon,
                round(hold, 2),
                distance,
                bearing,
                round(high, 2),
                day,
            )
        )
        index = len(self._data) // _FIELDS - 1
        if index + 1 > self._max_records:
            index = self._evict(keep=index, leaving=leaving)
        return index

    def _keep_in_use(self) -> dict[int, int]:
        """Drop every record that is neither in force nor seeded.

        What a store that does not remember keeps. Returns where each record
        kept has moved to.
        """
        data = self._data
        count = len(data) // _FIELDS
        wanted = set(self._in_force.values())
        kept = [
            i
            for i in range(count)
            if i in wanted
            or (data[i * _FIELDS + _LAT], data[i * _FIELDS + _LON]) in self._seeded
        ]
        moved = {old: new for new, old in enumerate(kept)}
        if len(kept) != count:
            self._rebuild(kept)
            self.changed = True
        return moved

    def _rebuild(self, kept: list[int]) -> None:
        """Keep the records at these indexes, in this order, and renumber."""
        rows = [self._row(i) for i in kept]
        moved = {old: new for new, old in enumerate(kept)}
        in_force = {who: moved[i] for who, i in self._in_force.items() if i in moved}
        self._clear()
        for row in rows:
            self._append(row)
        self._in_force = in_force

    def _append(self, record: _Row) -> None:
        index = len(self._data) // _FIELDS
        self._data.extend(record)
        key = (floor(record[_LAT]), floor(record[_LON]))
        self._cells.setdefault(key, []).append(index)

    def _clear(self) -> None:
        self._data = array("d")
        self._cells = {}
        self._in_force = {}

    def _evict(self, *, keep: int, leaving: str | None = None) -> int:
        """Drop the records unused for longest; return ``keep``'s new index.

        Never ``keep``, a seeded record, or a record in force for any entry
        other than ``leaving``, which is the one moving on to ``keep``.
        """
        data = self._data
        count = len(data) // _FIELDS
        target = max(1, self._max_records - max(1, self._max_records // 20))
        oldest_first = sorted(range(count), key=lambda i: (data[i * _FIELDS + _DAY], i))
        held = {i for who, i in self._in_force.items() if who != leaving} | {keep}
        if self._seeded:
            held |= {
                i
                for i in range(count)
                if (data[i * _FIELDS + _LAT], data[i * _FIELDS + _LON]) in self._seeded
            }
        dropped: set[int] = set()
        for index in oldest_first:
            if count - len(dropped) <= target:
                break
            if index not in held:
                dropped.add(index)
        survivors = [i for i in range(count) if i not in dropped]
        self._rebuild(survivors)
        return survivors.index(keep)

    def _row(self, index: int) -> _Row:
        base = index * _FIELDS
        data = self._data
        return (
            data[base + _LAT],
            data[base + _LON],
            data[base + _HOLD],
            data[base + _OFFSET],
            data[base + _BEARING],
            data[base + _OFFSET_MAX],
            int(data[base + _DAY]),
        )

    def _touch(self, index: int, day: int) -> None:
        position = index * _FIELDS + _DAY
        if self._data[position] != day:
            self._data[position] = day
            self.changed = True

    def _lock(self, index: int, hold: float) -> LockRecord:
        row = self._data[index * _FIELDS : (index + 1) * _FIELDS]
        return LockRecord(
            row[_LAT],
            row[_LON],
            round(hold, 2),
            row[_OFFSET],
            row[_BEARING],
            row[_OFFSET_MAX],
        )

    # -- storage ------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        """The store as plain JSON data. Marks it as written."""
        with self._guard:
            data = self._data
            records = [
                [*data[base : base + _DAY], int(data[base + _DAY])]
                for base in range(0, len(data), _FIELDS)
            ]
            self.changed = False
            return {
                "version": STORE_VERSION,
                "current": self._in_force.get(_ALONE),
                "in_force": {
                    who: index
                    for who, index in sorted(self._in_force.items())
                    if who != _ALONE
                },
                "seeded": sorted(
                    index
                    for index in range(len(data) // _FIELDS)
                    if (data[index * _FIELDS + _LAT], data[index * _FIELDS + _LON])
                    in self._seeded
                ),
                "records": records,
            }

    @classmethod
    def from_dict(
        cls,
        stored: Any,
        *,
        remember: bool = True,
        max_records: int = MAX_RECORDS,
        rng: RandomSource | None = None,
    ) -> tuple[LockStore, str | None]:
        """A store from what ``as_dict`` returned, and a report of anything refused.

        The data comes from a file, so it is taken to be anything at all, and
        nothing in it makes this raise. A record that could not have been
        made by this module is left out and the rest are kept, since each
        record kept is one place that will not be drawn again. The second
        value is ``None`` when everything was accepted, and otherwise says
        what was not; the caller logs it, so that a damaged file is reported
        and not passed over.
        """
        store = cls(remember=remember, max_records=max_records, rng=rng)
        if stored is None:
            return store, None
        version = stored.get("version") if isinstance(stored, dict) else None
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version != STORE_VERSION
        ):
            return (
                store,
                "not a lock record store of a version this reads; starting empty",
            )
        rows = stored.get("records")
        if not isinstance(rows, list):
            return store, "it holds no list of records; starting empty"
        refused = 0
        kept_at: dict[int, int] = {}
        for position, row in enumerate(rows[: store._max_records]):
            record = _record(row)
            if record is None:
                refused += 1
                continue
            # A file written before records were kept to their square holds
            # the place itself: it is kept to the square now, and written so.
            point = grid_point(record[_LAT], record[_LON])
            if point != record[:2]:
                record = (*point, *record[2:])
                store.changed = True
            kept_at[position] = len(store._data) // _FIELDS
            store._append(record)
        over = max(0, len(rows) - store._max_records)
        lost_current = False
        named = stored.get("in_force")
        holders: list[tuple[str, Any]] = [(_ALONE, stored.get("current"))]
        if isinstance(named, dict):
            holders += [
                (who, index)
                for who, index in list(named.items())[:_MAX_OWNERS]
                if isinstance(who, str) and who != _ALONE and len(who) <= 64
            ]
        elif named is not None:
            lost_current = True
        for who, current in holders:
            if (
                isinstance(current, int)
                and not isinstance(current, bool)
                and current in kept_at
            ):
                store._in_force[who] = kept_at[current]
            elif current is not None:
                lost_current = True
        seeded = stored.get("seeded")
        if isinstance(seeded, list):
            for position in seeded[: store._max_records]:
                if (
                    isinstance(position, int)
                    and not isinstance(position, bool)
                    and position in kept_at
                ):
                    base = kept_at[position] * _FIELDS
                    store._seeded.add(
                        (store._data[base + _LAT], store._data[base + _LON])
                    )
        # Remembering was switched off since this was written: keep the
        # records in force and the seeded ones, and nothing else.
        if not remember and len(store._keep_in_use()) < len(kept_at):
            store.changed = True
        problems = []
        if refused:
            problems.append(f"{refused} unreadable record(s) left out")
        if over:
            problems.append(
                f"{over} record(s) beyond the limit of {store._max_records} left out"
            )
        if lost_current:
            problems.append(
                "a record in force could not be read, so one will be taken up or drawn"
            )
        if problems:
            store.changed = True
            return store, "; ".join(problems)
        return store, None

    @classmethod
    def salvage(
        cls,
        text: Any,
        *,
        remember: bool = True,
        max_records: int = MAX_RECORDS,
        rng: RandomSource | None = None,
    ) -> tuple[LockStore, str]:
        """A store from the text of a saved file that no longer reads as one.

        For a file that was cut short, overwritten in part, or damaged so
        that it is no longer the document ``as_dict`` returned. Every record
        still written whole in the text is found and put through the checks
        ``from_dict`` makes, in the order of the text, which is the order
        the records were made in. Nothing in the text makes this raise. No
        record is in force afterwards: which one was cannot be told from
        the pieces, and the next position takes up the first made that
        reaches it, as it would have. The second value says how many
        records were recovered, for the log.
        """
        rows: list[Any] = []
        if isinstance(text, str):
            for found in _ROW_IN_TEXT.finditer(text):
                try:
                    rows.append(json.loads(found.group()))
                except (ValueError, RecursionError):
                    continue  # a number too long to read
        store, problem = cls.from_dict(
            {"version": STORE_VERSION, "current": None, "records": rows},
            remember=remember,
            max_records=max_records,
            rng=rng,
        )
        store.changed = True
        report = (
            "the file does not read as it was written; "
            f"{len(store)} record(s) recovered from it"
        )
        return store, f"{report}; {problem}" if problem else report


def _hundredths_up(value: float) -> float:
    """``value`` rounded up to two decimal places.

    Rounded to six places first, so that a value a float stores a hair above
    a whole number of hundredths is not taken up to the next one.
    """
    return ceil(round(value * 100.0, 6)) / 100.0


def _owner(owner: Any) -> str:
    """The name an entry is known by, or ``ValueError`` when it is not one."""
    if not isinstance(owner, str) or len(owner) > 64:
        raise ValueError(f"owner must be a short string, not {owner!r}")
    return owner


def _day(today: Any) -> int:
    day = int(_checked(today, 0, _MAX_DAY, "today"))
    if day != today:
        raise ValueError(f"today must be a whole number, not {today!r}")
    return day


def _record(row: Any) -> _Row | None:
    """One stored record, or ``None`` when it is not one that could have been made.

    Seven numbers within their limits is not enough. A record whose offset is
    smaller than any that could have been drawn is refused: a damaged file of
    zeros reads as a record with no offset, and used as it stands it would
    put the request on the true position, with no error to show for it. A
    hold longer than the radius the record's offset limit belongs to is
    refused for the same reason: it would keep one record in force over any
    distance.
    """
    if not isinstance(row, list) or len(row) != _FIELDS:
        return None
    for value in row:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
    lat, lon, hold, offset, bearing, offset_max, day = row
    # Each comparison is false for NaN and for the infinities, and none
    # converts its value, so an integer too long for a float is refused too.
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if not (0.0 <= hold <= _MAX_KM and 0.0 <= offset <= offset_max <= _MAX_KM):
        return None
    if not (0.0 <= bearing <= 360.0 and 0 <= day <= _MAX_DAY and day == int(day)):
        return None
    if offset_max < round(OFFSET_HIGH_FLOOR_KM, 2):
        return None
    # The smallest offset is a fixed share of the largest at every radius, and
    # the radius is the largest offset over that share. The margins are the
    # rounding of the stored figures.
    if offset < round(offset_max * OFFSET_LOW_PCT / OFFSET_HIGH_PCT, 2) - 0.01:
        return None
    if hold > offset_max * 100.0 / OFFSET_HIGH_PCT + 0.05:
        return None
    return (
        float(lat),
        -180.0 if lon == 180.0 else float(lon),
        float(hold),
        float(offset),
        float(bearing),
        float(offset_max),
        int(day),
    )
