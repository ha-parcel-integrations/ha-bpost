"""Diagnostics support for the bpost parcel tracker integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import BpostConfigEntry
from .account.coordinator import BpostAccountCoordinator

# Diagnostics are pasted into public issues, so redact anything that
# identifies a person, an address or a specific parcel. Over-redacting is
# cheap; under-redacting leaks a user's home address into a
# GitHub thread.
#
# "raw_status" is a deliberate over-redaction, mirroring the Ceska Posta "id"
# precedent: the canonical top-level parcel field (bpost's activeStep.name, no
# PII — §6 says explicitly not to redact it) and each history entry's own
# "raw_status" (a localised event *description*, which §6 says to redact
# until proven generic) share the same key name, and key-based redaction
# cannot tell them apart. The one-shot WARNING log lines (not diagnostics)
# remain the channel that carries activeStep.name in the clear for mapping
# unrecognised codes.
#
# "raw" is the untouched API response (like every other suite carrier), not
# an allowlist — so the same event-description text that "raw_status" blanks
# in the canonical `history` list reappears, under different key names, at
# `raw["events"][i]["key"]["<LANG>"]["description"]`. "description" below
# blanks that. "sender" already redacts `raw["sender"]` wholesale (a nested
# dict under that same key), which is why `sender.name` needs no entry of
# its own.
TO_REDACT = {
    # canonical fields we publish ourselves
    "barcode",
    "postal_code",
    "sender",
    "receiver",
    "contents",
    "url",
    "raw_status",
    # bpost payload fields
    "itemIdentifier",
    "itemCode",
    "postalCode",
    "senderCommercialName",
    # events[].key.<LANG>.description — see the note above
    "description",
    # the delivery photo is a fetch token for the user's own doorstep
    "safeplacePicture",
    "refId",
    # the pickup point's address and coordinates locate the recipient
    "deliveryPoint",
    "pickup_point",
    "actualDeliveryAddress",
    # driver position near the delivery address
    "lastKnownLocation",
    "targetLocation",
    # Account source credentials and common My bpost payload identities.
    "email",
    "password",
    "access_token",
    "refresh_token",
    "Authorization",
    "userName",
    "firstName",
    "lastName",
    "address",
    "phone",
    "uuid",
    # Mail Ahead: a letter's image link opens its scan without credentials.
    "imageUrl",
    "imageRefId",
    "trackingId",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BpostConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for the bpost config entry."""
    coordinator = entry.runtime_data.coordinator
    data = coordinator.data or []
    if isinstance(data, dict):
        incoming_active = data.get("incoming_active", [])
        incoming_delivered = data.get("incoming_delivered", [])
        outgoing_active = data.get("outgoing_active", [])
        outgoing_delivered = data.get("outgoing_delivered", [])
    else:
        incoming_active = data
        incoming_delivered = getattr(coordinator, "delivered", [])
        outgoing_active = []
        outgoing_delivered = []

    diagnostics: dict[str, Any] = {
        "entry_data": async_redact_data(dict(entry.data), TO_REDACT),
        "entry_options": async_redact_data(dict(entry.options), TO_REDACT),
        "counts": {
            "incoming_active": len(incoming_active),
            "delivered": len(incoming_delivered),
            "outgoing_active": len(outgoing_active),
            "outgoing_delivered": len(outgoing_delivered),
            "skipped_from_fetch": len(coordinator.delivered_codes),
        },
        "polling": {
            "tier_minutes": coordinator.current_tier_minutes,
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "suspended": coordinator.update_interval is None,
        },
        "incoming": async_redact_data(incoming_active, TO_REDACT),
        "delivered": async_redact_data(incoming_delivered, TO_REDACT),
        "outgoing": async_redact_data(outgoing_active, TO_REDACT),
        "delivered_outgoing": async_redact_data(outgoing_delivered, TO_REDACT),
        # Key names only: the published raw drops the round's positions, so
        # without this a report cannot say whether bpost sent one.
        "live_round_keys": coordinator.round_status_keys,
        # A count, never a position: how many followed couriers are on the map.
        "couriers_on_map": sum(
            1 for courier in coordinator.live.values() if courier["position"]
        ),
    }
    if isinstance(coordinator, BpostAccountCoordinator):
        diagnostics["counts"]["letters"] = len(coordinator.letters)
        diagnostics["letters"] = async_redact_data(coordinator.letters, TO_REDACT)
    return diagnostics
