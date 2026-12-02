"""Exceptions for WiCAN integration."""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError


class MeatPiError(HomeAssistantError):
    """Base exception for WiCAN integration."""


class MeatPiConnectionError(MeatPiError):
    """Exception raised when connection to device fails."""


class MeatPiDeviceNotFoundError(MeatPiError):
    """Exception raised when device is not reachable."""


class MeatPiWebhookError(MeatPiError):
    """Exception raised for webhook-related errors."""


class MeatPiDataError(MeatPiError):
    """Exception raised when data from device is invalid or malformed."""


class MeatPiApiError(MeatPiError):
    """Exception raised when a device HTTP API request fails.

    ``status`` carries the HTTP status code when the failure was an
    HTTP-level error from a reachable device (None for transport errors),
    so callers can react to specific codes (e.g. 404 = route not
    implemented by this firmware). ``body`` carries the start of the
    device's answer to such an error: a refusal says why in it (a 409 of
    the sleep routes, for one).
    """

    def __init__(
        self,
        *args: object,
        status: int | None = None,
        body: str | None = None,
    ) -> None:
        """Initialize the error, optionally recording the HTTP status."""
        super().__init__(*args)
        self.status = status
        self.body = body


class MeatPiApiConnectionError(MeatPiApiError):
    """The device could not be reached at all (transport error or timeout).

    Distinguished from plain MeatPiApiError (an HTTP-level failure from a
    reachable device) so the capability probe can keep last-known-good
    capabilities when a device is merely asleep or offline.
    """


class MeatPiApiAuthError(MeatPiApiError):
    """The device asks for its admin password, or refused the app token (HTTP 401).

    A device with the admin password on answers 401 to every request that
    carries neither the password nor a valid app token. It is reachable and
    it is firmware V6: not a legacy device, and not one that is away.
    """


class MeatPiFirmwareError(MeatPiError):
    """Base exception for firmware update errors."""


class FirmwareDownloadError(MeatPiFirmwareError):
    """Raised when firmware download from GitHub fails."""


class FirmwareUploadError(MeatPiFirmwareError):
    """Raised when firmware upload to device fails."""


class FirmwareVersionNotFoundError(MeatPiFirmwareError):
    """Raised when requested firmware version doesn't exist."""
