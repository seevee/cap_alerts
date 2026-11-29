"""Property-based tests over the MeteoAlarm CAP XML transcoder (#56).

It reads whatever a host answers with, so it may not raise on text that is not
a CAP document, and what it returns for a document must be the document: the
feed's shape rendered as CAP XML reads back as itself.
"""

from __future__ import annotations

from typing import Any
from xml.sax.saxutils import escape

from hypothesis import given, settings
from hypothesis import strategies as st

from custom_components.cap_alerts.providers.meteoalarm_xml import (
    CAP_NS,
    LIST_KEYS,
    warning_from_xml,
)

settings.register_profile("cap_alerts", deadline=None)
settings.load_profile("cap_alerts")

_NS = CAP_NS[1:-1]

# Element text as the transcoder hands it back: XML-legal, not empty, and with
# no carriage return, which an XML parser and the transcoder both rewrite.
_text = st.text(
    alphabet=st.characters(
        exclude_categories=("Cc", "Cs", "Co", "Cn"), exclude_characters="\r"
    ),
    min_size=1,
    max_size=30,
)
_pair = st.fixed_dictionaries({"valueName": _text, "value": _text})
_area = st.fixed_dictionaries(
    {"areaDesc": _text},
    optional={
        "polygon": st.lists(_text, min_size=1, max_size=2),
        "geocode": st.lists(_pair, min_size=1, max_size=3),
        "altitude": st.integers(min_value=-500, max_value=20000),
    },
)
_info = st.fixed_dictionaries(
    {"language": _text, "category": st.lists(_text, min_size=1, max_size=3)},
    optional={
        "event": _text,
        "headline": _text,
        "description": _text,
        "parameter": st.lists(_pair, min_size=1, max_size=3),
        "area": st.lists(_area, min_size=1, max_size=3),
    },
)
_alert = st.fixed_dictionaries(
    {"identifier": _text, "sender": _text},
    optional={
        "msgType": st.sampled_from(["Alert", "Update", "Cancel"]),
        "references": _text,
        "code": st.lists(_text, min_size=1, max_size=2),
        "info": st.lists(_info, min_size=1, max_size=3),
    },
)


def _render(key: str, value: Any) -> str:
    if isinstance(value, list):
        return "".join(_render(key, item) for item in value)
    if isinstance(value, dict):
        inner = "".join(_render(k, v) for k, v in value.items())
        return f"<{key}>{inner}</{key}>"
    return f"<{key}>{escape(str(value))}</{key}>"


def _document(alert: dict[str, Any]) -> str:
    inner = "".join(_render(k, v) for k, v in alert.items())
    return f'<alert xmlns="{_NS}">{inner}</alert>'


@given(st.one_of(st.text(), st.binary()))
def test_any_text_reads_as_a_warning_or_none(text: str | bytes):
    result = warning_from_xml(text, "u")
    assert result is None or isinstance(result["alert"]["identifier"], str)


@given(_alert, _text)
def test_the_feed_shape_rendered_as_xml_reads_back_as_itself(
    alert: dict[str, Any], uuid: str
):
    assert warning_from_xml(_document(alert), uuid) == {"alert": alert, "uuid": uuid}


@given(_alert)
def test_every_list_key_comes_back_a_list(alert: dict[str, Any]):
    warning = warning_from_xml(_document(alert), "u")
    assert warning is not None

    def check(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                assert isinstance(value, list) == (key in LIST_KEYS), key
                check(value)
        elif isinstance(node, list):
            for item in node:
                check(item)

    check(warning["alert"])
