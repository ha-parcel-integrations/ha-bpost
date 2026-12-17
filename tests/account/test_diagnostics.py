"""Account credential redaction tests."""

from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.diagnostics import async_redact_data
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bpost.account.coordinator import BpostAccountCoordinator
from custom_components.bpost.const import DOMAIN
from custom_components.bpost.diagnostics import (
    TO_REDACT,
    async_get_config_entry_diagnostics,
)

from .letters_payload import LETTERS_IMAGES


def test_account_credentials_and_personal_fields_are_redacted():
    redacted = async_redact_data(
        {
            "email": "person@example.test",
            "access_token": "secret",
            "receiver": {"phone": "123"},
        },
        TO_REDACT,
    )
    assert redacted["email"] == "**REDACTED**"
    assert redacted["access_token"] == "**REDACTED**"
    assert redacted["receiver"] == "**REDACTED**"


async def test_account_diagnostics_keep_the_letter_shape_but_not_sender_or_link(hass):
    client = AsyncMock()
    client.async_get_parcel_summaries.return_value = []
    client.async_get_letters.return_value = LETTERS_IMAGES
    coordinator = BpostAccountCoordinator(hass, client, MockConfigEntry(domain=DOMAIN))
    coordinator.data = await coordinator._async_update_data()
    entry = MagicMock()
    entry.data = {}
    entry.options = {}
    entry.runtime_data.coordinator = coordinator
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["counts"]["letters"] == 2
    letter = result["letters"][1]
    assert letter["sender"] == "**REDACTED**"
    assert letter["raw"]["sender"] == "**REDACTED**"
    assert letter["raw"]["imageUrl"] == "**REDACTED**"
    assert letter["raw"]["imageRefId"] == "**REDACTED**"
    assert letter["raw"]["trackingId"] == "**REDACTED**"
    assert letter["raw"]["plannedDistributionDate"] == "2026-10-02"
    assert letter["raw"]["actions"] == {"shareAllowed": True}
    assert "sig=" not in str(result)


async def test_account_diagnostics_name_the_round_keys_without_the_position(hass):
    client = AsyncMock()
    client.async_get_parcel_summaries.return_value = [
        {
            "itemCode": "IN",
            "userType": "RECEIVER",
            "currentStatus": "ON_THE_WAY_TO_YOU",
            "itemOnRoundStatus": {
                "nrOfStopsUntilTarget": "3",
                "lastKnownLocation": {"latitude": 50.8, "longitude": 4.3},
            },
        },
        {"itemCode": "OTHER", "userType": "RECEIVER", "currentStatus": "PROCESSING"},
    ]
    client.async_get_letters.return_value = []
    coordinator = BpostAccountCoordinator(hass, client, MockConfigEntry(domain=DOMAIN))
    coordinator.data = await coordinator._async_update_data()
    entry = MagicMock()
    entry.data = {}
    entry.options = {}
    entry.runtime_data.coordinator = coordinator

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["live_round_keys"] == [["lastKnownLocation", "nrOfStopsUntilTarget"]]
    assert result["couriers_on_map"] == 0
    assert "50.8" not in str(result)
