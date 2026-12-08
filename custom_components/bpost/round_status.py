"""Shared shape of bpost's on-round (live courier) enrichment.

Each source fetches it from its own endpoint, but bpost wraps every value in a
1-element array on both, so the unwrapping lives here instead of in either
source.
"""

from __future__ import annotations

from typing import Any

from .const import ParcelStatus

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
