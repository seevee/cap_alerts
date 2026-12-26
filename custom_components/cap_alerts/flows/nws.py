"""NWS setup and reconfigure steps, and the options of its lookup mode.

An entry located by coordinates or by a tracker is asked one more question
after its location: what Home Assistant should ask the National Weather
Service (#316). Either the exact position on every poll, or the zones around
an offset position, with the alerts placed here (local mode,
``providers/nws_local.py``). The question comes before the position is
checked, because the check of the first answer is itself a request that
carries the position. An entry configured by zone already asks by zone and
is not asked.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import PERCENTAGE, UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)
from homeassistant.util.unit_conversion import DistanceConverter

from ..const import (
    CONF_GPS_LOC,
    CONF_HYSTERESIS_PCT,
    CONF_LOCAL_ZONES,
    CONF_PROVIDER,
    CONF_RADIUS_KM,
    CONF_REMEMBER_LOCKS,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    DEFAULT_HYSTERESIS_PCT,
    DEFAULT_RADIUS_KM,
)
from ..providers.nws_local import async_local_scope_error
from ..schema import vol
from .common import (
    OptionsSchema,
    PendingOptionsFlow,
    ScopedEntryFlowMixin,
    _gps_schema,
    _home_gps,
    _tracker_schema,
    _validate_gps,
)

_ZONE_RE = re.compile(r"^[A-Za-z]{2}[CZ]\d{3}(,[A-Za-z]{2}[CZ]\d{3})*$")


def _validate_zone(value: str) -> tuple[str, str | None]:
    """Validate zone ID(s). Returns (cleaned, error_key_or_None)."""
    cleaned = value.strip().upper()
    if not _ZONE_RE.match(cleaned):
        return value, "invalid_zone"
    return cleaned, None


class NWSFlowMixin(ScopedEntryFlowMixin):
    """NWS steps, mixed into the domain's flow handler.

    Subclasses ``ConfigFlow`` without a ``domain`` so nothing registers here —
    only the composed handler in ``__init__.py`` claims the domain.
    """

    # The location a form collected, held until the lookup question is
    # answered, and the error that answer's check found, for the form the
    # flow goes back to: a menu has nowhere to show one.
    _nws_scope: dict[str, Any] | None = None
    _nws_error: str | None = None

    # ── NWS setup ──

    async def async_step_nws(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """NWS location type menu."""
        return self.async_show_menu(
            step_id="nws",
            # "user" is the back edge: a menu option's id dispatches to
            # ``async_step_<id>``, and nothing requires it to point forward
            # (issue #140). Last, so forward actions keep the prominent slots.
            menu_options=["nws_zone", "nws_gps_loc", "nws_gps_tracker", "user"],
        )

    async def async_step_nws_zone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            zone_id, err = _validate_zone(user_input[CONF_ZONE_ID])
            if err:
                errors["base"] = err
            else:
                data = {CONF_PROVIDER: "nws", CONF_ZONE_ID: zone_id}
                if err := await self._async_validate_scope(data):
                    errors["base"] = err
                else:
                    return await self._async_create_scoped_entry(data)
        return self.async_show_form(
            step_id="nws_zone",
            data_schema=vol.Schema({vol.Required(CONF_ZONE_ID): str}),
            errors=errors,
        )

    async def async_step_nws_gps_loc(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = self._nws_take_error()
        if user_input is not None:
            gps, err = _validate_gps(user_input[CONF_GPS_LOC])
            if err:
                errors["base"] = err
            else:
                # Not checked with NWS here: that request carries the
                # position, and the next step asks whether to send it.
                self._nws_scope = {CONF_PROVIDER: "nws", CONF_GPS_LOC: gps}
                return await self.async_step_nws_lookup()
        return self.async_show_form(
            step_id="nws_gps_loc",
            data_schema=_gps_schema(
                self._nws_entered(CONF_GPS_LOC) or _home_gps(self.hass)
            ),
            errors=errors,
        )

    async def async_step_nws_gps_tracker(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = self._nws_take_error()
        if user_input is not None:
            self._nws_scope = {
                CONF_PROVIDER: "nws",
                CONF_TRACKER_ENTITY: user_input[CONF_TRACKER_ENTITY],
            }
            return await self.async_step_nws_lookup()
        return self.async_show_form(
            step_id="nws_gps_tracker",
            data_schema=_tracker_schema(self._nws_entered(CONF_TRACKER_ENTITY)),
            errors=errors,
        )

    # ── NWS lookup mode (#316) ──

    def _nws_take_error(self) -> dict[str, str]:
        """The error a lookup answer's check left for this form, once."""
        error, self._nws_error = self._nws_error, None
        return {"base": error} if error else {}

    def _nws_entered(self, key: str) -> str | None:
        """What the form was last given, so that going back to it keeps it."""
        return (self._nws_scope or {}).get(key)

    def _nws_held_scope(self) -> dict[str, Any]:
        """The location the lookup question is about."""
        if self._nws_scope is None:  # pragma: no cover - a step reached out of order
            raise RuntimeError("the NWS lookup question has no location to ask about")
        return dict(self._nws_scope)

    async def _async_nws_lookup_error(
        self, data: Mapping[str, Any], *, local: bool, options: Mapping[str, Any]
    ) -> str | None:
        """Check a location the way its lookup mode will ask about it.

        Asking by position, NWS says whether it serves the point. Asking by
        region, the same is worked out against the zone dataset on this
        system, and nothing is sent.
        """
        if local:
            return await async_local_scope_error(self.hass, data, options)
        if data.get(CONF_GPS_LOC):
            return await self._async_validate_scope(data)
        return None

    async def async_step_nws_lookup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """What to ask NWS: the position, or the region around it."""
        return self.async_show_menu(
            step_id="nws_lookup",
            menu_options=["nws_lookup_point", "nws_lookup_region", "nws"],
        )

    async def async_step_nws_lookup_point(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_nws_create(local=False)

    async def async_step_nws_lookup_region(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_nws_create(local=True)

    async def _async_nws_create(self, *, local: bool) -> ConfigFlowResult:
        data = self._nws_held_scope()
        if err := await self._async_nws_lookup_error(data, local=local, options={}):
            self._nws_error = err
            if data.get(CONF_GPS_LOC):
                return await self.async_step_nws_gps_loc()
            return await self.async_step_nws_gps_tracker()
        return await self._async_create_scoped_entry(
            data, {CONF_LOCAL_ZONES: True} if local else None
        )

    # ── NWS reconfigure ──

    async def async_step_reconfigure_nws(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="reconfigure_nws",
            menu_options=[
                "reconfigure_nws_zone",
                "reconfigure_nws_gps_loc",
                "reconfigure_nws_gps_tracker",
                "reconfigure",
            ],
        )

    async def async_step_reconfigure_nws_zone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            zone_id, err = _validate_zone(user_input[CONF_ZONE_ID])
            if err:
                errors["base"] = err
            else:
                new_data = {CONF_PROVIDER: "nws", CONF_ZONE_ID: zone_id}
                if err := await self._async_validate_scope(new_data):
                    errors["base"] = err
                else:
                    return await self._async_update_scoped_entry(entry, new_data)
        return self.async_show_form(
            step_id="reconfigure_nws_zone",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ZONE_ID, default=entry.data.get(CONF_ZONE_ID, "")
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure_nws_gps_loc(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = self._nws_take_error()
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            gps, err = _validate_gps(user_input[CONF_GPS_LOC])
            if err:
                errors["base"] = err
            else:
                self._nws_scope = {CONF_PROVIDER: "nws", CONF_GPS_LOC: gps}
                return await self.async_step_reconfigure_nws_lookup()
        return self.async_show_form(
            step_id="reconfigure_nws_gps_loc",
            data_schema=_gps_schema(
                self._nws_entered(CONF_GPS_LOC)
                or entry.data.get(CONF_GPS_LOC)
                or _home_gps(self.hass)
            ),
            errors=errors,
        )

    async def async_step_reconfigure_nws_gps_tracker(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = self._nws_take_error()
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            self._nws_scope = {
                CONF_PROVIDER: "nws",
                CONF_TRACKER_ENTITY: user_input[CONF_TRACKER_ENTITY],
            }
            return await self.async_step_reconfigure_nws_lookup()
        return self.async_show_form(
            step_id="reconfigure_nws_gps_tracker",
            data_schema=_tracker_schema(
                default=self._nws_entered(CONF_TRACKER_ENTITY)
                or entry.data.get(CONF_TRACKER_ENTITY, "")
            ),
            errors=errors,
        )

    async def async_step_reconfigure_nws_lookup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The lookup question again: a new location is a new answer to it."""
        return self.async_show_menu(
            step_id="reconfigure_nws_lookup",
            menu_options=[
                "reconfigure_nws_lookup_point",
                "reconfigure_nws_lookup_region",
                "reconfigure_nws",
            ],
        )

    async def async_step_reconfigure_nws_lookup_point(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_nws_update(local=False)

    async def async_step_reconfigure_nws_lookup_region(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._async_nws_update(local=True)

    async def _async_nws_update(self, *, local: bool) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        data = self._nws_held_scope()
        # The other options stay as they are; the radius is part of what the
        # region check asks, so a position is checked at the radius in force.
        options = {k: v for k, v in entry.options.items() if k != CONF_LOCAL_ZONES}
        if local:
            options[CONF_LOCAL_ZONES] = True
        if err := await self._async_nws_lookup_error(
            data, local=local, options=options
        ):
            self._nws_error = err
            if data.get(CONF_GPS_LOC):
                return await self.async_step_reconfigure_nws_gps_loc()
            return await self.async_step_reconfigure_nws_gps_tracker()
        return await self._async_update_scoped_entry(entry, data, options)


# ---------------------------------------------------------------------------
# Options: the lookup mode and what goes with it (#316)
# ---------------------------------------------------------------------------

# The radius as the form shows it, in the instance's unit of length. It is
# stored as ``radius_km``: every distance in the code is in kilometres.
CONF_RADIUS = "radius"
# Above this the form asks again before saving, with the cost stated, and
# above the ceiling it refuses. Both are the form's rules: the provider takes
# any radius. 400 km is the widest measured (1 to 11 requests a poll,
# 2026-12-01), and 200 km is where one request stops being the usual case.
WIDE_RADIUS_KM = 200.0
MAX_RADIUS_KM = 400.0
# The step that asks again.
WIDE_RADIUS_STEP = "nws_wide_radius"


def _length_unit(hass: HomeAssistant) -> str:
    """Miles on an instance set to them, kilometres on every other."""
    if hass.config.units.length_unit == UnitOfLength.MILES:
        return UnitOfLength.MILES
    return UnitOfLength.KILOMETERS


def _shown(hass: HomeAssistant, km: float) -> float:
    """A distance in kilometres as the form shows it."""
    unit = _length_unit(hass)
    return round(DistanceConverter.convert(km, UnitOfLength.KILOMETERS, unit), 1)


def _stored_number(options: Mapping[str, Any], key: str, default: float) -> float:
    """A stored number, or the default when what is stored is not one."""
    value = options.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value) if math.isfinite(value) else default


def _entered_km(hass: HomeAssistant, user_input: Mapping[str, Any]) -> float | None:
    """The radius a form was given, in kilometres; ``None`` if it gave none.

    Raises ``ValueError`` for anything that is not zero or a positive number.
    """
    radius = user_input.get(CONF_RADIUS)
    if radius is None:
        return None
    if (
        isinstance(radius, bool)
        or not isinstance(radius, (int, float))
        or not math.isfinite(radius)
        or radius < 0
    ):
        raise ValueError("not a radius")
    km = DistanceConverter.convert(
        float(radius), _length_unit(hass), UnitOfLength.KILOMETERS
    )
    return round(km, 3)


def _places_by_position(entry: ConfigEntry) -> bool:
    """Whether the entry is located by coordinates or a tracker, not by zone."""
    data = entry.data
    return not data.get(CONF_ZONE_ID) and bool(
        data.get(CONF_GPS_LOC) or data.get(CONF_TRACKER_ENTITY)
    )


def options_schema(hass: HomeAssistant, entry: ConfigEntry) -> OptionsSchema:
    """The lookup-mode fields, for an entry located by coordinates or a tracker.

    An entry configured by zone already asks by zone and gets none. A fixed
    location does not move, so it gets the switch and the radius only: the
    hysteresis and the remembering of lock records are for trackers.
    """
    if not _places_by_position(entry):
        return {}
    options = entry.options
    unit = _length_unit(hass)
    schema: OptionsSchema = {
        vol.Optional(
            CONF_LOCAL_ZONES, default=bool(options.get(CONF_LOCAL_ZONES, False))
        ): bool,
        vol.Optional(
            CONF_RADIUS,
            default=_shown(
                hass, _stored_number(options, CONF_RADIUS_KM, DEFAULT_RADIUS_KM)
            ),
        ): NumberSelector(
            NumberSelectorConfig(
                min=0,
                step="any",
                mode=NumberSelectorMode.BOX,
                unit_of_measurement=unit,
            )
        ),
    }
    if entry.data.get(CONF_TRACKER_ENTITY):
        schema[
            vol.Optional(
                CONF_HYSTERESIS_PCT,
                default=_stored_number(
                    options, CONF_HYSTERESIS_PCT, DEFAULT_HYSTERESIS_PCT
                ),
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0,
                max=100,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement=PERCENTAGE,
            )
        )
        schema[
            vol.Optional(
                CONF_REMEMBER_LOCKS,
                default=bool(options.get(CONF_REMEMBER_LOCKS, True)),
            )
        ] = bool
    return schema


async def async_validate_options(
    hass: HomeAssistant, entry: ConfigEntry, user_input: Mapping[str, Any]
) -> str | None:
    """Refuse a radius that is not one, and the region lookup where it cannot run.

    The region lookup never falls back to asking by position, so an entry
    switched to it without the zone dataset, or at a position the dataset
    places nowhere, would fail every poll. Only the switch being turned on is
    checked: the form submits every field, and checking one that did not
    change would lock an entry whose dataset has gone out of its other
    options.
    """
    try:
        km = _entered_km(hass, user_input)
    except ValueError:
        return "invalid_radius"
    if km is not None and km > MAX_RADIUS_KM:
        return "radius_too_wide"
    turned_on = bool(user_input.get(CONF_LOCAL_ZONES)) and not entry.options.get(
        CONF_LOCAL_ZONES
    )
    if turned_on:
        reach = DEFAULT_RADIUS_KM if km is None else km
        return await async_local_scope_error(hass, entry.data, {CONF_RADIUS_KM: reach})
    return None


def prepare_options(
    hass: HomeAssistant, entry: ConfigEntry, data: dict[str, Any]
) -> str | None:
    """Turn the form's radius into the stored one, and name the step to ask again.

    Called on a submission that passed validation, with the options about to
    be saved. A radius newly set above ``WIDE_RADIUS_KM`` goes to the step
    that states what it costs; one already in force is not asked about again.
    """
    if CONF_RADIUS not in data:
        return None
    km = _entered_km(hass, data)
    del data[CONF_RADIUS]
    if km is None:  # pragma: no cover - the form always submits the field
        return None
    data[CONF_RADIUS_KM] = km
    before = _stored_number(entry.options, CONF_RADIUS_KM, DEFAULT_RADIUS_KM)
    return WIDE_RADIUS_STEP if km > WIDE_RADIUS_KM and km != before else None


class NWSOptionsFlowMixin(PendingOptionsFlow):
    """The step of the options flow that asks again about a wide radius."""

    async def async_step_nws_wide_radius(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        pending = self._pending_options or {}
        km = _stored_number(pending, CONF_RADIUS_KM, DEFAULT_RADIUS_KM)
        unit = _length_unit(self.hass)
        return self.async_show_menu(
            step_id=WIDE_RADIUS_STEP,
            menu_options=["nws_wide_radius_keep", "init"],
            description_placeholders={
                "radius": f"{_shown(self.hass, km):g} {unit}",
                "usual": f"{_shown(self.hass, WIDE_RADIUS_KM):g} {unit}",
            },
        )

    async def async_step_nws_wide_radius_keep(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._async_save_pending()
