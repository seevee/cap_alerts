# A failed fetch looks four different ways across thirteen alert integrations

| | |
| :-- | :-- |
| Supports | RFC §3.3 (legacy weather alert sensors); bears on §2.5 (a restart shows the last state, flagged stale) |
| Source | The update path of thirteen Home Assistant alert integrations, core and custom, and the two libraries two of them delegate to |
| Sample | Every integration [weather_alerts_card](https://github.com/seevee/weather_alerts_card) reads, other than this one |
| Observed | 2026-12-03: code read at the versions in the table below; one live outage on nws_alerts 6.9.1 |
| Reproduce | one-time capture (the live outage); the code rows re-derive from the named versions with the commands at the end |

The question put to each: the upstream did not answer (timeout, connection
error, HTTP 5xx). What does the entity that carries the alerts look like to a
consumer on the next state write?

| Outcome | Integrations | What a dashboard shows |
| :-- | :-- | :-- |
| Goes `unavailable` | MeteoAlarm, DWD, NINA, Environment Canada (core), Environment Canada (HACS fork), PirateWeather, MSN Weather, MeteoSwiss, NWS Alerts 6.9+ on a device tracker entry | a broken source |
| Holds the last data, stays available, says nothing | Bureau of Meteorology, BoM Australia, INMET | the last alerts, for as long as the outage lasts |
| Holds the last data, stays available, reports on a sibling entity | NWS Alerts 6.9+ on a zone or GPS entry | the last alerts; the outage is on a diagnostic binary sensor |
| Removes every alert entity | NSW Rural Fire Service Feed | no incidents |

| Integration | Version read | Where the outcome is decided |
| :-- | :-- | :-- |
| `meteoalarm` (core) | 2026.12.0b2 | `coordinator.py`, `_async_update_data` raises `UpdateFailedUnreachable`; the binary sensor is a `CoordinatorEntity` |
| `dwd_weather_warnings` (core) | 2026.12.0b2, `dwdwfsapi` 1.2.0 | `sensor.py`, `available` returns `coordinator.api.data_valid`; the library sets it `False` when the query returns nothing or raises |
| `nina` (core) | 2026.12.0b2 | `coordinator.py` raises `UpdateFailed` on `ApiError`; entities derive from `CoordinatorEntity` |
| `environment_canada` (core) | 2026.12.0b2 | `coordinator.py` raises `UpdateFailed` on `ECWeatherUpdateFailed` |
| `environment_canada` (HACS fork) | `adcc537` (2026-11-28), read on GitHub | same shape as core |
| `pirateweather` | 1.9.5 | `weather_update_coordinator.py` raises `UpdateFailed` on `ClientError` or `TimeoutError` |
| `msn_weather` | `fcaa58e` (2026-11-17), read on GitHub | `coordinator.py` raises `UpdateFailed` on `MsnWeatherError` from the main fetch |
| `swissweather` | 1.4.0 | `coordinator.py` raises `UpdateFailed` when the forecast fetch, which carries the warnings, fails |
| `bureau_of_meteorology` | 1.4.3 | `PyBoM/collector.py`, `async_update` catches every exception; `_fetch_with_retry` returns nothing on failure and the previous `warnings_data` stays |
| `ha_bom_australia` | 1.6.7 | `PyBoM/collector.py`, same shape |
| `inmet` | manifest 0.0.1, as installed 2026-12-03 | `feed_manager.py`, `_fetch_data` returns `None` on a non-200 or a `ClientError`, and `update` does nothing without a payload; a timeout is not caught and leaves `update` as an exception before the alerts are touched |
| `nws_alerts` | 6.9.1 (release tag; the manifest reads 6.7.3) | `entity.py`, `available` returns `True`; `sensor.py` overrides it for a device tracker entry and returns `coordinator.last_update_success`; `binary_sensor.py` reports the same value |
| `nsw_rural_fire_service_feed` (core) | 2026.12.0b2, `aio_geojson_client` 2026.6.0 | the library's `feed_manager.py`, `_update_internal`, removes all entities on any status other than OK |

## The five that do not go unavailable, in their own words

`aio_geojson_client` 2026.6.0, `feed_manager.py`, `_update_internal`, the branch
taken when the feed could not be read:

```python
        else:
            _LOGGER.warning(
                "Update not successful, no data received from %s", self._feed
            )
            # Remove all entities.
            count_removed = await self._update_feed_remove_entries(set())
```

`bureau_of_meteorology` 1.4.3, `PyBoM/collector.py`, the end of `async_update`:

```python
        except Exception as err:
            self.last_update_success = False
            _LOGGER.error(f"Unexpected error during async_update: {err}")
            # Even if we have an unexpected error, we still have our cached data
```

That `last_update_success` is read by the weather entity only. The warnings
sensor has no `available` of its own. `ha_bom_australia` 1.6.7 fetches the
same way and keeps the previous `warnings_data` the same way, without the
flag.

`inmet`, `feed_manager.py`, `update`:

```python
        payload = await self._fetch_data()

        if payload:
            self._alerts = self._filter_payload(payload)
            self._last_update = datetime.now()
```

There is no `else`. The integration's status sensor declares a
`last_update_successful` attribute, and the lines that would fill it are
commented out.

`nws_alerts` 6.9.1, `entity.py`:

```python
    @property
    def available(self) -> bool:
        """Keep entity available across transient API failures.

        Sensors retain their last known good state while the diagnostic
        connectivity binary sensor surfaces API poll failures.
        """
        return True
```

`sensor.py` in the same release, the exception:

```python
        if CONF_TRACKER in self._config.data:
            return self.coordinator.last_update_success
        return super().available
```

So one integration gives two of the four outcomes, by how the entry was set
up. The live run below is a zone entry.

## The nws_alerts case, live

`api.weather.gov` blocked inside a Home Assistant 2026.12.0b2 container
(a hosts entry), one zone entry holding six alerts, one-minute poll.

| UTC | API Status binary sensor | Alert sensor |
| :-- | :-- | :-- |
| 21:50:36, before | `on` since 21:30:06 | `6`, six alerts |
| 21:51:18, first failed poll | `off` | `6`, six alerts, state not rewritten |
| 21:52:18, second failed poll | `off`, not rewritten | `6`, six alerts, not rewritten |
| 21:53:18, first good poll after the block was lifted | `on` | `6`, six alerts |

One state write marks the start of the outage. Nothing is written while it
lasts.

## Reading

The four outcomes are the four answers to one question: is an alert the
feed did not return still in force? Removing everything answers no. Holding
silently answers yes and withholds that it is a guess. Holding with a sibling
sensor answers yes and says so, in a place only a consumer that knows the
integration will look. Going unavailable declines to answer.

None of the thirteen states its answer on the entity that carries the
alerts. Each was found by reading the code. A card that wants to avoid
showing "no active alerts" over a dead feed has to know each integration by
name:
weather_alerts_card
[#462](https://github.com/seevee/weather_alerts_card/pull/462) adds a table
keyed by integration with one row, for nws_alerts, and every further
integration that holds its data needs its own row and its own outage test.

The contract in the RFC makes the choice once and puts it on the entity: an
absent alert is retained while its published expiry allows, marked `stale`
with `last_confirmed`, and retention is refused where nothing could end the
alert ([retention needs an exit](retention-needs-an-exit.md)). That rule
covers an alert missing from a response that arrived. This page is the
neighboring case, the response that did not arrive, where this integration
goes unavailable. It has one exception today, a failed BBK channel index is
stood in for by its last good read for 90 minutes, and holding the last good
set through a transport failure is open as
[#467](https://github.com/seevee/cap_alerts/issues/467). A shared contract has
to state both.

## Reproduce

Against a running Home Assistant container (`$HA`), for the core rows:

```sh
docker exec $HA sh -c 'cd /usr/src/homeassistant/homeassistant/components &&
  grep -n -E "UpdateFailed|def available|CoordinatorEntity" \
    meteoalarm/*.py dwd_weather_warnings/*.py nina/*.py environment_canada/*.py'
docker exec $HA sh -c 'sed -n 43,74p \
  /usr/local/lib/python3.14/site-packages/aio_geojson_client/feed_manager.py'
```

The custom rows read the same way from `/config/custom_components/<domain>/`,
except the two read on GitHub. `msn_weather`:

```sh
gh api 'repos/42bios/ha-msn-weather/contents/custom_components/msn_weather/coordinator.py?ref=fcaa58e' \
  --jq .content | base64 -d | grep -n -E "UpdateFailed|except"
```

The Environment Canada fork is checked against core: at the commit in the
table its `coordinator.py` carries the same `except` clause and the same
`raise UpdateFailed` as the core lines the first command prints.

The live table needs an entry with active alerts and one line added to the
container's `/etc/hosts`.
