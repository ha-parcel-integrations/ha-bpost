"""Shared shape of bpost's on-round (live courier) enrichment.

Each source fetches it from its own endpoint, but bpost wraps every value in a
1-element array on both, so the unwrapping lives here instead of in either
source.
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import logging
import math
from typing import Any

from .const import (
    CONF_LIVE_TRACKING,
    DEFAULT_LIVE_TRACKING,
    LIVE_INTERVAL_MINUTES,
    LIVE_STAGGER_SECONDS,
    ParcelStatus,
)

_LOGGER = logging.getLogger(__name__)

ROUND_STATUS_KEY = "itemOnRoundStatus"

# The round response carries its own ``status`` — the result of that lookup,
# not the parcel's. The parcel record already holds the real ``status``, which
# the account normaliser reads as a status fallback, so the lookup's copy is
# dropped instead of merged over it. Everything else bpost sends is kept.
DROPPED_KEYS = frozenset({"status"})

POSITION_KEYS = frozenset({"lastKnownLocation", "targetLocation"})


def dearray_round_status(round_status: dict[str, Any]) -> dict[str, Any]:
    """Unwrap every 1-element-array value in an ``itemOnRoundStatus`` object.

    ``nrOfStopsUntilTarget``, ``progressUntilTarget``,
    ``estimatedDeliveryTimeWindow``, ``lastKnownLocation`` and
    ``targetLocation`` each arrive as a 1-element array — index ``[0]`` before
    use.
    """
    return {
        key: (value[0] if isinstance(value, list) and value else value)
        for key, value in round_status.items()
    }


def round_status_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the round response ready to merge into a parcel's ``raw``.

    Everything bpost answered with is kept, not only the fields this
    integration happens to read, so a user's diagnostics export carries the
    whole response.
    """
    return {
        key: (
            dearray_round_status(value)
            if key == ROUND_STATUS_KEY and isinstance(value, dict)
            else value
        )
        for key, value in payload.items()
        if key not in DROPPED_KEYS
    }


def round_status_key_names(raw: dict[str, Any]) -> list[str] | None:
    """Return the keys bpost sent in a record's round object, or ``None``.

    The published ``raw`` drops the positions, so diagnostics read the names
    from bpost's own record to show whether a position was sent at all.
    """
    live = raw.get(ROUND_STATUS_KEY)
    return sorted(live) if isinstance(live, dict) else None


def _stop_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


# The APK's ``Location`` names the pair ``latitude``/``longitude``; a community
# client of the keyless route reads ``lat``/``long``. Neither has been seen on
# this repo's wire, so both are accepted.
_LATITUDE_KEYS = ("latitude", "lat")
_LONGITUDE_KEYS = ("longitude", "long", "lng", "lon")

_warned_position_shape = False


def _coordinate(location: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = location.get(key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None
    return None


def courier_position(raw: dict[str, Any]) -> dict[str, float] | None:
    """Return the courier's last known position from bpost's own record.

    ``None`` while bpost sends none. A position bpost does send but in a shape
    this cannot read logs one WARNING with the key names, never the values.
    """
    global _warned_position_shape  # noqa: PLW0603
    live = raw.get(ROUND_STATUS_KEY)
    if not isinstance(live, dict):
        return None
    location = live.get("lastKnownLocation")
    if location in (None, "", [], {}):
        return None
    latitude = longitude = None
    if isinstance(location, dict):
        latitude = _coordinate(location, _LATITUDE_KEYS)
        longitude = _coordinate(location, _LONGITUDE_KEYS)
    if (
        latitude is not None
        and longitude is not None
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
        and (latitude, longitude) != (0, 0)
    ):
        return {"latitude": latitude, "longitude": longitude}
    if not _warned_position_shape:
        _warned_position_shape = True
        _LOGGER.warning(
            "bpost sent the courier's position in a shape this integration "
            "cannot read (%s: %s); please report it at "
            "https://github.com/ha-parcel-integrations/ha-bpost/issues/21",
            type(location).__name__,
            sorted(location) if isinstance(location, dict) else "-",
        )
    return None


def live_courier(raw: dict[str, Any]) -> dict[str, Any]:
    """The courier tracker's reading of one out-for-delivery parcel."""
    live = raw.get(ROUND_STATUS_KEY)
    return {
        "position": courier_position(raw),
        "stops_away": (
            _stop_count(live.get("nrOfStopsUntilTarget"))
            if isinstance(live, dict)
            else None
        ),
    }


def live_tracking_enabled(options: Any) -> bool:
    """Whether the entry opted in to the courier trackers."""
    return bool(options.get(CONF_LIVE_TRACKING, DEFAULT_LIVE_TRACKING))


def live_couriers(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """Barcode -> courier reading, for each (raw, parcel) out for delivery."""
    return {
        parcel["barcode"]: live_courier(raw)
        for raw, parcel in pairs
        if parcel.get("barcode") and parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    }


def live_poll_interval(entry_id: str) -> timedelta:
    """The interval while a courier is on the map, with a per-install offset."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return timedelta(
        minutes=LIVE_INTERVAL_MINUTES, seconds=int(digest, 16) % LIVE_STAGGER_SECONDS
    )


def published_raw(raw: dict[str, Any], status: ParcelStatus) -> dict[str, Any]:
    """A copy of ``raw`` without the round's positions, plus ``stops_away``.

    ``raw`` reaches attributes and recorded events, where the courier's
    position and ``targetLocation`` (the recipient's address) do not belong.
    """
    published = dict(raw)
    stops = None
    live = raw.get(ROUND_STATUS_KEY)
    if isinstance(live, dict):
        published[ROUND_STATUS_KEY] = {
            key: value for key, value in live.items() if key not in POSITION_KEYS
        }
        if status is ParcelStatus.OUT_FOR_DELIVERY:
            stops = _stop_count(live.get("nrOfStopsUntilTarget"))
    published["stops_away"] = stops
    return published
