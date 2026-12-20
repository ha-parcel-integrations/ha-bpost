"""Conservative normalisation for My bpost account summaries."""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..const import ACCOUNT_TRACKING_URL, HISTORY_MAX_EVENTS, TRACKING_URL, ParcelStatus
from ..measurements import dimensions_cm, weight_kg
from ..round_status import published_raw
from ..status import KNOWN_PROCESS_STEP_MAP, NEW_ISSUE_URL
from ..tracking.parcels import (
    fold_delivered,
    is_finished,
    is_pickup,
    local_window,
    planned_for_status,
    resolve_pickup_point,
)

_LOGGER = logging.getLogger(__name__)
_warned_statuses: set[str] = set()
# bpost reports the same vocabulary here as ``currentStatus``; the map itself
# is shared with the tracking route so the two sources cannot diverge.
STATUS_MAP = KNOWN_PROCESS_STEP_MAP


def _code(raw: dict[str, Any]) -> str | None:
    """Choose a usable code without claiming the currently unverified priority."""
    for key in ("itemCode", "senderBarcode", "itemId"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def is_outgoing(raw: dict[str, Any]) -> bool:
    """Return whether bpost identifies this account as the sender.

    ``userType`` is supplied by the current My bpost v3 model.  Keep unknown
    values incoming so a newly observed value never makes parcels disappear.
    """
    return str(raw.get("userType", "")).upper() in {"SENDER", "SHIPPER", "OUTGOING"}


# Built once at import: constructing a ZoneInfo reads the tz file from disk.
_BRUSSELS = ZoneInfo("Europe/Brussels")


def _timestamp(value: Any) -> str | None:
    """Convert My bpost's local ``{day, time}`` object to an ISO timestamp."""
    if not isinstance(value, dict) or not (value.get("day") or value.get("date")):
        return None
    try:
        return (
            datetime.fromisoformat(
                f"{value.get('day') or value.get('date')}T{value.get('time') or '00:00'}"
            )
            .replace(tzinfo=_BRUSSELS)
            .isoformat()
        )
    except ValueError:
        return None


def _history(raw: dict[str, Any]) -> list[dict]:
    """Return the newest-first API events in canonical oldest-first order."""
    events = []
    for event in raw.get("events", []):
        timestamp = _timestamp(event)
        if timestamp:
            events.append(
                {"timestamp": timestamp, "status": None, "raw_status": event.get("key")}
            )
    return sorted(events, key=lambda event: event["timestamp"])[-HISTORY_MAX_EVENTS:]


def _planned_window(raw: dict[str, Any]) -> tuple[str | None, str | None]:
    """Build the confirmed v3 ETA window from eta.day/time1/time2.

    bpost sends the day alone, with both times empty, until the round is
    planned; that spans the whole local day.
    """
    eta = raw.get("eta")
    if not isinstance(eta, dict):
        return None, None
    return local_window(eta)


def _account_details(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the observed account summary and optional detail object."""
    details = raw.get("viewParcelDetails")
    return [raw, details] if isinstance(details, dict) else [raw]


def _weight_kg(raw: dict[str, Any]) -> float | None:
    """Return the first weight any of the account objects reports."""
    for details in _account_details(raw):
        grams = weight_kg(details.get("weightInGrams"))
        if grams is not None:
            return grams
    return None


def _dimensions_cm(raw: dict[str, Any]) -> dict[str, float | str] | None:
    """Return the first dimensions any of the account objects reports."""
    for details in _account_details(raw):
        parsed = dimensions_cm(details.get("dimensionsInCm"))
        if parsed is not None:
            return parsed
    return None


def _delivery_postcode(raw: dict[str, Any]) -> str | None:
    """Return the postcode bpost delivers to, else the receiver's own."""
    for key in ("actualDeliveryAddress", "receiver"):
        address = raw.get(key)
        postcode = address.get("postcode") if isinstance(address, dict) else None
        if postcode and str(postcode).strip():
            return str(postcode).strip()
    return None


def _tracking_url(raw: dict[str, Any], barcode: str | None, lang: str) -> str | None:
    """Build the public tracker link, with the delivery postcode when known."""
    if not barcode:
        return None
    postcode = _delivery_postcode(raw)
    template = TRACKING_URL if postcode else ACCOUNT_TRACKING_URL
    return template.format(
        lang=quote(lang, safe=""),
        barcode=quote(barcode, safe=""),
        postal_code=quote(postcode or "", safe=""),
    )


def _current_status(raw: dict[str, Any]) -> str | None:
    """Pick bpost's explicit state, then its active step, then pending state."""
    for key in ("currentStatus", "parcelMainStatus", "status"):
        if raw.get(key):
            return str(raw[key])
    for step in raw.get("deliverySteps", []):
        if isinstance(step, dict) and step.get("status") == "active":
            return step.get("knownProcessStep") or step.get("name")
    return raw.get("parcelActiveStatus") or None


def normalize_account_parcel(
    raw: dict[str, Any], *, include_history: bool = False, lang: str = "en"
) -> dict[str, Any]:
    """Return the canonical shape, leaving unproven account semantics empty."""
    barcode = _code(raw)
    raw_status = _current_status(raw)
    status = STATUS_MAP.get(str(raw_status), ParcelStatus.UNKNOWN)
    delivered_at = _timestamp(raw.get("actualDeliveryTime"))
    if (
        status is ParcelStatus.UNKNOWN
        and raw_status is not None
        and str(raw_status) not in _warned_statuses
    ):
        _warned_statuses.add(str(raw_status))
        _LOGGER.warning(
            "Unrecognised bpost account status — help us map it. Open an "
            "issue and paste this line: %s\n"
            "  currentStatus=%s → reported as 'unknown'",
            NEW_ISSUE_URL,
            raw_status,
        )
    status = fold_delivered(status, bool(delivered_at))
    delivered = is_finished(status, bool(delivered_at))
    planned_from, planned_to = planned_for_status(status, *_planned_window(raw))
    pickup, pickup_point = resolve_pickup_point(raw.get("deliveryPoint"))
    pickup = is_pickup(pickup, status)
    return {
        "carrier": "bpost",
        "barcode": barcode,
        "sender": (raw.get("sender") or {}).get("name"),
        "receiver": (raw.get("receiver") or {}).get("name"),
        "contents": None,
        "status": status,
        "raw_status": str(raw_status) if raw_status is not None else None,
        "delivered": delivered,
        "delivered_at": delivered_at if delivered else None,
        "planned_from": planned_from,
        "planned_to": planned_to,
        "pickup": pickup,
        "pickup_point": pickup_point,
        "url": _tracking_url(raw, barcode, lang),
        "weight": _weight_kg(raw),
        "dimensions": _dimensions_cm(raw),
        "history": _history(raw) if include_history else None,
        "raw": published_raw(raw, status),
    }
