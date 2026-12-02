"""Data coordinator for Rainforest EAGLE Local."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from random import uniform
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    EagleAuthenticationError,
    EagleError,
    EagleLocalApi,
    Meter,
    MeterReading,
)
from .const import CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)
_MAX_BACKOFF = 300


@dataclass(frozen=True, slots=True)
class EagleData:
    """Latest gateway data."""

    meter: Meter
    readings: dict[str, MeterReading]


class EagleCoordinator(DataUpdateCoordinator[EagleData]):
    """Poll one EAGLE meter efficiently."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: EagleLocalApi,
        meter: Meter,
    ) -> None:
        self.api = api
        self.meter = meter
        interval = entry.options.get(
            CONF_UPDATE_INTERVAL,
            entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
        )
        self.normal_interval = timedelta(seconds=interval)
        self.consecutive_failures = 0
        self.last_success: float | None = None
        self.outage_started: float | None = None
        self.last_outage_duration: float | None = None
        self._next_attempt = 0.0
        self._last_error = "Gateway unavailable"
        self.last_update_error_category: str | None = None
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=interval),
        )

    async def _async_update_data(self) -> EagleData:
        # Manual refreshes must respect the same failure cooldown as scheduled polls.
        # HA rounds scheduled refresh times to whole seconds plus a stagger.
        # Allow that rounding so an early timer cannot double the outage interval.
        if monotonic() + 1 < self._next_attempt:
            raise UpdateFailed(self._last_error)
        try:
            meter, readings = await self.api.async_get_meter_data(self.meter)
        except EagleAuthenticationError as err:
            self.last_update_error_category = "authentication"
            raise ConfigEntryAuthFailed("Gateway authentication failed") from err
        except EagleError as err:
            self.last_update_error_category = err.category
            now = monotonic()
            self.consecutive_failures += 1
            if self.outage_started is None:
                self.outage_started = now
            ceiling = min(
                _MAX_BACKOFF,
                self.normal_interval.total_seconds()
                * 2 ** min(self.consecutive_failures, 10),
            )
            delay = uniform(
                max(self.normal_interval.total_seconds(), ceiling / 2), ceiling
            )
            self.update_interval = timedelta(seconds=delay)
            self._next_attempt = now + delay
            self._last_error = str(err)
            _LOGGER.debug(
                "EAGLE update failed (%s); failures=%d, next attempt in %.1fs",
                err.category,
                self.consecutive_failures,
                delay,
            )
            raise UpdateFailed(str(err)) from err
        now = monotonic()
        if self.outage_started is not None:
            self.last_outage_duration = now - self.outage_started
            _LOGGER.info(
                "EAGLE recovered after %.1fs and %d failed updates",
                self.last_outage_duration,
                self.consecutive_failures,
            )
        self.meter = meter
        self.last_success = now
        self.outage_started = None
        self.consecutive_failures = 0
        self.last_update_error_category = None
        self._next_attempt = 0.0
        self.update_interval = self.normal_interval
        return EagleData(self.meter, readings)

    async def async_request_refresh(self) -> None:
        """Coalesce manual refreshes without moving the scheduled failure retry."""
        if monotonic() + 1 < self._next_attempt:
            return
        await super().async_request_refresh()

    def communication_diagnostics(self) -> dict[str, float | int | None]:
        """Return timing information without credentials or raw exception text."""
        now = monotonic()
        return {
            "consecutive_failed_updates": self.consecutive_failures,
            "seconds_since_last_success": (
                now - self.last_success if self.last_success is not None else None
            ),
            "outage_seconds": (
                now - self.outage_started if self.outage_started is not None else None
            ),
            "last_outage_seconds": self.last_outage_duration,
            "current_interval_seconds": self.update_interval.total_seconds(),
            "backoff_remaining_seconds": max(0, self._next_attempt - now),
        }
