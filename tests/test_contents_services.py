"""Tests for the contents action, the track_parcel field and the store lifecycle."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.bpost.account.coordinator import BpostAccountCoordinator
from custom_components.bpost.const import (
    CONF_BARCODE,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    CONF_EMAIL,
    CONF_PARCELS,
    CONF_POSTAL_CODE,
    CONF_SOURCE,
    CONF_TRACKING_CODE,
    DOMAIN,
    SOURCE_ACCOUNT,
)
from custom_components.bpost.tracking import coordinator as module
from custom_components.bpost.tracking.coordinator import BpostCoordinator

from .tracking.payloads import (
    BARCODE as ACTIVE_CODE,
    POSTAL_CODE,
    active_item,
    delivered_item,
)

ACCOUNT_CODE = "EXAMPLE-IN"
ACCOUNT_DELIVERED = "EXAMPLE-DONE"
UNTRACKED = "323456789077"
SECOND_POSTAL_CODE = "9000"
CLIENT = "custom_components.bpost.tracking.api.BpostApiClient"
ACCOUNT_CLIENT = "custom_components.bpost.account.client.BpostAccountClient"
STORE_KEY = f"{DOMAIN}.contents.%s"
RECENT_DAY = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()


def _parcel_for(barcode, *_args, **_kwargs):
    return active_item(barcode)


def _summaries() -> list[dict]:
    return [
        {
            "itemCode": ACCOUNT_CODE,
            "userType": "RECEIVER",
            "currentStatus": "PROCESSING",
        },
        {
            "itemCode": ACCOUNT_DELIVERED,
            "userType": "RECEIVER",
            "currentStatus": "DELIVERED",
            "actualDeliveryTime": {"day": RECENT_DAY, "time": "12:00"},
        },
    ]


async def _setup(
    hass,
    codes: list[str] | None = None,
    unique_id: str = POSTAL_CODE,
    postal_code: str = POSTAL_CODE,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=unique_id,
        options={
            CONF_PARCELS: [{CONF_BARCODE: code} for code in codes or []],
            CONF_POSTAL_CODE: postal_code,
        },
    )
    entry.add_to_hass(hass)
    with patch(f"{CLIENT}.async_get_parcel", new=AsyncMock(side_effect=_parcel_for)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def _setup_account(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="account:me@example.test",
        data={
            CONF_SOURCE: SOURCE_ACCOUNT,
            CONF_EMAIL: "me@example.test",
            "access_token": "a",
            "refresh_token": "r",
        },
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 5,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(
            f"{ACCOUNT_CLIENT}.async_get_parcel_summaries",
            new=AsyncMock(return_value=_summaries()),
        ),
        patch(f"{ACCOUNT_CLIENT}.async_get_letters", new=AsyncMock(return_value=[])),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


@contextmanager
def _polls():
    with (
        patch(f"{CLIENT}.async_get_parcel", new=AsyncMock(side_effect=_parcel_for)),
        patch(
            f"{ACCOUNT_CLIENT}.async_get_parcel_summaries",
            new=AsyncMock(return_value=_summaries()),
        ),
        patch(f"{ACCOUNT_CLIENT}.async_get_letters", new=AsyncMock(return_value=[])),
    ):
        yield


class _Polled:
    def __init__(self, *mocks):
        self.mocks = mocks

    def assert_not_polled(self) -> None:
        for mock in self.mocks:
            mock.assert_not_called()


@contextmanager
def _no_poll():
    """Patch every carrier fetch and refresh request so a call can be proven poll-free."""
    with (
        patch(f"{CLIENT}.async_get_parcel", new=AsyncMock()) as tracking,
        patch(
            f"{ACCOUNT_CLIENT}.async_get_parcel_summaries", new=AsyncMock()
        ) as summaries,
        patch(f"{ACCOUNT_CLIENT}.async_get_letters", new=AsyncMock()) as letters,
        patch.object(BpostCoordinator, "async_request_refresh", AsyncMock()) as hub,
        patch.object(
            BpostAccountCoordinator, "async_request_refresh", AsyncMock()
        ) as account,
    ):
        yield _Polled(tracking, summaries, letters, hub, account)


async def _call_quiet(hass, service: str, data: dict) -> None:
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()


async def _call(hass, service: str, data: dict) -> None:
    with _polls():
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
        await hass.async_block_till_done()
        # A refresh requested inside the debouncer's cooldown runs after it.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await hass.async_block_till_done()


def _contents(entry: MockConfigEntry, code: str) -> str | None:
    data = entry.runtime_data.coordinator.data
    parcels = (
        [p for bucket in data.values() for p in bucket]
        if isinstance(data, dict)
        else data
    )
    return {p["barcode"]: p for p in parcels}[code]["contents"]


def _store(entry: MockConfigEntry):
    return entry.runtime_data.coordinator.contents_store


async def test_a_parcel_has_no_contents_without_a_stored_value(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    assert _contents(entry, ACTIVE_CODE) is None


async def test_update_contents_sets_replaces_and_clears(hass):
    entry = await _setup(hass, [ACTIVE_CODE])

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": " Running  shoes "},
    )
    assert _contents(entry, ACTIVE_CODE) == "Running shoes"

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Winter socks"},
    )
    assert _contents(entry, ACTIVE_CODE) == "Winter socks"

    await _call(
        hass, "update_contents", {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "  "}
    )
    assert _contents(entry, ACTIVE_CODE) is None


async def test_update_contents_without_text_clears(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )

    await _call(hass, "update_contents", {CONF_TRACKING_CODE: ACTIVE_CODE})

    assert _contents(entry, ACTIVE_CODE) is None


async def test_update_contents_normalizes_the_code(hass):
    entry = await _setup(hass, ["EXAMPLE000999"])
    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: " example000999 ", "contents": "Running shoes"},
    )
    assert _store(entry).get("EXAMPLE000999") == "Running shoes"


async def test_update_contents_works_for_a_code_that_is_not_tracked(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: UNTRACKED, "contents": "Running shoes"},
    )

    assert _store(entry).get(UNTRACKED) == "Running shoes"
    assert entry.options[CONF_PARCELS] == [{CONF_BARCODE: ACTIVE_CODE}]


async def test_update_contents_updates_listeners_only_when_something_changed(hass):
    await _setup(hass, [ACTIVE_CODE])
    data = {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"}
    with (
        _no_poll() as polled,
        patch.object(
            BpostCoordinator, "async_update_listeners", autospec=True
        ) as listeners,
    ):
        await _call(hass, "update_contents", data)
        assert listeners.call_count == 1
        await _call(hass, "update_contents", data)
        assert listeners.call_count == 1
        await _call(hass, "update_contents", {CONF_TRACKING_CODE: UNTRACKED})
        assert listeners.call_count == 1
    polled.assert_not_polled()


async def test_an_unchanged_value_writes_nothing(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    store = _store(entry)
    with patch.object(store._store, "async_delay_save") as save:
        assert store.async_set(ACTIVE_CODE, "Running shoes") is True
        assert save.call_count == 1
        assert store.async_set(ACTIVE_CODE, " Running shoes ") is False
        assert store.async_set(UNTRACKED, None) is False
        assert save.call_count == 1


async def test_update_contents_rejects_an_empty_code(hass):
    await _setup(hass)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "update_contents", {CONF_TRACKING_CODE: " "})


async def test_update_contents_needs_a_loaded_entry(hass):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "update_contents",
            {CONF_TRACKING_CODE: ACTIVE_CODE},
            blocking=True,
        )


async def test_update_contents_ignores_an_entry_that_is_not_loaded(hass):
    entry = await _setup(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    with pytest.raises(ServiceValidationError):
        await _call(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
        )


async def test_track_parcel_stores_contents_for_a_new_code(hass):
    entry = await _setup(hass)
    await _call(
        hass,
        "track_parcel",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )

    assert entry.options[CONF_PARCELS] == [{CONF_BARCODE: ACTIVE_CODE}]
    assert _contents(entry, ACTIVE_CODE) == "Running shoes"


async def test_track_parcel_without_contents_is_unchanged(hass):
    entry = await _setup(hass)
    await _call(hass, "track_parcel", {CONF_TRACKING_CODE: ACTIVE_CODE})

    assert _store(entry).get(ACTIVE_CODE) is None
    assert _contents(entry, ACTIVE_CODE) is None


async def test_track_parcel_replaces_and_clears_contents_of_a_tracked_code(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    track = {CONF_TRACKING_CODE: ACTIVE_CODE}

    await _call(hass, "track_parcel", {**track, "contents": "Running shoes"})
    assert _contents(entry, ACTIVE_CODE) == "Running shoes"

    await _call(hass, "track_parcel", {**track, "contents": "Winter socks"})
    assert _contents(entry, ACTIVE_CODE) == "Winter socks"

    await _call(hass, "track_parcel", {**track, "contents": ""})
    assert _contents(entry, ACTIVE_CODE) is None
    assert entry.options[CONF_PARCELS] == [{CONF_BARCODE: ACTIVE_CODE}]


async def test_track_parcel_unchanged_contents_updates_listeners_once(hass):
    await _setup(hass, [ACTIVE_CODE])
    data = {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"}
    with (
        _no_poll() as polled,
        patch.object(
            BpostCoordinator, "async_update_listeners", autospec=True
        ) as listeners,
    ):
        await _call(hass, "track_parcel", data)
        await _call(hass, "track_parcel", data)
        assert listeners.call_count == 1
    polled.assert_not_polled()


async def test_track_parcel_with_contents_needs_a_loaded_hub(hass):
    entry = await _setup(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    with pytest.raises(ServiceValidationError):
        await _call(
            hass,
            "track_parcel",
            {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
        )


async def test_untrack_parcel_drops_the_contents(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )

    await _call(hass, "untrack_parcel", {CONF_TRACKING_CODE: ACTIVE_CODE})

    assert _store(entry).get(ACTIVE_CODE) is None
    assert entry.options[CONF_PARCELS] == []


async def test_untrack_parcel_skips_a_hub_that_is_not_loaded(hass):
    asleep = await _setup(hass, [ACTIVE_CODE])
    entry = await _setup(hass, [], unique_id="second", postal_code=SECOND_POSTAL_CODE)
    # _resolve_entry takes the first hub; unload it, leaving a stale store to skip.
    assert await hass.config_entries.async_unload(asleep.entry_id)
    assert entry.state is ConfigEntryState.LOADED

    await hass.services.async_call(
        DOMAIN, "untrack_parcel", {CONF_TRACKING_CODE: ACTIVE_CODE}, blocking=True
    )

    assert asleep.options[CONF_PARCELS] == []


async def test_a_stored_value_survives_a_restart_of_the_entry(hass, hass_storage):
    entry = await _setup(hass, [ACTIVE_CODE])
    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )
    await _store(entry)._store.async_save(_store(entry)._data_to_save())

    assert await hass.config_entries.async_unload(entry.entry_id)
    with _polls():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert _contents(entry, ACTIVE_CODE) == "Running shoes"


async def test_an_entry_without_a_store_file_sets_up_and_loads_empty(
    hass, hass_storage
):
    assert not [key for key in hass_storage if key.startswith(f"{DOMAIN}.contents.")]
    entry = await _setup(hass, [ACTIVE_CODE])
    assert entry.state is ConfigEntryState.LOADED
    assert _contents(entry, ACTIVE_CODE) is None


@pytest.mark.parametrize("kind", ["hub", "account"])
async def test_removing_the_entry_removes_its_store(hass, hass_storage, kind):
    if kind == "hub":
        entry, code = await _setup(hass, [ACTIVE_CODE]), ACTIVE_CODE
    else:
        entry, code = await _setup_account(hass), ACCOUNT_CODE
    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: code, "contents": "Running shoes"},
    )
    store = _store(entry)
    await store._store.async_save(store._data_to_save())
    key = STORE_KEY % entry.entry_id
    assert key in hass_storage

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


async def test_a_contents_change_alone_fires_no_event(hass):
    await _setup(hass, [ACTIVE_CODE])
    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_status_changed", events.append)
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", events.append)
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", events.append)

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )

    assert events == []


# ---------------------------------------------------------------------------
# overlay on the coordinators
# ---------------------------------------------------------------------------


async def test_user_contents_reaches_the_delivered_list_and_events(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    coordinator = entry.runtime_data.coordinator
    coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 10,
        },
    )
    delivered = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", delivered.append)

    with patch(
        f"{CLIENT}.async_get_parcel",
        new=AsyncMock(return_value=delivered_item(ACTIVE_CODE)),
    ):
        await coordinator._async_update_data()
        await hass.async_block_till_done()

    assert coordinator.delivered[0]["contents"] == "Running shoes"
    assert delivered[0].data["contents"] == "Running shoes"


async def test_user_contents_overlays_the_carrier_value(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    coordinator = entry.runtime_data.coordinator
    real = module.normalize_parcel

    def carrier_text(raw, **kwargs):
        parcel = real(raw, **kwargs)
        parcel["contents"] = "Carrier text"
        return parcel

    with (
        patch.object(module, "normalize_parcel", side_effect=carrier_text),
        patch(
            f"{CLIENT}.async_get_parcel",
            new=AsyncMock(return_value=active_item(ACTIVE_CODE)),
        ),
    ):
        assert (await coordinator._async_update_data())[0]["contents"] == (
            "Carrier text"
        )
        coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")
        assert (await coordinator._async_update_data())[0]["contents"] == (
            "Running shoes"
        )
        coordinator.contents_store.async_set(ACTIVE_CODE, None)
        assert (await coordinator._async_update_data())[0]["contents"] == (
            "Carrier text"
        )


async def test_account_overlay_covers_active_and_delivered(hass):
    account = await _setup_account(hass)
    coordinator = account.runtime_data.coordinator
    assert isinstance(coordinator, BpostAccountCoordinator)
    coordinator.contents_store.async_set(ACCOUNT_CODE, "Running shoes")
    coordinator.contents_store.async_set(ACCOUNT_DELIVERED, "Winter socks")

    with _polls():
        data = await coordinator._async_update_data()

    assert data["incoming_active"][0]["contents"] == "Running shoes"
    assert data["incoming_delivered"][0]["contents"] == "Winter socks"


async def test_known_codes_list_every_code_the_entry_holds(hass):
    hub = await _setup(hass, [ACTIVE_CODE])
    account = await _setup_account(hass)

    assert hub.runtime_data.coordinator.known_codes == {ACTIVE_CODE}
    assert account.runtime_data.coordinator.known_codes == {
        ACCOUNT_CODE,
        ACCOUNT_DELIVERED,
    }


async def test_account_entries_take_contents_too(hass):
    account = await _setup_account(hass)

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACCOUNT_CODE, "contents": "Running shoes"},
    )

    assert _contents(account, ACCOUNT_CODE) == "Running shoes"


# ---------------------------------------------------------------------------
# several entries
# ---------------------------------------------------------------------------


async def test_update_contents_goes_to_the_entry_that_lists_the_code(hass):
    hub = await _setup(hass, [ACTIVE_CODE])
    account = await _setup_account(hass)

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )

    assert _store(hub).get(ACTIVE_CODE) == "Running shoes"
    assert _store(account).get(ACTIVE_CODE) is None


async def test_update_contents_goes_to_every_entry_that_lists_the_code(hass):
    home = await _setup(hass, [ACTIVE_CODE])
    work = await _setup(
        hass, [ACTIVE_CODE], unique_id="second", postal_code=SECOND_POSTAL_CODE
    )

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
    )

    assert _store(home).get(ACTIVE_CODE) == "Running shoes"
    assert _store(work).get(ACTIVE_CODE) == "Running shoes"


async def test_update_contents_reaches_a_hub_and_an_account_alike(hass):
    hub = await _setup(hass, [ACCOUNT_CODE])
    account = await _setup_account(hass)

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACCOUNT_CODE, "contents": "Running shoes"},
    )

    assert _store(hub).get(ACCOUNT_CODE) == "Running shoes"
    assert _store(account).get(ACCOUNT_CODE) == "Running shoes"


async def test_update_contents_with_several_entries_and_no_match_needs_an_entry(hass):
    hub = await _setup(hass, [ACTIVE_CODE])
    account = await _setup_account(hass)

    with pytest.raises(ServiceValidationError) as error:
        await _call(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: UNTRACKED, "contents": "Running shoes"},
        )

    assert error.value.translation_key == "update_contents_entry_required"
    assert _store(hub).get(UNTRACKED) is None
    assert _store(account).get(UNTRACKED) is None


async def test_config_entry_id_restricts_and_stores_an_unknown_code(hass):
    hub = await _setup(hass, [ACTIVE_CODE])
    account = await _setup_account(hass)

    await _call(
        hass,
        "update_contents",
        {
            CONF_TRACKING_CODE: UNTRACKED,
            "contents": "Running shoes",
            "config_entry_id": account.entry_id,
        },
    )
    await _call(
        hass,
        "update_contents",
        {
            CONF_TRACKING_CODE: ACTIVE_CODE,
            "contents": "Winter socks",
            "config_entry_id": hub.entry_id,
        },
    )

    assert _store(account).get(UNTRACKED) == "Running shoes"
    assert _store(hub).get(UNTRACKED) is None
    assert _store(hub).get(ACTIVE_CODE) == "Winter socks"
    assert _store(account).get(ACTIVE_CODE) is None


async def test_config_entry_id_must_name_a_loaded_entry(hass):
    await _setup(hass, [ACTIVE_CODE])
    with pytest.raises(ServiceValidationError):
        await _call(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: ACTIVE_CODE, "config_entry_id": "missing"},
        )


# ---------------------------------------------------------------------------
# service registration
# ---------------------------------------------------------------------------


async def test_an_account_alone_registers_only_update_contents(hass):
    account = await _setup_account(hass)

    assert hass.services.has_service(DOMAIN, "update_contents")
    assert not hass.services.has_service(DOMAIN, "track_parcel")
    assert not hass.services.has_service(DOMAIN, "untrack_parcel")

    assert await hass.config_entries.async_unload(account.entry_id)
    assert not hass.services.has_service(DOMAIN, "update_contents")


async def test_unloading_one_entry_keeps_the_services_the_others_need(hass):
    hub = await _setup(hass, [ACTIVE_CODE])
    account = await _setup_account(hass)
    assert hass.services.has_service(DOMAIN, "track_parcel")

    assert await hass.config_entries.async_unload(hub.entry_id)
    assert hass.services.has_service(DOMAIN, "update_contents")
    assert not hass.services.has_service(DOMAIN, "track_parcel")

    assert await hass.config_entries.async_unload(account.entry_id)
    assert not hass.services.has_service(DOMAIN, "update_contents")


async def test_a_hub_after_an_account_still_registers_the_hub_services(hass):
    await _setup_account(hass)
    await _setup(hass, [ACTIVE_CODE])

    assert hass.services.has_service(DOMAIN, "track_parcel")
    assert hass.services.has_service(DOMAIN, "untrack_parcel")


# ---------------------------------------------------------------------------
# a contents change never polls bpost
# ---------------------------------------------------------------------------


async def test_update_contents_does_not_poll_a_hub(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    with _no_poll() as polled:
        await _call_quiet(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
        )
    polled.assert_not_polled()
    assert _contents(entry, ACTIVE_CODE) == "Running shoes"


async def test_update_contents_does_not_poll_an_account(hass):
    entry = await _setup_account(hass)
    with _no_poll() as polled:
        await _call_quiet(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: ACCOUNT_CODE, "contents": "Running shoes"},
        )
    polled.assert_not_polled()
    assert _contents(entry, ACCOUNT_CODE) == "Running shoes"


async def test_track_parcel_on_a_tracked_code_does_not_poll(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    with _no_poll() as polled:
        await _call_quiet(
            hass,
            "track_parcel",
            {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
        )
    polled.assert_not_polled()
    assert _contents(entry, ACTIVE_CODE) == "Running shoes"


@pytest.mark.parametrize("kind", ["hub", "account"])
async def test_listeners_fire_once_per_real_change_per_coordinator(hass, kind):
    if kind == "hub":
        entry, code, cls = (
            await _setup(hass, [ACTIVE_CODE]),
            ACTIVE_CODE,
            BpostCoordinator,
        )
    else:
        entry, code, cls = (
            await _setup_account(hass),
            ACCOUNT_CODE,
            BpostAccountCoordinator,
        )
    with patch.object(cls, "async_update_listeners", autospec=True) as listeners:
        for text, expected in (
            ("Running shoes", 1),
            ("Running shoes", 1),
            ("Winter socks", 2),
            (None, 3),
            (None, 3),
        ):
            await _call_quiet(
                hass,
                "update_contents",
                {CONF_TRACKING_CODE: code, **({"contents": text} if text else {})},
            )
            assert listeners.call_count == expected
    assert _contents(entry, code) is None


async def test_clearing_a_code_no_entry_lists_updates_nobody(hass):
    hub = await _setup(hass, [ACTIVE_CODE])
    with (
        _no_poll() as polled,
        patch.object(BpostCoordinator, "async_update_listeners") as listeners,
    ):
        await _call_quiet(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: UNTRACKED, "config_entry_id": hub.entry_id},
        )
    listeners.assert_not_called()
    polled.assert_not_polled()


async def test_two_entries_listing_the_code_are_both_reapplied_without_a_poll(hass):
    home = await _setup(hass, [ACTIVE_CODE])
    work = await _setup(
        hass, [ACTIVE_CODE], unique_id="second", postal_code=SECOND_POSTAL_CODE
    )
    with (
        _no_poll() as polled,
        patch.object(
            BpostCoordinator, "async_update_listeners", autospec=True
        ) as listeners,
    ):
        await _call_quiet(
            hass,
            "update_contents",
            {CONF_TRACKING_CODE: ACTIVE_CODE, "contents": "Running shoes"},
        )
    polled.assert_not_polled()
    assert listeners.call_count == 2
    assert _contents(home, ACTIVE_CODE) == "Running shoes"
    assert _contents(work, ACTIVE_CODE) == "Running shoes"


async def test_a_contents_change_alone_fires_no_event_on_an_account(hass):
    await _setup_account(hass)
    events = []
    for name in ("parcel_status_changed", "parcel_registered", "parcel_delivered"):
        hass.bus.async_listen(f"{DOMAIN}_{name}", events.append)

    await _call_quiet(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: ACCOUNT_CODE, "contents": "Running shoes"},
    )

    assert events == []


# ---------------------------------------------------------------------------
# async_reapply_contents on the coordinators
# ---------------------------------------------------------------------------


def _account_client(summaries: list[dict]) -> AsyncMock:
    client = AsyncMock()
    client.async_get_parcel_summaries.return_value = summaries
    client.async_get_letters.return_value = []
    return client


def _account_coordinator(hass, summaries: list[dict]) -> BpostAccountCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 10,
        },
    )
    entry.add_to_hass(hass)
    return BpostAccountCoordinator(hass, _account_client(summaries), entry)


async def test_reapply_reaches_every_account_list(hass):
    summaries = [
        {
            "itemCode": "IN-ACTIVE",
            "userType": "RECEIVER",
            "currentStatus": "PROCESSING",
        },
        {
            "itemCode": "IN-DONE",
            "userType": "RECEIVER",
            "currentStatus": "DELIVERED",
            "actualDeliveryTime": {"day": RECENT_DAY, "time": "12:00"},
        },
        {"itemCode": "OUT-ACTIVE", "userType": "SENDER", "currentStatus": "PROCESSING"},
        {
            "itemCode": "OUT-DONE",
            "userType": "SENDER",
            "currentStatus": "DELIVERED",
            "actualDeliveryTime": {"day": RECENT_DAY, "time": "12:00"},
        },
    ]
    coordinator = _account_coordinator(hass, summaries)
    coordinator.data = await coordinator._async_update_data()
    for bucket in coordinator.data.values():
        assert len(bucket) == 1

    for code in ("IN-ACTIVE", "IN-DONE", "OUT-ACTIVE", "OUT-DONE"):
        coordinator.contents_store.async_set(code, f"Text {code}")
    coordinator.async_reapply_contents()

    assert {
        name: bucket[0]["contents"] for name, bucket in coordinator.data.items()
    } == {
        "incoming_active": "Text IN-ACTIVE",
        "incoming_delivered": "Text IN-DONE",
        "outgoing_active": "Text OUT-ACTIVE",
        "outgoing_delivered": "Text OUT-DONE",
    }

    coordinator.contents_store.async_set("IN-DONE", None)
    coordinator.async_reapply_contents()
    assert coordinator.data["incoming_delivered"][0]["contents"] is None
    assert coordinator.data["incoming_active"][0]["contents"] == "Text IN-ACTIVE"
    coordinator._client.async_get_parcel_summaries.assert_awaited_once()


async def test_a_barcode_less_account_parcel_stays_empty_through_reapply_and_a_poll(
    hass,
):
    coordinator = _account_coordinator(
        hass, [{"userType": "RECEIVER", "currentStatus": "PROCESSING"}]
    )
    coordinator.data = await coordinator._async_update_data()
    parcel = coordinator.data["incoming_active"][0]
    assert parcel["barcode"] is None
    coordinator.contents_store.async_set("SOMETHING-ELSE", "Running shoes")

    coordinator.async_reapply_contents()
    assert parcel["contents"] is None

    data = await coordinator._async_update_data()
    assert data["incoming_active"][0]["contents"] is None


async def test_reapply_before_the_first_poll_is_harmless(hass):
    hub = BpostCoordinator(hass, AsyncMock(), MockConfigEntry(domain=DOMAIN))
    hub.delivered = []
    hub.async_reapply_contents()
    account = _account_coordinator(hass, [])
    account.async_reapply_contents()


async def test_reapply_reaches_delivered_hub_parcels_without_a_fetch(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    coordinator = entry.runtime_data.coordinator
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 10,
        },
    )
    with patch(
        f"{CLIENT}.async_get_parcel",
        new=AsyncMock(return_value=delivered_item(ACTIVE_CODE)),
    ):
        coordinator.data = await coordinator._async_update_data()
    assert coordinator.delivered[0]["barcode"] == ACTIVE_CODE

    with _no_poll() as polled:
        coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")
        coordinator.async_reapply_contents()
    polled.assert_not_polled()

    assert coordinator.delivered[0]["contents"] == "Running shoes"


async def test_a_hub_response_with_another_barcode_keeps_the_text(hass):
    entry = await _setup(hass, [ACTIVE_CODE])
    coordinator = entry.runtime_data.coordinator
    other = {**active_item(ACTIVE_CODE), "itemCode": "EXAMPLE-OTHER"}
    with patch(f"{CLIENT}.async_get_parcel", new=AsyncMock(return_value=other)):
        coordinator.data = await coordinator._async_update_data()
    assert coordinator.data[0]["barcode"] == ACTIVE_CODE

    coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")
    coordinator.async_reapply_contents()
    assert coordinator.data[0]["contents"] == "Running shoes"

    with patch(f"{CLIENT}.async_get_parcel", new=AsyncMock(return_value=other)):
        assert (await coordinator._async_update_data())[0]["contents"] == (
            "Running shoes"
        )


async def _assert_list_sensor_changes(hass, entry, code):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_incoming_parcels"
    )
    changes = []
    async_track_state_change_event(hass, entity_id, changes.append)

    await _call(
        hass,
        "update_contents",
        {CONF_TRACKING_CODE: code, "contents": "Running shoes"},
    )

    assert len(changes) == 1
    assert changes[0].data["old_state"].attributes["parcels"][0]["contents"] is None
    assert (
        changes[0].data["new_state"].attributes["parcels"][0]["contents"]
        == "Running shoes"
    )


async def test_a_contents_change_reaches_the_list_sensor(hass):
    """The sensor publishes the parcel dicts themselves, so they must be new."""
    entry = await _setup(hass, [ACTIVE_CODE])
    await _assert_list_sensor_changes(hass, entry, ACTIVE_CODE)


async def test_a_contents_change_reaches_the_account_list_sensor(hass):
    entry = await _setup_account(hass)
    await _assert_list_sensor_changes(hass, entry, ACCOUNT_CODE)
