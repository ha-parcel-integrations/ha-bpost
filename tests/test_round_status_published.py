"""The round's positions stay out of ``raw``; the stop count goes in."""

from __future__ import annotations

import pytest

from custom_components.bpost.const import ParcelStatus
from custom_components.bpost.round_status import published_raw, round_status_key_names

_ROUND = {
    "nrOfStopsUntilTarget": "4",
    "progressUntilTarget": None,
    "lastKnownLocation": {"latitude": "50.8", "longitude": "4.3"},
    "targetLocation": {"latitude": "50.9", "longitude": "4.4"},
}


def test_positions_are_dropped_and_the_input_left_alone():
    raw = {"itemOnRoundStatus": dict(_ROUND), "autoRefreshTimeInSeconds": 30}
    published = published_raw(raw, ParcelStatus.OUT_FOR_DELIVERY)
    assert published["itemOnRoundStatus"] == {
        "nrOfStopsUntilTarget": "4",
        "progressUntilTarget": None,
    }
    assert published["autoRefreshTimeInSeconds"] == 30
    assert published["stops_away"] == 4
    assert "50.8" not in str(published)
    assert raw["itemOnRoundStatus"]["lastKnownLocation"]


@pytest.mark.parametrize(
    ("stops", "expected"),
    [("0", 0), (3, 3), ("x", None), (None, None), (-1, None), (True, None)],
)
def test_stops_away_reads_the_stop_count(stops, expected):
    raw = {"itemOnRoundStatus": {"nrOfStopsUntilTarget": stops}}
    published = published_raw(raw, ParcelStatus.OUT_FOR_DELIVERY)
    assert published["stops_away"] == expected


def test_no_stop_count_outside_out_for_delivery():
    raw = {"itemOnRoundStatus": dict(_ROUND)}
    assert published_raw(raw, ParcelStatus.IN_TRANSIT)["stops_away"] is None


def test_no_round_still_sets_the_key():
    assert published_raw({}, ParcelStatus.OUT_FOR_DELIVERY) == {"stops_away": None}


def test_round_key_names_come_from_bpost_s_own_record():
    assert round_status_key_names({"itemOnRoundStatus": dict(_ROUND)}) == sorted(_ROUND)
    assert round_status_key_names({}) is None
