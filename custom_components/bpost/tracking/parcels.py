"""Canonical parcel shape, status mapping and list helpers.

Everything in this module is a **pure function** — no I/O, no Home Assistant
objects beyond the config entry's options (logging aside, which is the
established one-shot-warning pattern used throughout the suite).

Every field lookup below is reconstructed rather than read off this repo's
own wire. The one-shot WARNINGs in this module are the safety net a pre-1.0
release ships with: an unrecognised status, a first-seen ETA window or ``deliveryPoint``
object, or a pickup-point type not seen before all log once instead of silently
mis-mapping.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta, tzinfo
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry

from ..const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DEFAULT_DELIVERED_FILTER_AMOUNT,
    DEFAULT_DELIVERED_FILTER_TYPE,
    HISTORY_MAX_EVENTS,
    TRACKING_URL,
    ParcelStatus,
)
from ..measurements import dimensions_cm, weight_kg
from ..round_status import published_raw
from ..status import KNOWN_PROCESS_STEP_MAP, NEW_ISSUE_URL, map_known_process_step

_LOGGER = logging.getLogger(__name__)
_BRUSSELS = ZoneInfo("Europe/Brussels")

# The lowercase ``activeStep.name`` codes bpost has actually been seen to
# report that its own code vocabulary does not also spell. Everything else
# resolves through ``status.KNOWN_PROCESS_STEP_MAP`` below.
STATUS_MAP: dict[str, ParcelStatus] = {
    "delivered": ParcelStatus.DELIVERED,
    "delivered_kariboo_point": ParcelStatus.DELIVERED,
}

# ``activeStep.name`` is the same vocabulary as ``knownProcessStep`` with the
# case flattened, so matching it case-insensitively against bpost's own codes
# covers the names no fixture has shown us yet.
_NAME_MAP: dict[str, ParcelStatus] = {
    **{code.lower(): status for code, status in KNOWN_PROCESS_STEP_MAP.items()},
    **STATUS_MAP,
}


def _build_prefix_table() -> dict[str, ParcelStatus]:
    """Expand every known code into all of its leading ``_``-segment prefixes.

    ``out_for_delivery_byCar`` contributes ``out_for_delivery`` (and
    ``out_for_delivery_byCar`` itself, already an exact key); ``delivered``
    and ``delivered_kariboo_point`` both contribute ``delivered``. An unseen
    code is then matched by trying its own decreasing-length prefixes against
    this table (see :func:`_prefix_match`), which is what still covers a
    round mode or delivery method bpost has not shown us yet.
    """
    table: dict[str, ParcelStatus] = {}
    for key, status in _NAME_MAP.items():
        segments = key.split("_")
        for length in range(1, len(segments) + 1):
            prefix = "_".join(segments[:length])
            table.setdefault(prefix, status)
    return table


_PREFIX_TABLE = _build_prefix_table()


def _prefix_match(code: str) -> ParcelStatus | None:
    """Longest-prefix match of ``code``'s own segments against known codes."""
    segments = code.split("_")
    for length in range(len(segments), 0, -1):
        candidate = "_".join(segments[:length])
        status = _PREFIX_TABLE.get(candidate)
        if status is not None:
            return status
    return None


# One-shot warning bookkeeping, mirrored across the suite: log once per HA
# session, not on every poll.
_unmapped_statuses_logged: set[str] = set()
_echoed_barcode_mismatches_logged: set[tuple[str, str]] = set()
_eta_first_sighting_warned = False
_delivery_point_first_sighting_warned = False


def _warn_unmapped_status(code: str, *, prefix_status: ParcelStatus | None) -> None:
    """Log an unrecognised ``activeStep.name`` once, distinguishing the path taken.

    A prefix hit is a mitigation, not evidence — it still warns, with its own wording, so a field report says which path resolved
    it.
    """
    if code in _unmapped_statuses_logged:
        return
    _unmapped_statuses_logged.add(code)
    if prefix_status is not None:
        _LOGGER.warning(
            "Unrecognised bpost activeStep code — matched by prefix only. "
            "Help us confirm it: open an issue and paste this line: %s\n"
            "  activeStep.name=%s → reported as %r (prefix match)",
            NEW_ISSUE_URL,
            code,
            prefix_status.value,
        )
    else:
        _LOGGER.warning(
            "Unrecognised bpost activeStep code — help us map it. Open an "
            "issue and paste this line: %s\n"
            "  activeStep.name=%s → reported as 'unknown'",
            NEW_ISSUE_URL,
            code,
        )


def _warn_unmapped_known_process_step(code: str) -> None:
    """Log a ``knownProcessStep`` outside bpost's own vocabulary once.

    Unlike the ``activeStep.name`` warning this one means bpost added a code,
    so it is worth a report even when the name fallback still resolves it.
    """
    if code in _unmapped_statuses_logged:
        return
    _unmapped_statuses_logged.add(code)
    _LOGGER.warning(
        "Unrecognised bpost status code — help us map it. Open an issue and "
        "paste this line: %s\n"
        "  activeStep.knownProcessStep=%s",
        NEW_ISSUE_URL,
        code,
    )


def map_parcel_status(
    code: str | None, *, known_process_step: str | None = None
) -> ParcelStatus:
    """Map an ``activeStep`` to a canonical :class:`ParcelStatus`.

    ``knownProcessStep`` is bpost's own status code and is tried first — it is
    the same vocabulary the account route reports, so it resolves exactly.
    ``activeStep.name`` is the case-flattened fallback: exact lookup, then a
    defensive longest-prefix match, then ``unknown``. Every path but an exact
    hit logs a one-shot warning so the map can grow from field reports.
    """
    mapped = map_known_process_step(known_process_step)
    if mapped is not None:
        return mapped
    if known_process_step:
        _warn_unmapped_known_process_step(known_process_step)
    if not code:
        return ParcelStatus.UNKNOWN
    mapped = _NAME_MAP.get(code) or _NAME_MAP.get(code.lower())
    if mapped is not None:
        return mapped
    prefix_status = _prefix_match(code.lower())
    _warn_unmapped_status(code, prefix_status=prefix_status)
    return prefix_status if prefix_status is not None else ParcelStatus.UNKNOWN


def _warn_echoed_barcode_mismatch(supplied: str, echoed: str) -> None:
    """Log once per (supplied, echoed) pair that bpost echoed a different itemCode."""
    key = (supplied, echoed)
    if key in _echoed_barcode_mismatches_logged:
        return
    _echoed_barcode_mismatches_logged.add(key)
    _LOGGER.warning(
        "bpost echoed a different itemCode (%r) than the barcode being "
        "tracked (%r) — using the tracked value. Please open an issue (%s) "
        "and paste this line if this persists.",
        echoed,
        supplied,
        NEW_ISSUE_URL,
    )


def _warn_eta_first_sighting(raw_eta: Any) -> None:
    """Log once, ever, the first time ``expectedDeliveryTimeRange`` is populated.

    Now only fires for a shape other than the confirmed ``{day, time1, time2}``.
    """
    global _eta_first_sighting_warned  # noqa: PLW0603 -- one-shot flag must outlive the call; tests reset it
    if _eta_first_sighting_warned:
        return
    _eta_first_sighting_warned = True
    _LOGGER.warning(
        "bpost's expectedDeliveryTimeRange was populated for the first time "
        "(%r) — please open an issue (%s) and paste this line so the ETA "
        "window shape can be confirmed.",
        raw_eta,
        NEW_ISSUE_URL,
    )


def _warn_delivery_point_first_sighting(delivery_point: Any) -> None:
    """Log once, ever, the first time ``deliveryPoint`` is populated.

    ``deliveryPoint`` has never been observed populated, so its contents are
    unknown — only the key set is
    logged, never the values, until a fixture proves what is safe to show.
    """
    global _delivery_point_first_sighting_warned  # noqa: PLW0603 -- one-shot flag must outlive the call; tests reset it
    if _delivery_point_first_sighting_warned:
        return
    _delivery_point_first_sighting_warned = True
    keys = sorted(delivery_point.keys()) if isinstance(delivery_point, dict) else None
    _LOGGER.warning(
        "bpost's deliveryPoint was populated for the first time (keys=%r) — "
        "please open an issue (%s) and paste this line so its contents can "
        "be confirmed on the public tracker.",
        keys,
        NEW_ISSUE_URL,
    )


# Only the types a real parcel has shown. Another type still populates the
# pickup point, but logs once so it can be confirmed.
CONFIRMED_DELIVERY_POINT_TYPES = frozenset({"PARCEL_LOCKER", "POSTAL_POINT"})
_unconfirmed_delivery_point_types_logged: set[str] = set()


def _warn_unconfirmed_delivery_point_type(point_type: Any) -> None:
    """Log a ``deliveryPoint.type`` no real parcel has shown yet, once per type."""
    key = repr(point_type)
    if key in _unconfirmed_delivery_point_types_logged:
        return
    _unconfirmed_delivery_point_types_logged.add(key)
    _LOGGER.warning(
        "bpost reported a pickup point of a type not seen before (type=%s) — "
        "please open an issue (%s) and paste this line so it can be confirmed.",
        key,
        NEW_ISSUE_URL,
    )


def resolve_pickup_point(delivery_point: Any) -> tuple[bool, str | None]:
    """Return ``(pickup, pickup_point)`` from bpost's ``deliveryPoint``.

    bpost fills ``deliveryPoint`` as soon as a parcel is routed to a pickup
    point and leaves it ``null`` for a home delivery, so its presence is
    what tells the two apart — well before the parcel arrives.
    """
    if not isinstance(delivery_point, dict):
        return False, None
    if delivery_point.get("type") not in CONFIRMED_DELIVERY_POINT_TYPES:
        _warn_unconfirmed_delivery_point_type(delivery_point.get("type"))
    name = delivery_point.get("name")
    return True, name if isinstance(name, str) and name else None


def resolve_lang(language: str | None) -> str:
    """Return the bpost label language for ``language`` (``hass.config.language``).

    Limited to ``nl``/``fr``/``en``, defaulting to ``en`` — the source
    integration's behaviour, and the only three languages
    ``activeStep.label.main`` (and each history event's ``key``) is known to
    carry.
    """
    lang = (language or "en").split("-")[0].lower()
    return lang if lang in ("nl", "fr", "en") else "en"


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO 8601 string to an aware datetime, or ``None`` on failure.

    Naive values are treated as UTC so a list always sorts without crashing on
    a mixed set.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def to_iso_timestamp(value: Any) -> str | None:
    """Return an ISO 8601 string for a bpost timestamp field.

    Numbers are treated as **epoch milliseconds**; strings pass through
    untouched (their consumers are guarded by :func:`parse_iso`). No number has
    been observed for ``expectedDeliveryTimeRange.time1``/``.time2``, but the
    shape is unconfirmed, so this stays permissive rather than assuming a
    string.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return str(value)


def _event_timestamp(date: str | None, time: str | None) -> str | None:
    """Combine a bpost history event's separate ``date`` + ``time`` into one ISO string.

    Whether every event carries a ``time`` is unconfirmed; a bare date is
    treated as midnight rather than dropped.
    """
    if not date:
        return None
    return f"{date}T{time}:00" if time else f"{date}T00:00:00"


def _localized_text(node: Any, lang: str) -> str | None:
    """Return ``node[lang.upper()]["description"]``, falling back to English."""
    if not isinstance(node, dict):
        return None
    lang_node = node.get(lang.upper()) or node.get("EN")
    if isinstance(lang_node, dict):
        return lang_node.get("description")
    return None


def build_history(
    events: list | None, *, max_events: int = HISTORY_MAX_EVENTS, lang: str = "en"
) -> list[dict]:
    """Build the canonical ``history`` list from bpost's ``events`` array.

    bpost returns these **newest first**; the canonical contract is
    oldest → newest,
    capped at ``max_events``. Sorting explicitly on the parsed timestamp
    (rather than just reversing) means a tie keeps the newest-first input
    order as its tiebreak — Python's sort is stable, so
    that falls out of sorting ascending without extra code. Each event has no
    status code of its own on this route, so ``status`` is always ``None``
    (never ``unknown``) and ``raw_status`` is the localised description text.
    """
    parseable: list[tuple[datetime, dict]] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        timestamp = _event_timestamp(event.get("date"), event.get("time"))
        if not timestamp:
            continue
        entry = {
            "timestamp": timestamp,
            "status": None,
            "raw_status": _localized_text(event.get("key"), lang),
        }
        parsed = parse_iso(timestamp)
        if parsed is not None:
            parseable.append((parsed, entry))
    parseable.sort(key=lambda item: item[0])
    return [entry for _, entry in parseable][-max_events:]


def tracking_url(barcode: str | None, postal_code: str | None, lang: str) -> str | None:
    """Construct the bpost track-and-trace deep link for a parcel."""
    if not barcode or not postal_code:
        return None
    return TRACKING_URL.format(lang=lang, barcode=barcode, postal_code=postal_code)


def _delivered_at(raw: dict) -> str | None:
    """Return the delivery moment from ``actualDeliveryInformation``.

    ``actualDeliveryTime`` carries ``day`` plus, on a real delivery, ``time``
    (``13:06``). A missing time falls back to midnight rather than dropping
    the delivery, which is what a same-day calendar entry needs.
    """
    actual_time = (raw.get("actualDeliveryInformation") or {}).get("actualDeliveryTime")
    if not isinstance(actual_time, dict):
        return None
    day = actual_time.get("day")
    if not day:
        return None
    clock = actual_time.get("time")
    if clock:
        try:
            parsed = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M")
            return parsed.replace(tzinfo=UTC).isoformat()
        except ValueError:
            pass
    try:
        parsed = datetime.strptime(str(day), "%Y-%m-%d")
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC).isoformat()


def _planned_window(raw: dict) -> tuple[str | None, str | None]:
    """Return ``(planned_from, planned_to)`` from ``expectedDeliveryTimeRange``.

    Confirmed shape: ``{day, time1, time2}`` with Brussels-local ``HH:MM``
    times. The older ``time1``/``time2`` pair of full timestamps is still
    accepted. Anything else leaves the window ``None`` without raising and
    fires the one-shot warning so the new shape gets reported.
    """
    eta = raw.get("expectedDeliveryTimeRange")
    if not eta:
        return None, None
    if isinstance(eta, dict) and eta.get("day"):
        return local_window(eta)
    _warn_eta_first_sighting(eta)
    if not isinstance(eta, dict):
        return None, None
    time1, time2 = eta.get("time1"), eta.get("time2")
    return (
        to_iso_timestamp(time1) if time1 else None,
        to_iso_timestamp(time2) if time2 else None,
    )


def _moment(value: Any, zone: tzinfo) -> tuple[datetime, bool, str] | None:
    """Return ``(aware datetime, date_only, text)`` for a carrier time, or ``None``.

    A naive time or a bare date gets ``zone``; an aware time keeps its offset
    and, when it came in as a string, its own spelling.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        moment = datetime.combine(value, time.min, tzinfo=zone)
        return moment, True, moment.isoformat()
    elif isinstance(value, str) and value:
        try:
            if len(value) == 10:
                moment = datetime.combine(
                    date.fromisoformat(value), time.min, tzinfo=zone
                )
                return moment, True, moment.isoformat()
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo:
            return parsed, False, value
    else:
        return None
    moment = parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)
    return moment, False, moment.isoformat()


def _end_of_day(moment: datetime, zone: tzinfo) -> datetime:
    local = moment.astimezone(zone)
    return datetime.combine(local.date(), time(23, 59, 59), tzinfo=zone)


def planned_window(
    start: Any, end: Any, *, zone: tzinfo
) -> tuple[str | None, str | None]:
    """Return ``(planned_from, planned_to)`` in the canonical window shape.

    ``start`` and ``end`` are ISO strings, dates or datetimes, or ``None``; an
    epoch number must be converted first (see ``to_iso_timestamp``). A window
    keeps both ends. One moment with a time ends at ``23:59:59`` the same local
    day; a date covers ``00:00:00`` to ``23:59:59``; two dates run from the
    first day's start to the last day's end. Equal values are one moment,
    reversed values are swapped, and ``planned_to`` is never set without
    ``planned_from``. ``zone`` is the carrier's own zone: it dates naive times
    and bare dates and decides which day a moment ends on, so a ``Z`` moment
    still ends on the carrier's local day. When nothing is left of that day
    after the moment, there is no ``planned_to``.
    """
    first = _moment(start, zone)
    last = _moment(end, zone)
    if first is None:
        first, last = last, None
    if first is None:
        return None, None

    def closing(moment: tuple[datetime, bool, str]) -> datetime:
        return _end_of_day(moment[0], zone) if moment[1] else moment[0]

    if last is not None and closing(last) < first[0]:
        first, last = last, first
    if last is not None and closing(last) == first[0]:
        last = None

    if last is None:
        end_of_day = _end_of_day(first[0], zone)
        return first[2], end_of_day.isoformat() if end_of_day > first[0] else None
    return first[2], closing(last).isoformat() if last[1] else last[2]


_NO_WINDOW_STATUSES = frozenset(
    {ParcelStatus.AT_PICKUP_POINT, ParcelStatus.RETURNING, ParcelStatus.DELIVERED}
)


def planned_for_status(
    status: ParcelStatus, planned_from: str | None, planned_to: str | None
) -> tuple[str | None, str | None]:
    """Empty the delivery window once the parcel is at its destination or done."""
    if status in _NO_WINDOW_STATUSES:
        return None, None
    return planned_from, planned_to


def is_pickup(
    route_flag: bool | None,
    status: ParcelStatus,
    event_statuses: Iterable[ParcelStatus | None] = (),
) -> bool:
    """Whether the delivery route ends at a pickup point.

    The carrier's own route flag wins; otherwise the parcel having reached
    ``AT_PICKUP_POINT`` at any point counts, so the value survives collection.
    """
    if route_flag:
        return True
    return status is ParcelStatus.AT_PICKUP_POINT or any(
        event is ParcelStatus.AT_PICKUP_POINT for event in event_statuses
    )


def _eta_moment(day: Any, clock: Any) -> Any:
    """A Brussels-local HH:MM on day, or the bare date when there is none."""
    if not clock:
        return str(day)
    return f"{day}T{clock}"


def local_window(eta: dict) -> tuple[str | None, str | None]:
    """Build the window from {day, time1, time2}; a bare day spans the day."""
    day = eta.get("day")
    if not day:
        return None, None
    return planned_window(
        _eta_moment(day, eta.get("time1")),
        _eta_moment(day, eta.get("time2")) if eta.get("time2") else None,
        zone=_BRUSSELS,
    )


def fold_delivered(status: ParcelStatus, delivered_flag: bool) -> ParcelStatus:
    """Let bpost's actual delivery time decide the status.

    The status name varies by delivery method, so a delivery time makes the
    parcel delivered even when the name is unseen or maps elsewhere. A return
    keeps its ``returning`` status: the delivery time then means it is back at
    the sender (see :func:`is_finished`).
    """
    if delivered_flag and status is not ParcelStatus.RETURNING:
        return ParcelStatus.DELIVERED
    return status


def is_finished(status: ParcelStatus, delivered_flag: bool) -> bool:
    """Whether the journey is over: delivered, or a return back at the sender."""
    return status is ParcelStatus.DELIVERED or (
        status is ParcelStatus.RETURNING and delivered_flag
    )


def normalize_parcel(
    raw: dict,
    *,
    barcode: str,
    postal_code: str,
    include_history: bool = False,
    lang: str = "en",
) -> dict:
    """Return a carrier-agnostic parcel dict for one bpost ``track/items`` result.

    ``barcode`` is the tracked parcel's own value; ``postal_code`` is the
    hub's default (``entry.options[CONF_POSTAL_CODE]``). Neither is read from
    ``raw`` — the deep link needs both regardless of whether the parcel was
    found, and the tracked barcode is treated as the source of truth over any
    echoed ``itemCode``. ``raw`` may be an empty dict for a
    tracked-but-not-yet-found pair — every lookup below already tolerates that.
    The canonical ``raw`` key is this same dict passed through verbatim, like
    every other suite carrier — see ``diagnostics.TO_REDACT`` for what gets
    blanked before it can reach a public issue.
    """
    active_step = raw.get("activeStep") or {}
    # bpost's own code where it is present, its case-flattened name otherwise —
    # the published raw_status follows the same order so an automation sees one
    # vocabulary across both sources.
    status_code = active_step.get("knownProcessStep") or active_step.get("name")
    status = map_parcel_status(
        active_step.get("name"),
        known_process_step=active_step.get("knownProcessStep"),
    )

    # Never derive `delivered` from the status name: the same delivery can
    # report `delivered` (mailbox drop) or `delivered_kariboo_point` (pickup
    # point) depending on method, and an unmapped method-suffixed code must
    # still report delivered. actualDeliveryInformation is the only reliable
    # signal — this rule must survive any refactor.
    delivery_time = bool(
        (raw.get("actualDeliveryInformation") or {}).get("actualDeliveryTime")
    )
    status = fold_delivered(status, delivery_time)
    delivered = is_finished(status, delivery_time)
    delivered_at = _delivered_at(raw) if delivered else None

    echoed = raw.get("itemCode")
    if echoed and echoed != barcode:
        _warn_echoed_barcode_mismatch(barcode, echoed)

    delivery_point = raw.get("deliveryPoint")
    if delivery_point:
        _warn_delivery_point_first_sighting(delivery_point)
    pickup, pickup_point = resolve_pickup_point(delivery_point)

    planned_from, planned_to = planned_for_status(status, *_planned_window(raw))
    pickup = is_pickup(pickup, status)

    sender = raw.get("senderCommercialName") or (raw.get("sender") or {}).get("name")
    # Only returned once the request carried a postal code — without one bpost
    # withholds every addressee field.
    receiver = (raw.get("receiver") or {}).get("name") or (
        raw.get("announcedReceiver") or {}
    ).get("name")

    return {
        "carrier": "bpost",
        "barcode": barcode,
        "sender": sender or None,
        "receiver": receiver or None,
        "contents": None,
        "status": status,
        "raw_status": status_code,
        "delivered": delivered,
        "delivered_at": delivered_at,
        "planned_from": planned_from,
        "planned_to": planned_to,
        "pickup": pickup,
        "pickup_point": pickup_point,
        "url": tracking_url(barcode, postal_code, lang),
        "weight": weight_kg(raw.get("weightInGrams")),
        "dimensions": dimensions_cm(raw.get("dimensionsInCm")),
        "history": (
            build_history(raw.get("events"), lang=lang) if include_history else None
        ),
        "raw": published_raw(raw, status),
    }


def parcel_key(barcode: str) -> str:
    """Return the tracked-parcel key — the barcode alone.

    Scoped within one hub/postcode (config_flow.py's hub-per-postcode model,
    mirroring GLS): the same barcode tracked in two different hubs is not a
    duplicate, since each hub is a separate device with its own postal code.
    """
    return barcode


def sort_parcels_by_ts(
    parcels: list[dict], key_field: str, *, descending: bool = False
) -> list[dict]:
    """Return normalised parcels sorted by the ISO timestamp at ``key_field``.

    The suite's sort contract: incoming/outgoing ascending on ``planned_from``,
    delivered descending on ``delivered_at``. Parcels whose value is missing or
    unparseable always sort to the end, regardless of ``descending``.
    """
    with_ts: list[tuple[datetime, dict]] = []
    without_ts: list[dict] = []
    for parcel in parcels:
        parsed = parse_iso(parcel.get(key_field))
        if parsed is None:
            without_ts.append(parcel)
        else:
            with_ts.append((parsed, parcel))
    with_ts.sort(key=lambda item: item[0], reverse=descending)
    return [parcel for _, parcel in with_ts] + without_ts


def apply_delivered_filter(parcels: list[dict], entry: ConfigEntry) -> list[dict]:
    """Trim the delivered list per the entry's retention option.

    ``parcels`` must already be sorted newest-first. ``days`` keeps deliveries
    from the last N days (an unparseable ``delivered_at`` is kept rather than
    silently dropped); the ``parcels`` type keeps the N most recent. Parcels
    stay *tracked* either way — this only controls what the delivered sensor
    shows.
    """
    options = entry.options
    filter_type = options.get(CONF_DELIVERED_FILTER_TYPE, DEFAULT_DELIVERED_FILTER_TYPE)
    amount = int(
        options.get(CONF_DELIVERED_FILTER_AMOUNT, DEFAULT_DELIVERED_FILTER_AMOUNT)
    )
    if filter_type == "days":
        cutoff = datetime.now(UTC) - timedelta(days=amount)
        return [
            parcel
            for parcel in parcels
            if (parsed := parse_iso(parcel.get("delivered_at"))) is None
            or parsed >= cutoff
        ]
    return parcels[:amount]
