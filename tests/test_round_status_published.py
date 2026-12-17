"""The round's positions stay out of ``raw``; the stop count goes in."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.bpost.const import ParcelStatus
from custom_components.bpost.round_status import (
    courier_position,
    live_couriers,
    live_poll_interval,
    published_raw,
    round_status_key_names,
)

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


@pytest.fixture
def _fresh_shape_warning(monkeypatch):
    monkeypatch.setattr(
        "custom_components.bpost.round_status._warned_position_shape", False
    )


@pytest.mark.parametrize(
    "location",
    [
        {"latitude": "50.8", "longitude": "4.3"},
        {"latitude": 50.8, "longitude": 4.3},
        {"lat": "50.8", "long": "4.3"},
    ],
)
def test_courier_position_reads_both_spellings(location):
    raw = {"itemOnRoundStatus": {"lastKnownLocation": location}}
    assert courier_position(raw) == {"latitude": 50.8, "longitude": 4.3}


@pytest.mark.usefixtures("_fresh_shape_warning")
@pytest.mark.parametrize("location", [None, "", [], {}])
def test_no_position_is_silent(location, caplog):
    assert (
        courier_position({"itemOnRoundStatus": {"lastKnownLocation": location}}) is None
    )
    assert courier_position({}) is None
    assert "cannot read" not in caplog.text


@pytest.mark.parametrize(
    "location",
    [
        {"x": "50.8", "y": "4.3"},
        {"latitude": "north", "longitude": "4.3"},
        {"latitude": "95", "longitude": "4.3"},
        {"latitude": "0", "longitude": "0"},
        {"latitude": "nan", "longitude": "4.3"},
        {"latitude": True, "longitude": "4.3"},
        "50.8,4.3",
    ],
)
@pytest.mark.usefixtures("_fresh_shape_warning")
def test_an_unreadable_position_warns_once_without_values(location, caplog):
    raw = {"itemOnRoundStatus": {"lastKnownLocation": location}}
    assert courier_position(raw) is None
    assert courier_position(raw) is None
    assert caplog.text.count("cannot read") == 1
    assert "50.8" not in caplog.text


def test_live_couriers_only_lists_parcels_out_for_delivery():
    raw = {
        "itemOnRoundStatus": {
            "nrOfStopsUntilTarget": "3",
            "lastKnownLocation": {"latitude": "50.8", "longitude": "4.3"},
        }
    }
    pairs = [
        (raw, {"barcode": "A", "status": ParcelStatus.OUT_FOR_DELIVERY}),
        (raw, {"barcode": "B", "status": ParcelStatus.IN_TRANSIT}),
        (raw, {"barcode": None, "status": ParcelStatus.OUT_FOR_DELIVERY}),
        ({}, {"barcode": "C", "status": ParcelStatus.OUT_FOR_DELIVERY}),
    ]
    assert live_couriers(pairs) == {
        "A": {"position": {"latitude": 50.8, "longitude": 4.3}, "stops_away": 3},
        "C": {"position": None, "stops_away": None},
    }


def test_live_poll_interval_is_two_minutes_plus_under_a_minute():
    interval = live_poll_interval("entry")
    assert interval == live_poll_interval("entry")
    assert timedelta(minutes=2) <= interval < timedelta(minutes=3)
