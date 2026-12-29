"""Coordinator for the bpost parcel tracker integration.

Fetching and event firing only — the parcel mapping lives in :mod:`.parcels`.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import logging
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_BARCODE,
    CONF_INCLUDE_HISTORY,
    CONF_PARCELS,
    CONF_POSTAL_CODE,
    DEFAULT_INCLUDE_HISTORY,
    DOMAIN,
    HOT_INTERVAL_MINUTES,
    HOT_LOOKAHEAD_HOURS,
    MID_INTERVAL_MINUTES,
    QUIET_WINDOW_END_HOUR,
    QUIET_WINDOW_START_HOUR,
    STAGGER_MINUTES,
    ParcelStatus,
)
from ..contents import ContentsStore, normalize_code
from ..events import (
    fire_incoming_change_events,
    snapshot_delivery_times,
    snapshot_states,
)
from ..round_status import (
    live_couriers,
    live_poll_interval,
    live_tracking_enabled,
    round_status_key_names,
)
from .api import BpostApiClient, BpostApiError
from .parcels import (
    apply_delivered_filter,
    normalize_parcel,
    parcel_key,
    resolve_lang,
    sort_parcels_by_ts,
)

_LOGGER = logging.getLogger(__name__)

# Base for the 429 backoff when the carrier's response carries no
# ``Retry-After`` of its own: ``BACKOFF_BASE_SECONDS * 2**consecutive_429``,
# capped at ``BACKOFF_CAP_SECONDS``. bpost's own rate limit is unmeasured —
# this is the suite's generic safety net, not evidence bpost actually 429s.
BACKOFF_BASE_SECONDS = 60
BACKOFF_CAP_SECONDS = 3600


def _stagger_minutes(entry_id: str) -> int:
    """Deterministic per-install offset, stable across restarts."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % STAGGER_MINUTES


def _in_quiet_window(moment: datetime) -> bool:
    """Whether ``moment`` (local time) falls in the no-polling window."""
    return QUIET_WINDOW_START_HOUR <= moment.hour < QUIET_WINDOW_END_HOUR


def _next_anchor(now: datetime) -> datetime:
    """Return the next of the two daily anchors (00:00 / 06:00 local)."""
    six_today = now.replace(
        hour=QUIET_WINDOW_END_HOUR, minute=0, second=0, microsecond=0
    )
    if now < six_today:
        return six_today
    return (now + timedelta(days=1)).replace(
        hour=QUIET_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )


def _hottest_tier_minutes(active_parcels: list[dict], now: datetime) -> int | None:
    """Tier for the barcode-based model (Section 2.1).

    ``None`` means "stop polling entirely" — nothing is tracked, or every
    tracked parcel is already delivered (already filtered out of
    ``active_parcels`` by the caller).
    """
    if not active_parcels:
        return None

    for parcel in active_parcels:
        if parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
            continue
        planned_from = parcel.get("planned_from")
        if not planned_from:
            return HOT_INTERVAL_MINUTES
        planned_dt = dt_util.parse_datetime(planned_from)
        if planned_dt is None:
            return HOT_INTERVAL_MINUTES
        if dt_util.as_utc(now) >= dt_util.as_utc(planned_dt) - timedelta(
            hours=HOT_LOOKAHEAD_HOURS
        ):
            return HOT_INTERVAL_MINUTES

    return MID_INTERVAL_MINUTES


# Home Assistant floors the loop time when it schedules a refresh, so a poll
# aimed exactly at an anchor can fire up to a second early, land just outside
# the quiet window and reschedule itself for the same anchor in a tight loop.
_ANCHOR_SLACK = timedelta(seconds=2)


def _next_update_interval(
    now: datetime, tier_minutes: int | None, entry_id: str
) -> timedelta | None:
    """Turn a tier into the coordinator's next ``update_interval``.

    ``None`` fully suspends scheduling (``DataUpdateCoordinator`` honours
    this natively). Otherwise, clamp the naive next-due time forward to the
    next anchor whenever it would land inside the quiet window — including
    when ``now`` itself is already inside it (an anchor poll computing its
    own follow-up).
    """
    if tier_minutes is None:
        return None

    if _in_quiet_window(now):
        return _next_anchor(now) - now + _ANCHOR_SLACK

    stagger = timedelta(minutes=_stagger_minutes(entry_id))
    candidate = now + timedelta(minutes=tier_minutes) + stagger
    if _in_quiet_window(candidate):
        return _next_anchor(now) - now + _ANCHOR_SLACK
    return candidate - now


class BpostCoordinator(DataUpdateCoordinator[list[dict]]):
    """Polls each tracked parcel and publishes the canonical parcel lists.

    This carrier has no account or parcel feed, so the tracked parcels are
    the barcodes the user entered (stored in the entry options), each paired
    with the hub's postal code default for the fetch. Each pair is fetched
    individually and merged into one list; ``coordinator.data`` is the active
    (not-yet-delivered) parcels, ``self.delivered`` the rest.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: BpostApiClient,
        entry: ConfigEntry,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Passing config_entry makes self.config_entry available on the
            # base class, which every helper below relies on.
            config_entry=entry,
            name=DOMAIN,
            # Recomputed at the end of every refresh (Section 2.1's tiering) —
            # start with the hot cadence so the very first poll, right after
            # setup, happens promptly regardless of what it finds.
            update_interval=timedelta(minutes=HOT_INTERVAL_MINUTES),
        )
        self._client = client
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this hub lists, delivered ones included: update_contents
        # asks which entry a code belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self.delivered: list[dict] = []
        # id(published parcel) -> the code its contents are looked up by, so a
        # reapply without a poll finds the same stored text the poll did.
        self._parcel_codes: dict[int, str] = {}
        # barcode -> last successful raw payload, so a transient fetch
        # failure or a not-found blip keeps the parcel visible instead of
        # dropping its sensor. Lives for the integration's lifetime (resets
        # on restart).
        self._raw_cache: dict[str, dict] = {}
        self.round_status_keys: list[list[str]] = []
        # barcode -> courier reading for parcels out for delivery, only with
        # the live-tracking option on. Kept out of ``raw``, events and
        # diagnostics: the position places the courier near the recipient.
        self.live: dict[str, dict[str, Any]] = {}
        # Parcel keys (see parcel_key()) confirmed delivered on a prior
        # refresh — excluded from the fetch this cycle since a delivered
        # parcel's payload can never change again. Keyed the same way as
        # ``_raw_cache``, not the barcode alone. Lives for the integration's
        # lifetime (resets on restart).
        self._delivered_codes: set[str] = set()
        # Consecutive 429 responses across all tracked parcels, for the
        # exponential backoff in Section 3. Reset to 0 on any success.
        self._consecutive_429 = 0
        # Last tier computed by _hottest_tier_minutes — surfaced in
        # diagnostics; ``None`` before the first refresh and whenever polling
        # is fully suspended (nothing tracked, or everything delivered).
        self._current_tier_minutes: int | None = None
        # barcode -> last seen ParcelStatus / (planned_from, planned_to).
        # ``None`` on the first refresh so events are suppressed for parcels
        # that already existed when the integration started — otherwise every
        # restart would flood users with "registered" notifications.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        # Cached device id, attached to every fired event so device-trigger
        # automations can filter to this device.
        self._cached_device_id: str | None = None
        # Timestamp of the last successful poll (diagnostic sensor).
        self.last_success_time: datetime | None = None

    def _apply_contents(self, parcel: dict, code: str) -> None:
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

        def reapplied(parcels: list[dict]) -> list[dict]:
            fresh = []
            for parcel in parcels:
                code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
                copy = {**parcel, "contents": None}
                self._apply_contents(copy, code)
                codes[id(copy)] = code
                fresh.append(copy)
            return fresh

        self.data = reapplied(self.data or [])
        self.delivered = reapplied(self.delivered)
        self._parcel_codes = codes
        self.async_update_listeners()

    @property
    def current_tier_minutes(self) -> int | None:
        """Tier minutes computed on the last refresh (diagnostics only)."""
        return self._current_tier_minutes

    @property
    def delivered_codes(self) -> set[str]:
        """Parcel keys currently skipped from the fetch (diagnostics only)."""
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve (and cache) this entry's device id for event payloads."""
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

    def _tracked(self) -> list[tuple[str, str]]:
        """Return the configured (barcode, postal_code) pairs.

        The postal code is the hub default (``entry.options[CONF_POSTAL_CODE]``),
        not a per-parcel value — see config_flow.py's hub-per-postcode model.
        """
        postal_code = self.config_entry.options.get(CONF_POSTAL_CODE)
        if not postal_code:
            return []
        return [
            (item[CONF_BARCODE], postal_code)
            for item in self.config_entry.options.get(CONF_PARCELS, [])
            if item.get(CONF_BARCODE)
        ]

    @property
    def _include_history(self) -> bool:
        """Whether the opt-in per-parcel history option is enabled."""
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            now = dt_util.now()
            tier = _hottest_tier_minutes(self.data or [], now)
            self.update_interval = _next_update_interval(
                now,
                tier if tier is not None else MID_INTERVAL_MINUTES,
                self.config_entry.entry_id,
            )
            raise

    async def _async_poll(self) -> list[dict]:
        """Fetch every tracked parcel and split into active vs delivered."""
        tracked = self._tracked()

        # Drop cache entries for parcels the user no longer follows, so the
        # cache stays bounded.
        tracked_keys = {parcel_key(barcode) for barcode, _ in tracked}
        self._raw_cache = {
            key: raw for key, raw in self._raw_cache.items() if key in tracked_keys
        }
        self._delivered_codes &= tracked_keys

        # A delivered parcel's payload can never change again, so it is
        # dropped from the fetch — not from ``tracked``/the options list,
        # which stays untouched until the user removes it by hand.
        tracked_to_fetch = [
            (barcode, postal_code)
            for barcode, postal_code in tracked
            if parcel_key(barcode) not in self._delivered_codes
        ]

        results = await asyncio.gather(
            *(
                self._client.async_get_parcel(barcode, postal_code)
                for barcode, postal_code in tracked_to_fetch
            ),
            return_exceptions=True,
        )

        raws_by_key: dict[str, tuple[str, str, dict]] = {}
        # Keys whose payload this poll came from the cache: their courier
        # position is old, so the tracker shows none rather than a stale one.
        stale_keys: set[str] = set()
        errors = 0
        retry_afters: list[float] = []
        saw_429 = False
        for (barcode, postal_code), result in zip(
            tracked_to_fetch, results, strict=True
        ):
            key = parcel_key(barcode)
            if isinstance(result, BaseException):
                if not isinstance(result, (BpostApiError, aiohttp.ClientError)):
                    raise result
                errors += 1
                if isinstance(result, BpostApiError) and result.status_code == 429:
                    saw_429 = True
                    if result.retry_after is not None:
                        retry_afters.append(result.retry_after)
                _LOGGER.warning("bpost fetch failed for %s: %s", key, result)
                cached = self._raw_cache.get(key)
                if cached is not None:
                    raws_by_key[key] = (barcode, postal_code, cached)
                    stale_keys.add(key)
                continue

            if result is None:
                # Unknown pair, or not scanned yet. Keep prior data if we
                # have it, otherwise show a pending placeholder so the user
                # still sees the parcel they asked us to track.
                cached = self._raw_cache.get(key)
                raws_by_key[key] = (
                    barcode,
                    postal_code,
                    cached if cached is not None else {},
                )
                stale_keys.add(key)
                continue

            self._raw_cache[key] = result
            raws_by_key[key] = (barcode, postal_code, result)

        # Keys skipped from the fetch above (already confirmed delivered) —
        # re-add their cached payload so the delivered sensor keeps its data
        # until the retention filter drops it.
        for barcode, postal_code in tracked:
            key = parcel_key(barcode)
            if key in self._delivered_codes:
                cached = self._raw_cache.get(key)
                if cached is not None:
                    raws_by_key[key] = (barcode, postal_code, cached)

        if saw_429:
            # A 429 anywhere in this batch means the whole poll backs off —
            # one hot parcel's cadence must not keep hammering an endpoint
            # that just asked everyone to slow down.
            self._consecutive_429 += 1
            retry_after = (
                max(retry_afters)
                if retry_afters
                else min(
                    BACKOFF_BASE_SECONDS * 2**self._consecutive_429,
                    BACKOFF_CAP_SECONDS,
                )
            )
            raise UpdateFailed("bpost rate-limited (429)", retry_after=retry_after)
        self._consecutive_429 = 0

        if tracked_to_fetch and errors == len(tracked_to_fetch) and not raws_by_key:
            raise UpdateFailed("bpost unreachable for all tracked parcels")

        # A parcel that has never been fetched successfully still needs its
        # place in the data: without it the sensor is dropped from the registry
        # and polling can stop before the parcel is ever retried.
        never_fetched: set[str] = set()
        for barcode, postal_code in tracked_to_fetch:
            key = parcel_key(barcode)
            if key not in raws_by_key:
                raws_by_key[key] = (barcode, postal_code, {})
                stale_keys.add(key)
                never_fetched.add(key)

        self.round_status_keys = [
            keys
            for _, _, raw in raws_by_key.values()
            if (keys := round_status_key_names(raw)) is not None
        ]
        include_history = self._include_history
        lang = resolve_lang(self.hass.config.language)
        entries = [
            (
                key,
                normalize_parcel(
                    raw,
                    barcode=barcode,
                    postal_code=postal_code,
                    include_history=include_history,
                    lang=lang,
                ),
            )
            for key, (barcode, postal_code, raw) in raws_by_key.items()
        ]
        self._parcel_codes = {}
        for _, parcel in entries:
            code = parcel["barcode"] or ""
            self._parcel_codes[id(parcel)] = code
            self._apply_contents(parcel, code)
        self.known_codes = frozenset(normalize_code(barcode) for barcode, _ in tracked)
        active = [parcel for _, parcel in entries if not parcel["delivered"]]
        delivered = [parcel for _, parcel in entries if parcel["delivered"]]
        # Rebuilt fresh from this cycle's data — a key whose payload just
        # flipped to delivered is skipped starting next cycle; one that
        # somehow un-delivers (should not happen, but the fetch list must
        # never permanently drop a key) rejoins it automatically.
        self._delivered_codes = {key for key, parcel in entries if parcel["delivered"]}

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = apply_delivered_filter(delivered_sorted, self.config_entry)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows. A never-fetched parcel
        # stays out: its placeholder status is not the carrier's, and the first
        # real one would otherwise fire as a change or a delivery. One already
        # known keeps its remembered state.
        placeholders = {id(parcel) for key, parcel in entries if key in never_fetched}
        incoming = [
            parcel
            for parcel in normalized_active + delivered_sorted
            if id(parcel) not in placeholders
            or parcel["barcode"] in (self._known_state or {})
        ]
        self._fire_change_events(incoming)
        self._known_state = snapshot_states(incoming)
        self._known_delivery_times = snapshot_delivery_times(incoming)

        # Only stamp the diagnostic timestamp when at least one fetch actually
        # succeeded (or nothing needed fetching) — a poll served entirely from
        # cache must not present itself as a successful update.
        if not tracked_to_fetch or errors < len(tracked_to_fetch):
            self.last_success_time = datetime.now(UTC)

        self.live = (
            live_couriers(
                [
                    (
                        {} if key in stale_keys else raws_by_key[key][2],
                        parcel,
                    )
                    for key, parcel in entries
                ]
            )
            if live_tracking_enabled(self.config_entry.options)
            else {}
        )

        now = dt_util.now()
        self._current_tier_minutes = _hottest_tier_minutes(normalized_active, now)
        self.update_interval = _next_update_interval(
            now, self._current_tier_minutes, self.config_entry.entry_id
        )
        if self.update_interval is not None and any(
            courier["position"] for courier in self.live.values()
        ):
            self.update_interval = min(
                self.update_interval, live_poll_interval(self.config_entry.entry_id)
            )
        return normalized_active

    def _fire_change_events(self, parcels: list[dict]) -> None:
        """Fire the incoming event set for this cycle's parcels."""
        fire_incoming_change_events(
            self.hass,
            parcels,
            self._known_state,
            self._known_delivery_times,
            self._device_id(),
        )
