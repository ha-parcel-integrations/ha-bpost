"""Minimal client for the My bpost account inbox.

The account API is deliberately isolated from the public tracking client: it
uses a user-owned token pair and a revocable app compatibility key.  Responses
are returned as raw dictionaries; normalisation belongs in ``parcels.py``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any

import aiohttp

from ..const import ACCOUNT_API_KEY, ACCOUNT_API_URL, ACCOUNT_APP_VERSION
from ..round_status import round_status_fields

_LOGGER = logging.getLogger(__name__)

# The official app never asks for more parcel details than this in one call.
DETAIL_BATCH_SIZE = 20

# bpost's own condition for a live round being available: the parcel detail's
# ``viewsVisibility`` carries this key while the app may show the courier map.
ROUND_STATUS_VISIBILITY_KEY = "KIZ_PARCEL_SHOW_MAP"

TokenCallback = Callable[[dict[str, Any]], Awaitable[None]]


class BpostAccountApiError(Exception):
    """An unexpected account API response without sensitive response data."""

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        """Store safe failure metadata without retaining the response body."""
        super().__init__(detail)
        self.status_code = status_code


class BpostAccountInvalidCredentials(BpostAccountApiError):
    """The supplied email/password was rejected."""


class BpostAccountReauthRequired(BpostAccountApiError):
    """Stored user tokens cannot be refreshed."""


class BpostAccountCompatibilityError(BpostAccountApiError):
    """The app key or accepted app version is no longer valid."""


def _wants_round_status(entry: dict[str, Any]) -> bool:
    """Return whether this parcel detail allows the live-round lookup.

    bpost sends ``viewsVisibility`` as a list, and persists it as one string
    in its own app database, so accept either rather than assume one shape.
    An undelivered parcel still carries ``actualDeliveryTime``, with an empty
    ``day``.
    """
    delivered = entry.get("actualDeliveryTime")
    if isinstance(delivered, dict) and delivered.get("day"):
        return False
    visibility = entry.get("viewsVisibility")
    if isinstance(visibility, str):
        return ROUND_STATUS_VISIBILITY_KEY in visibility
    return isinstance(visibility, list) and ROUND_STATUS_VISIBILITY_KEY in visibility


def _key_names(value: Any) -> list[str] | str:
    """Return a value's key names, or its type, for a log line without values."""
    if isinstance(value, dict):
        return sorted(str(key) for key in value)
    return type(value).__name__


def _tokens(payload: Any) -> dict[str, Any]:
    """Extract the only token fields persisted by the integration."""
    response = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(response, dict):
        raise BpostAccountApiError("missing login response")
    access_token = response.get("accessToken") or response.get("token")
    refresh_token = response.get("refreshToken")
    if not isinstance(access_token, str) or not isinstance(refresh_token, str):
        raise BpostAccountApiError("missing account tokens")
    return {"access_token": access_token, "refresh_token": refresh_token}


class BpostAccountClient:
    """My bpost account API client with raw-token authorisation."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        access_token: str | None = None,
        refresh_token: str | None = None,
        token_callback: TokenCallback | None = None,
    ) -> None:
        """Initialise the client with entry-owned tokens and persistence hook."""
        self._session = session
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_callback = token_callback
        self._warned_empty_details = False

    def _headers(
        self, *, include_auth: bool = True, include_static: bool = True
    ) -> dict[str, str]:
        """Build endpoint-specific mobile API headers.

        The refresh endpoint is deliberately unauthenticated: bpost expects
        the refresh token in its JSON body, not an expired access token in an
        ``Authorization`` header. It also omits the app-version headers in the
        official client's request.
        """
        headers = {
            "x-api-key": ACCOUNT_API_KEY,
            "Content-Type": "application/json",
            "os": "android",
            "osVersion": "14",
        }
        if include_static:
            headers["appVersion"] = ACCOUNT_APP_VERSION
            headers["appLang"] = "en"
        if include_auth and self._access_token:
            # This API rejects a Bearer prefix: the raw token is required.
            headers["Authorization"] = self._access_token
        return headers

    async def _post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        include_auth: bool = True,
        include_static: bool = True,
    ) -> Any:
        async with self._session.post(
            f"{ACCOUNT_API_URL}/{path}",
            json=body,
            headers=self._headers(
                include_auth=include_auth, include_static=include_static
            ),
        ) as response:
            if response.status in (401, 403):
                try:
                    error = await response.json(content_type=None)
                except ValueError:
                    error = None
                error_code = error.get("code") if isinstance(error, dict) else None
                if error_code == "APPVERSION_NOT_SUPPORTED" and not include_auth:
                    raise BpostAccountCompatibilityError(
                        "account API rejected app compatibility",
                        status_code=response.status,
                    )
                if path == "users/login":
                    raise BpostAccountInvalidCredentials(
                        "login rejected", status_code=response.status
                    )
                raise BpostAccountReauthRequired(
                    "account token rejected", status_code=response.status
                )
            if response.status != 200:
                raise BpostAccountApiError(
                    "account API request failed", status_code=response.status
                )
            try:
                return await response.json(content_type=None)
            except ValueError as err:
                raise BpostAccountApiError("account API returned invalid JSON") from err

    async def async_login(self, email: str, password: str) -> dict[str, Any]:
        """Authenticate once; callers persist only the returned token pair."""
        tokens = _tokens(
            await self._post(
                "users/login",
                {
                    "userName": email,
                    "password": password,
                    "appLang": "en",
                    "mandatoryConsent": True,
                    "optionalConsent": False,
                },
                include_auth=False,
            )
        )
        self._access_token, self._refresh_token = tokens.values()
        return tokens

    async def async_refresh(self) -> dict[str, Any]:
        """Rotate the stored token pair once and notify the entry owner."""
        if not self._refresh_token:
            raise BpostAccountReauthRequired("no refresh token")
        tokens = _tokens(
            await self._post(
                "users/refreshtoken",
                {"refreshToken": self._refresh_token},
                include_auth=False,
                include_static=False,
            )
        )
        self._access_token, self._refresh_token = tokens.values()
        if self._token_callback:
            await self._token_callback(tokens)
        return tokens

    async def async_get_parcel_summaries(self) -> list[dict[str, Any]]:
        """Return inbox summaries; documented ``Err_1005`` is an empty inbox."""
        try:
            payload = await self._post("parcel/getparcelslist", {"appLang": "en"})
        except BpostAccountReauthRequired:
            # A token can expire between polls. Rotate once, then retry the
            # original read exactly once; a second rejection starts HA reauth.
            await self.async_refresh()
            payload = await self._post("parcel/getparcelslist", {"appLang": "en"})
        if not isinstance(payload, dict):
            raise BpostAccountApiError("unexpected parcel-list envelope")
        if payload.get("dbError") == "Err_1005":
            return []
        response = payload.get("response", payload)
        if not isinstance(response, dict):
            raise BpostAccountApiError("unexpected parcel-list response")
        items = response.get("items", [])
        if not isinstance(items, list):
            raise BpostAccountApiError("unexpected parcel-list items")
        summaries = [
            item for item in items if isinstance(item, dict) and item.get("itemCode")
        ]
        if not summaries:
            return []
        entries: list[dict[str, Any]] = []
        for start in range(0, len(summaries), DETAIL_BATCH_SIZE):
            entries.extend(
                await self._async_get_parcel_details(
                    summaries[start : start + DETAIL_BATCH_SIZE],
                    is_first_page=start == 0,
                )
            )
        for entry in entries:
            await self._async_add_round_status(entry)
        if not entries and not self._warned_empty_details:
            self._warned_empty_details = True
            _LOGGER.warning(
                "bpost listed %d parcel(s) but returned no details for any of "
                "them, so no parcels are shown",
                len(summaries),
            )
        return entries

    async def _async_add_round_status(self, entry: dict[str, Any]) -> None:
        """Merge the live-round enrichment into one parcel detail record.

        bpost keeps the remaining stop count and the courier position out of
        the parcel detail: they are a separate request, which the app makes
        while the detail allows the map. Any failure means "no data" — this
        backs ``raw`` only, never a canonical field, so it must neither fail
        the refresh nor escalate into a reauth flow.
        """
        item_code = entry.get("itemCode")
        if not item_code or not _wants_round_status(entry):
            return
        receiver = entry.get("receiver")
        postal_code = receiver.get("postcode") if isinstance(receiver, dict) else None
        if not postal_code:
            _LOGGER.debug(
                "bpost allows the live round but the parcel detail has no "
                "receiver.postcode; receiver keys: %s",
                _key_names(receiver),
            )
            return
        try:
            payload = await self._post(
                "parcel/getparcelchunks",
                {
                    "appLang": "en",
                    "itemCode": item_code,
                    "data": {"postalCode": postal_code},
                    "type": "LOCATION_INFO",
                },
            )
        except BpostAccountApiError as err:
            _LOGGER.debug(
                "bpost live round lookup failed: %s (HTTP %s)", err, err.status_code
            )
            return
        response = payload.get("response") if isinstance(payload, dict) else None
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            _LOGGER.debug(
                "bpost live round lookup returned no data object; envelope "
                "keys: %s, response keys: %s",
                _key_names(payload),
                _key_names(response),
            )
            return
        if not isinstance(data.get("itemOnRoundStatus"), dict):
            _LOGGER.debug(
                "bpost live round lookup returned no itemOnRoundStatus; data "
                "keys: %s, status: %s",
                _key_names(data),
                data.get("status"),
            )
        entry.update(round_status_fields(data))

    async def _async_get_parcel_details(
        self, summaries: list[dict[str, Any]], *, is_first_page: bool
    ) -> list[dict[str, Any]]:
        """Return the detail records of one batch of inbox summaries."""
        detail_payload = await self._post(
            "parcel/getparcelsv3",
            {
                "appLang": "en",
                "isFirstPageCall": is_first_page,
                "items": [
                    {
                        "itemCode": item["itemCode"],
                        "Status": item.get("Status"),
                        "LatestEventTimestamp": item.get("LatestEventTimestamp"),
                    }
                    for item in summaries
                ],
            },
        )
        detail_response = (
            detail_payload.get("response") if isinstance(detail_payload, dict) else None
        )
        if not isinstance(detail_response, dict):
            raise BpostAccountApiError("unexpected parcel-detail response")
        active = detail_response.get("active", {})
        active_lists = active.values() if isinstance(active, dict) else ()
        entries = [
            item
            for group in active_lists
            if isinstance(group, list)
            for item in group
            if isinstance(item, dict)
        ]
        history = detail_response.get("history", [])
        if isinstance(history, list):
            entries.extend(item for item in history if isinstance(item, dict))
        return entries

    async def async_get_letters(self, from_date: str, to_date: str) -> dict[str, Any]:
        """Return Mail Ahead letters as bpost's date-keyed map; unsubscribed is empty."""
        body = {"appLang": "en", "fromDate": from_date, "toDate": to_date}
        try:
            payload = await self._post("mmt/retrieveImages", body)
        except BpostAccountReauthRequired:
            await self.async_refresh()
            payload = await self._post("mmt/retrieveImages", body)
        response = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(response, dict):
            raise BpostAccountApiError("unexpected letters response")
        images = response.get("images")
        if images is None:
            return {}
        if not isinstance(images, dict):
            raise BpostAccountApiError("unexpected letters images")
        return images

    async def async_get_letter_image(self, url: str) -> tuple[bytes, str | None]:
        """Fetch a letter scan; the link is self-contained and takes no headers."""
        async with self._session.get(url) as response:
            if response.status != 200:
                raise BpostAccountApiError(
                    "letter image request failed", status_code=response.status
                )
            return await response.read(), response.content_type
