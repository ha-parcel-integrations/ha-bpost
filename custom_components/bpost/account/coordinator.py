"""Coordinator for the account inbox source."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_INCLUDE_HISTORY,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    MID_INTERVAL_MINUTES,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from ..events import (
    fire_incoming_change_events,
    fire_outgoing_change_events,
    snapshot_delivery_times,
    snapshot_states,
)
from ..round_status import (
    live_couriers,
    live_poll_interval,
    live_tracking_enabled,
    round_status_key_names,
)
from ..tracking.parcels import apply_delivered_filter, resolve_lang, sort_parcels_by_ts
from .client import BpostAccountApiError, BpostAccountClient, BpostAccountReauthRequired
from .letters import extract_letters
from .parcels import is_outgoing, normalize_account_parcel

_LOGGER = logging.getLogger(__name__)

# bpost's own app asks for the same 30-day window.
LETTER_WINDOW_DAYS = 29


class BpostAccountCoordinator(DataUpdateCoordinator[dict[str, list[dict]]]):
    """Refresh the full account inbox; accounts never suspend polling."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, client: BpostAccountClient, entry: ConfigEntry
    ) -> None:
        """Initialise a continuously-polled account inbox coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} account",
            update_interval=timedelta(minutes=MID_INTERVAL_MINUTES),
        )
        self._client = client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this account lists, delivered ones included:
        # update_contents asks which entry a code belongs to.
        self.known_codes: frozenset[str] = frozenset()
        # id(published parcel) -> the code its contents are looked up by, so a
        # reapply without a poll finds the same stored text the poll did.
        self._parcel_codes: dict[int, str] = {}
        # None on the first update deliberately suppresses historical events.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        self._known_outgoing_state: dict[str, ParcelStatus] | None = None
        self._cached_device_id: str | None = None
        self._delivered_codes: set[str] = set()
        self.round_status_keys: list[list[str]] = []
        # barcode -> courier reading for incoming parcels out for delivery,
        # only with the live-tracking option on. Kept out of ``raw``, events
        # and diagnostics: the position places the courier near the recipient.
        self.live: dict[str, dict[str, Any]] = {}
        self.last_success_time: datetime | None = None
        self._letters: list[dict[str, Any]] = []
        # None until the first successful letters fetch, so letters already
        # waiting when HA starts do not announce themselves.
        self._known_letter_ids: set[str] | None = None
        self.current_tier_minutes: int | None = MID_INTERVAL_MINUTES

    def _apply_contents(self, parcel: dict[str, Any], code: str) -> None:
        """Put the user's own contents text over the carrier's, when there is one."""
        user_value = self.contents_store.get(code)
        if user_value is not None:
            parcel["contents"] = user_value

    @callback
    def async_reapply_contents(self) -> None:
        """Re-read the contents store into the published parcels, without a poll.

        Publishes new dicts: Home Assistant's current states hold the old ones,
        so changing those in place would look like no change at all.
        """
        codes: dict[int, str] = {}
        data: dict[str, list[dict[str, Any]]] = {}
        for name, bucket in (self.data or {}).items():
            fresh = []
            for parcel in bucket:
                code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
                copy = {**parcel, "contents": None}
                self._apply_contents(copy, code)
                codes[id(copy)] = code
                fresh.append(copy)
            data[name] = fresh
        self.data = data
        self._parcel_codes = codes
        self.async_update_listeners()

    @property
    def delivered_codes(self) -> set[str]:
        """Account polls are batched; no individual parcel is skipped."""
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve the account device id for event and device-trigger payloads."""
        if self._cached_device_id is not None:
            return self._cached_device_id
        registry = dr.async_get(self.hass)
        device = next(
            iter(
                dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            ),
            None,
        )
        if device is not None:
            self._cached_device_id = device.id
        return self._cached_device_id

    @property
    def letters(self) -> list[dict[str, Any]]:
        """Mail Ahead letters, newest first."""
        return self._letters

    async def async_fetch_letter_image(self, url: str) -> tuple[bytes, str | None]:
        """Fetch a letter scan through the account client."""
        return await self._client.async_get_letter_image(url)

    async def _async_update_letters(self) -> None:
        """Refresh letters; a failure keeps the previous list and the parcels."""
        today = dt_util.now().date()
        try:
            images = await self._client.async_get_letters(
                (today - timedelta(days=LETTER_WINDOW_DAYS)).isoformat(),
                today.isoformat(),
            )
        except BpostAccountReauthRequired as err:
            raise ConfigEntryAuthFailed("bpost account needs reauthentication") from err
        except BpostAccountApiError as err:
            _LOGGER.warning("Unable to update bpost Mail Ahead letters: %s", err)
            return
        self._letters = extract_letters(images)
        self._fire_letter_events()
        self._known_letter_ids = {letter["id"] for letter in self._letters}

    def _fire_letter_events(self) -> None:
        """Fire ``bpost_letter_announced`` for letters not seen last time."""
        if self._known_letter_ids is None:
            return
        for letter in self._letters:
            if letter["id"] not in self._known_letter_ids:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_letter_announced",
                    {**letter, "carrier": "bpost", "device_id": self._device_id()},
                )

    def _fire_incoming_change_events(self, parcels: list[dict]) -> None:
        """Fire the receiver-side event set for this cycle's parcels."""
        fire_incoming_change_events(
            self.hass,
            parcels,
            self._known_state,
            self._known_delivery_times,
            self._device_id(),
        )

    def _fire_outgoing_change_events(self, parcels: list[dict]) -> None:
        """Fire the sender-side event set for this cycle's parcels."""
        fire_outgoing_change_events(
            self.hass,
            parcels,
            self._known_outgoing_state,
            self._device_id(),
        )

    async def _async_update_data(self) -> dict[str, list[dict]]:
        try:
            summaries = await self._client.async_get_parcel_summaries()
        except BpostAccountReauthRequired as err:
            raise ConfigEntryAuthFailed("bpost account needs reauthentication") from err
        except BpostAccountApiError as err:
            raise UpdateFailed("Unable to update bpost account inbox") from err

        self.round_status_keys = [
            keys
            for raw in summaries
            if (keys := round_status_key_names(raw)) is not None
        ]
        include_history = bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )
        lang = resolve_lang(self.hass.config.language)
        parcels = [
            normalize_account_parcel(raw, include_history=include_history, lang=lang)
            for raw in summaries
        ]
        self._parcel_codes = {}
        for parcel in parcels:
            code = parcel["barcode"] or ""
            self._parcel_codes[id(parcel)] = code
            self._apply_contents(parcel, code)
        self.known_codes = frozenset(
            normalize_code(parcel["barcode"]) for parcel in parcels if parcel["barcode"]
        )
        incoming = [
            parcel
            for raw, parcel in zip(summaries, parcels, strict=True)
            if not is_outgoing(raw)
        ]
        outgoing = [
            parcel
            for raw, parcel in zip(summaries, parcels, strict=True)
            if is_outgoing(raw)
        ]
        self._fire_outgoing_change_events(outgoing)
        self._known_outgoing_state = snapshot_states(outgoing)
        active = [parcel for parcel in incoming if not parcel["delivered"]]
        delivered = [parcel for parcel in incoming if parcel["delivered"]]
        outgoing_active = sort_parcels_by_ts(
            [parcel for parcel in outgoing if not parcel["delivered"]], "planned_from"
        )
        outgoing_delivered = apply_delivered_filter(
            sort_parcels_by_ts(
                [parcel for parcel in outgoing if parcel["delivered"]],
                "delivered_at",
                descending=True,
            ),
            self.config_entry,
        )
        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        incoming_delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        incoming_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        seen_incoming = incoming_active + delivered_sorted
        self._fire_incoming_change_events(seen_incoming)
        self._known_state = snapshot_states(seen_incoming)
        self._known_delivery_times = snapshot_delivery_times(seen_incoming)

        await self._async_update_letters()

        self.live = (
            live_couriers(
                [
                    (raw, parcel)
                    for raw, parcel in zip(summaries, parcels, strict=True)
                    if not is_outgoing(raw)
                ]
            )
            if live_tracking_enabled(self.config_entry.options)
            else {}
        )
        if any(courier["position"] for courier in self.live.values()):
            self.update_interval = live_poll_interval(self.config_entry.entry_id)
        else:
            self.update_interval = timedelta(minutes=MID_INTERVAL_MINUTES)

        self._delivered_codes = set()
        self.last_success_time = datetime.now(UTC)
        return {
            "incoming_active": incoming_active,
            "incoming_delivered": incoming_delivered,
            "outgoing_active": outgoing_active,
            "outgoing_delivered": outgoing_delivered,
        }
