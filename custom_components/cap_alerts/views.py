"""REST views for externalized alert geometry (RFC §2.4).

One shape by ref, and every live shape of a config entry as one collection
(issue #489). Both need Home Assistant auth, as every view does by default.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from aiohttp import hdrs, web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import HomeAssistantView

from .const import DOMAIN
from .coordinator import alert_entity_lookup
from .geometry_store import GeometryStore
from .model import CAPAlert


def _feature_collection(ref: str, geometry: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": geometry,
                "properties": {"ref": ref},
            }
        ],
    }


class CapAlertsGeometryView(HomeAssistantView):
    """Serve geometry by ref as a GeoJSON FeatureCollection."""

    url = "/api/cap_alerts/geometry/{geometry_ref}"
    name = "api:cap_alerts:geometry"

    def __init__(self, store: GeometryStore) -> None:
        self._store = store

    async def get(self, request: web.Request, geometry_ref: str) -> web.Response:
        geom = await self._store.get(geometry_ref)
        if geom is None:
            return self.json_message("Not found", status_code=404)
        return self.json(_feature_collection(geometry_ref, geom))


# What a collection feature says about its alert: facts under the names the
# alert entity's attributes use, each left out when empty. No styling: the
# map picks its colors.
_COLLECTION_PROPERTIES: tuple[str, ...] = (
    "provider",
    "event",
    "headline",
    "severity",
    "severity_normalized",
    "onset",
    "expires",
)


def _flat_parameters(parameters: dict[str, Any] | None) -> dict[str, Any]:
    """A source's own parameters as properties of their own, one value each.

    Not every map colors from severity. A source has its own scheme, and its
    inputs are in ``parameters`` under the source's own names: ECCC's
    ``layer:EC-MSC-SMC:1.1:Colour``, a GDACS ``alertlevel``, an Australian
    ``AlertLevel``, a MeteoAlarm ``awareness_level``. A map overlay picks a
    color by matching one top-level string property against the values its
    user listed (weather-radar-card's ``color_property`` and ``color_map``),
    so a nested object is out of its reach and prints as ``[object Object]``
    in a popup. Each parameter with a single value therefore goes out flat.
    NWS publishes every parameter as a one-element list; those unwrap to the
    value. A parameter with several values, or a structure, has no single
    value to match and is left to the entity's ``parameters`` attribute.
    """
    flat: dict[str, Any] = {}
    for name, value in (parameters or {}).items():
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if isinstance(value, (str, int, float, bool)) and value != "":
            flat[str(name)] = value
    return flat


@dataclass(frozen=True, slots=True)
class _Collection:
    """One entry's collection as last built: what it was built from, and the
    bytes."""

    key: tuple[tuple[str, ...], ...]
    etag: str
    body: bytes


def _dump_collection(features: list[dict[str, Any]]) -> bytes:
    return json.dumps(
        {"type": "FeatureCollection", "features": features}, separators=(",", ":")
    ).encode()


class CapAlertsCollectionView(HomeAssistantView):
    """Every live alert shape of one config entry, as one FeatureCollection.

    A map that draws a location's alerts otherwise reads each alert entity's
    ``geometry_ref`` and makes one request per alert. Here it makes one, to a
    URL that stays the same while the alerts come and go.

    ``feature.id`` is the alert id, which stays put when the shape under it
    changes; the ref does not (issue #357). An alert with no shape, or one
    whose shape the store has evicted, has no feature: there is nothing to
    draw.

    The body is the sum of the entry's shapes, so the store's per-entry
    budget bounds it. It is built once for each distinct set of alerts, shapes
    and properties, off the event loop, and kept: the heaviest entry measured
    holds 1.65 MB of polygons, and serializing that on every request is not a
    cost to put on a Yellow. ``ETag`` names that set, so a poll of an unchanged
    entry is a 304 with no body. The answer is never a redirect.
    """

    url = "/api/cap_alerts/geometry/entry/{entry_id}"
    name = "api:cap_alerts:geometry:entry"

    def __init__(self, hass: HomeAssistant, store: GeometryStore) -> None:
        self._hass = hass
        self._store = store
        self._built: dict[str, _Collection] = {}

    def forget(self, entry_id: str) -> None:
        """Drop the body kept for an entry that has been unloaded."""
        self._built.pop(entry_id, None)

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        entry = self._hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            self.forget(entry_id)
            return self.json_message("Not found", status_code=404)
        coordinator = entry.runtime_data
        alerts: list[CAPAlert] = [
            a
            for a in (coordinator.data or {}).values()
            if a.geometry_ref and self._store.has(a.geometry_ref)
        ]
        entity_id_of = alert_entity_lookup(
            self._hass, entry_id, coordinator.provider.name
        )
        rows = [(a, entity_id_of(a.id) or "") for a in alerts]
        key = tuple(
            (
                a.id,
                a.geometry_ref,
                entity_id,
                *(str(getattr(a, name)) for name in _COLLECTION_PROPERTIES),
                repr(a.parameters),
            )
            for a, entity_id in rows
        )
        built = self._built.get(entry_id)
        if built is None or built.key != key:
            features = []
            for a, entity_id in rows:
                geometry = await self._store.get(a.geometry_ref)
                if geometry is None:  # evicted since the check above
                    continue
                # Our own names last, so one of them is never a parameter's.
                properties = _flat_parameters(a.parameters) | {
                    name: value
                    for name in _COLLECTION_PROPERTIES
                    if (value := getattr(a, name))
                }
                if entity_id:
                    properties["entity_id"] = entity_id
                features.append(
                    {
                        "type": "Feature",
                        "id": a.id,
                        "geometry": geometry,
                        "properties": properties,
                    }
                )
            digest = hashlib.sha256(repr(key).encode()).hexdigest()[:16]
            built = _Collection(
                key,
                f'"{digest}"',
                await self._hass.async_add_executor_job(_dump_collection, features),
            )
            self._built[entry_id] = built
        headers = {hdrs.ETAG: built.etag, hdrs.CACHE_CONTROL: "private, no-cache"}
        if request.headers.get(hdrs.IF_NONE_MATCH) == built.etag:
            return web.Response(status=304, headers=headers)
        return web.Response(
            body=built.body, content_type="application/geo+json", headers=headers
        )
