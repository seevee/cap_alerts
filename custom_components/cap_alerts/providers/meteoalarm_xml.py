"""A MeteoAlarm CAP XML document as the country feed would have listed it (#56).

MeteoAlarm publishes one warning two ways. The country feed the provider
polls is JSON, ``{"warnings": [{"alert": ..., "uuid": ...}]}``. The same
warning is also a CAP 1.2 XML document: at
``feeds.meteoalarm.org/api/v1/warnings/feeds-{slug}/{uuid}``, and as what a
WIS2 notification links to. A real-time path receives the XML.

Reading that XML with a second reader would mean two readers that have to
agree on every field for as long as both exist, and everything after the
reader (identity, the region explode, the episode merge) runs on what the
first one returns. So the XML is turned into the feed's own shape here and
``providers/meteoalarm.py::_warning_to_alert`` reads it unchanged.

The feed's JSON is the XML transcribed, with four differences. Each was found
as a mismatch on 2026-11-29, in 63 warnings from the 35 country feeds that had
any, and with all four applied the result equalled the feed's ``alert`` object
on 63 of 63:

* **Only elements in the CAP 1.2 namespace.** Slovenia's hydrology sender
  puts its Slovene ``<info>`` in no namespace, and the feed does not list it.
  Reading it would give the stream an alternate language the poll never has.
* **An empty element is no key.** ``<instruction/>`` is absent from the JSON,
  not an empty string (23 fields in the sample).
* **A carriage return and line feed is a line feed.** Greece writes ``&#xD;``
  in ``description``. Kept, it would differ from the polled text and every
  resync would report the description as changed.
* **``incidents`` is dropped.** The feed's value was a copy of ``msgType`` on
  63 of 63, whatever the XML held. The reader does not read it.

The shape itself did not vary between feeds: the ten keys in ``LIST_KEYS``
were lists everywhere, a single ``<category>`` included, and the three in
``NUMERIC_KEYS`` were numbers.

Not in that sample: a ``Cancel``, which the country feed never lists, and the
copy of a document that a broker notification links to.

No Home Assistant imports and no I/O. Nothing calls this yet.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Final
from xml.etree.ElementTree import Element

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as ET

_LOGGER = logging.getLogger(__name__)

CAP_NS: Final = "{urn:oasis:names:tc:emergency:cap:1.2}"

# Always a list in the feed's JSON, however many the document holds.
LIST_KEYS: Final = frozenset(
    {
        "area",
        "category",
        "code",
        "eventCode",
        "geocode",
        "info",
        "parameter",
        "polygon",
        "resource",
        "responseType",
    }
)

# A number in the feed's JSON. Text that is not one is kept as text. The value
# is the feed's; its type is not always: ``<ceiling>900</ceiling>`` was listed
# as ``900.0`` and another document's ``9000`` as ``9000``. The reader reads
# none of the three.
NUMERIC_KEYS: Final = frozenset({"altitude", "ceiling", "size"})

# Left out of the ``alert`` object: the feed's own value is not the XML's.
_DROPPED_FROM_ALERT: Final = frozenset({"incidents"})

# A CAP alert nests five deep (alert, info, area, geocode, value). Anything
# deeper is not one, and a document built to be deep must not cost a stack.
_MAX_DEPTH: Final = 8

_INTEGER: Final = re.compile(r"-?[0-9]+\Z")
_DECIMAL: Final = re.compile(r"-?[0-9]+\.[0-9]+\Z")


class _TooDeep(Exception):
    """The document nests deeper than a CAP alert can."""


def _number(text: str) -> int | float | str:
    """``text`` as the number the feed would hold, or unchanged."""
    if _INTEGER.match(text):
        return int(text)
    if _DECIMAL.match(text):
        return float(text)
    return text


def _value(element: Element, key: str, depth: int) -> Any:
    """One element as the feed holds it: a mapping, text or a number."""
    if len(element):
        return _mapping(element, depth + 1)
    text = (element.text or "").replace("\r\n", "\n")
    return _number(text) if key in NUMERIC_KEYS else text


def _mapping(element: Element, depth: int) -> dict[str, Any]:
    """The children of ``element`` as the feed's JSON object."""
    if depth > _MAX_DEPTH:
        raise _TooDeep
    out: dict[str, Any] = {}
    for child in element:
        tag = child.tag
        if not isinstance(tag, str) or not tag.startswith(CAP_NS):
            continue
        key = tag[len(CAP_NS) :]
        if depth == 0 and key in _DROPPED_FROM_ALERT:
            continue
        value = _value(child, key, depth)
        if value == "" or value == {}:
            continue
        if key in LIST_KEYS:
            out.setdefault(key, []).append(value)
        else:
            # The feed was never seen holding a repeated element that is not
            # a list. The first is kept, as a mapping lookup would find it.
            out.setdefault(key, value)
    return out


def warning_from_xml(xml_text: str | bytes, uuid: str) -> dict[str, Any] | None:
    """A CAP XML document as one entry of the country feed's ``warnings``.

    ``uuid`` is the feed's id for the warning, which the XML does not carry:
    the last part of the per-warning URL, and a notification's ``alertId``.

    Returns ``None`` for text that is not XML, XML that defusedxml refuses
    (entity declarations, external references), a root that is not a CAP 1.2
    ``<alert>``, a document with no ``identifier``, and one nested deeper than
    an alert can be. Like ``cap.parse_cap_alert``, that makes a host's error
    page a skipped document. It never raises.
    """
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, DefusedXmlException, ValueError) as exc:
        _LOGGER.debug("MeteoAlarm CAP XML parse error: %s", exc)
        return None
    if root.tag != f"{CAP_NS}alert":
        return None
    try:
        alert = _mapping(root, 0)
    except _TooDeep:
        _LOGGER.debug("MeteoAlarm CAP XML nests deeper than an alert")
        return None
    if not isinstance(alert.get("identifier"), str):
        return None
    return {"alert": alert, "uuid": uuid}
