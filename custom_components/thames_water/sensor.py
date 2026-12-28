"""Platform for sensor integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import logging
import threading
from zoneinfo import ZoneInfo

from thameswaterapi import (
    Account,
    AuthenticationError,
    MeterUsage,
    Tariff,
    TariffError,
    ThamesWater,
    get_tariff,
    meter_usage_lines_to_timeseries,
)

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
SELENIUM_TIMEOUT = 60

# Thames Water publishes in daily batches, so twice a day is ample. Anyone who
# wants to stop polling can use the entry's "Enable polling for updates" option.
UPDATE_INTERVAL = timedelta(hours=12)

# The tariff is a fixed annual published scheme, so once a day is ample.
TARIFF_SCAN_INTERVAL = timedelta(hours=24)

CONSUMPTION_STATISTIC_ID = f"{DOMAIN}:thameswater_consumption"
COST_STATISTIC_ID = f"{DOMAIN}:thameswater_consumption_cost"

# How far back to fetch on first setup, when there is no statistic to resume
# from. Readings lag by about three days.
INITIAL_HISTORY = timedelta(days=6)

# Large hourly requests can time out or return only the beginning of the range.
MAX_USAGE_DAYS = 30

LONDON_TZ = ZoneInfo("Europe/London")


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> bool:
    """Set up the Thames Water sensor platform."""
    username = entry.data["username"]
    account_number = entry.data["account_number"]
    meter_id = entry.data["meter_id"]

    unique_id = get_unique_id(meter_id)

    _LOGGER.debug(
        "Configured with username: %s, account_number: %s, meter_id: %s",
        username,
        account_number,
        meter_id,
    )

    name = entry.data.get(CONF_NAME, "Thames Water Sensor")

    # The tariff sensors scrape a public, region-wide page and need no
    # credentials, so they run on their own coordinator.
    tariff_coordinator = ThamesWaterTariffCoordinator(hass)
    coordinator = ThamesWaterCoordinator(hass, entry, tariff_coordinator)
    # The refresh is what writes the statistics, and a coordinator only polls
    # while something listens to it, so listen here in case the sensors are
    # disabled.
    entry.async_on_unload(coordinator.async_add_listener(lambda: None))
    sensor = ThamesWaterSensor(coordinator, name, unique_id)
    balance_sensor = ThamesWaterBalanceSensor(coordinator, account_number)
    async_add_entities([sensor, balance_sensor])

    async_add_entities(
        ThamesWaterTariffSensor(tariff_coordinator, description)
        for description in TARIFF_SENSORS
    )

    async def _async_initial_refresh() -> None:
        # Refresh the tariff before the consumption sensor's first update so
        # readings can be priced with it. A failure here must not break
        # consumption/balance, so refresh without ConfigEntryNotReady.
        await tariff_coordinator.async_refresh()
        await coordinator.async_refresh()

    entry.async_create_background_task(
        hass, _async_initial_refresh(), "thames_water_initial_refresh"
    )
    return True


def get_unique_id(meter_id: str) -> str:
    """Return a unique ID for the sensor."""
    return f"water_usage_{meter_id}"


def _generate_hourly_statistics_from_meter_usage(
    start: date, meter_usage: MeterUsage, running_total: float = 0.0
) -> list[StatisticData]:
    """Convert hourly meter usage lines into StatisticData entries.

    Thames Water labels each line with the hour it ended on, so the hour
    those litres were used in starts an hour before the label.
    """
    stats = []
    for measurement in meter_usage_lines_to_timeseries(start, meter_usage.Lines):
        running_total += measurement.usage
        stats.append(
            StatisticData(
                start=measurement.hour_start - timedelta(hours=1),
                state=measurement.usage,
                sum=running_total,
            )
        )
    return stats


def _price_readings(
    consumption: list[StatisticData],
    tariff: Tariff,
    priced_through: datetime | None,
    running_total: float,
) -> list[StatisticData]:
    """Price the readings inside the tariff's charging year at its unit rate.

    Readings up to ``priced_through`` are skipped, since cost is a running total.
    """
    lapses = _lapse_date(tariff.effective_date)
    rows: list[StatisticData] = []
    for reading in consumption:
        if priced_through is not None and reading["start"] <= priced_through:
            continue
        day = reading["start"].astimezone(LONDON_TZ).date()
        if not tariff.effective_date <= day < lapses:
            continue
        cost = reading["state"] * tariff.unit_rate_per_litre
        running_total += cost
        rows.append(
            StatisticData(
                start=reading["start"],
                state=round(cost, 4),
                sum=round(running_total, 4),
            )
        )
    return rows


class ThamesWaterSensor(CoordinatorEntity["ThamesWaterCoordinator"], SensorEntity):
    """Thames Water Sensor class."""

    _attr_device_class = SensorDeviceClass.WATER
    _attr_native_unit_of_measurement = UnitOfVolume.LITERS

    def __init__(
        self,
        coordinator: ThamesWaterCoordinator,
        name: str,
        unique_id: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._name = name
        self._unique_id = unique_id

    @property
    def unique_id(self) -> str:
        """Return a unique ID for this sensor."""
        return self._unique_id

    @property
    def name(self):
        """Return the name of the sensor."""
        return self._name

    @property
    def state(self) -> float | None:
        """Return the latest cumulative meter read in litres.

        Thames Water publishes smart meter data with a lag of roughly three
        days, so this is the most recent reading they have made available,
        not a live total. The hour it was recorded on is exposed as the
        ``last_reading_time`` attribute; the full backdated hourly series
        is injected as external statistics (visible in the Energy dashboard
        and in Developer tools > Statistics), not in this entity's history.
        """
        return self.coordinator.data.latest_read

    @property
    def unit_of_measurement(self) -> str:
        """Return the unit of measurement (Liters)."""
        return UnitOfVolume.LITERS

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Surface when the current state was actually recorded by the meter.

        The entity's state only moves when the poller fires, but the value
        itself comes from a reading taken ~3 days earlier. Exposing the
        reading's real timestamp makes that lag visible.
        """
        latest_reading_time = self.coordinator.data.last_reading_time
        return {
            "last_reading_time": latest_reading_time.isoformat()
            if latest_reading_time is not None
            else None,
        }

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for the consumption sensor."""
        return DeviceInfo(
            identifiers={(DOMAIN, "thames_water")},
            manufacturer="Thames Water",
            model="Thames Water",
            name="Thames Water Meter",
        )


@dataclass(frozen=True)
class ThamesWaterData:
    """The latest meter reading and account Thames Water has published."""

    latest_read: float | None = None
    last_reading_time: datetime | None = None
    account: Account | None = None


class ThamesWaterCoordinator(DataUpdateCoordinator[ThamesWaterData]):
    """Coordinator that signs in once for the meter readings and the account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        tariff_coordinator: ThamesWaterTariffCoordinator,
    ) -> None:
        """Initialize the meter coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Thames Water",
            update_interval=UPDATE_INTERVAL,
            # Thames Water takes 5-30s to answer, so a manual update_entity
            # call schedules the refresh rather than awaiting it inside
            # Home Assistant's 10s slow-update timer.
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=0, immediate=False
            ),
        )
        self.data = ThamesWaterData()
        self._tariff_coordinator = tariff_coordinator
        self._meter_id = entry.data["meter_id"]
        # One client for the life of the entry, so each refresh can sign in
        # with the refresh token the previous one left instead of the password.
        self._client = ThamesWater(
            email=entry.data["username"],
            password=entry.data["password"],
            account_number=int(entry.data["account_number"]),
        )
        # A requested refresh can overlap a scheduled one, and the client
        # must not be used from two threads at once. The asyncio lock avoids
        # queuing a second executor job in the normal overlapping case; the
        # threading lock enforces mutual exclusion even if a refresh task is
        # cancelled while its executor thread is still running.
        self._fetch_lock = asyncio.Lock()
        self._thread_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._fetching = False
        self._closed = False
        entry.async_on_unload(self._close)

    def _close(self) -> None:
        """Close the client now, or let an in-flight fetch close it when done."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            should_close = not self._fetching
        if should_close:
            self._client.close()

    def _fetch_hourly_usage(
        self, start: date, end: date
    ) -> list[tuple[date, MeterUsage]]:
        """Fetch long histories in small windows, each with its own date origin.

        An hourly label has no date. If a response ends part-way through a
        day, appending the next response's lines would date them too early.
        """
        windows = []
        while start <= end:
            last = min(start + timedelta(days=MAX_USAGE_DAYS - 1), end)
            usage = self._client.get_meter_usage(
                self._meter_id, start, last, granularity="H"
            )
            if usage.IsError:
                # Do not consume the requested import range on a partial failure.
                raise ValueError(f"Meter usage unavailable from {start} to {last}")
            if usage.Lines:
                windows.append((start, usage))
            start = last + timedelta(days=1)
        return windows

    def _fetch(
        self, start: date, end: date
    ) -> tuple[list[tuple[date, MeterUsage]] | None, Account | None]:
        """Sign in once and fetch the readings and the account (blocking).

        The two come from different APIs, so one failing does not cost the other.
        """
        with self._thread_lock:
            with self._close_lock:
                if self._closed:
                    return None, None
                self._fetching = True
            try:
                self._client.authenticate()
                try:
                    hourly_usage = self._fetch_hourly_usage(start, end)
                except Exception:
                    _LOGGER.exception(
                        "Failed to fetch hourly meter usage from Thames Water"
                    )
                    hourly_usage = None
                try:
                    account = self._client.get_account()
                except Exception:
                    _LOGGER.exception(
                        "Failed to fetch account details from Thames Water"
                    )
                    account = None
                return hourly_usage, account
            finally:
                with self._close_lock:
                    self._fetching = False
                    should_close = self._closed
                if should_close:
                    self._client.close()

    def _inject_statistics(
        self,
        stat_id: str,
        name: str,
        stats: list[StatisticData],
    ) -> None:
        """Inject external statistics into the recorder."""
        _LOGGER.debug(
            "Injecting %d statistics for %s (first: %s, last: %s)",
            len(stats),
            stat_id,
            stats[0]["start"] if stats else None,
            stats[-1]["start"] if stats else None,
        )
        metadata = StatisticMetaData(
            has_mean=False,
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=name,
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=VolumeConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfVolume.LITERS,
        )
        async_add_external_statistics(self.hass, metadata, stats)

    async def _async_resume_point(self) -> tuple[date, float]:
        """Return the day to resume fetching from, and the total to carry on from.

        Thames Water publishes a day's hours in pieces, so this goes back to the
        day before the newest stored day, or a short look-back on first setup.
        """
        last = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics,
            self.hass,
            1,
            CONSUMPTION_STATISTIC_ID,
            False,
            {"sum"},
        )
        rows = last.get(CONSUMPTION_STATISTIC_ID)
        if not rows:
            return datetime.now(LONDON_TZ).date() - INITIAL_HISTORY, 0.0
        newest = dt_util.utc_from_timestamp(rows[0]["start"]).astimezone(LONDON_TZ)
        since = datetime.combine(newest.date() - timedelta(days=1), time.min, LONDON_TZ)
        stored = await self._async_stored_statistics(CONSUMPTION_STATISTIC_ID, since)
        first = stored[0]
        day = first["start"].astimezone(LONDON_TZ).date()
        # No hours of that day are stored before `first`, so sum - state is the
        # total at the end of the day before.
        return day, first["sum"] - first["state"]

    async def _async_update_data(self) -> ThamesWaterData:
        """Fetch data, build statistics, and inject external statistics."""
        start, running_total = await self._async_resume_point()
        # Right after setup, every reading from the day chosen there is written
        # again, carrying on from the total stored before it.
        chosen = self.config_entry.data.get("import_from")
        if chosen is not None and (day := date.fromisoformat(chosen)) < start:
            stored = await self._async_stored_statistics(
                CONSUMPTION_STATISTIC_ID, datetime.combine(day, time.min, LONDON_TZ)
            )
            start = day
            running_total = stored[0]["sum"] - stored[0]["state"] if stored else 0.0
        end = datetime.now(LONDON_TZ).date()

        try:
            async with self._fetch_lock:
                hourly_usage, account = await self.hass.async_add_executor_job(
                    self._fetch, start, end
                )
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(
                f"Thames Water rejected the password: {err}"
            ) from err
        except Exception as err:
            raise UpdateFailed(f"Could not sign in to Thames Water: {err}") from err

        # Most refreshes find nothing newer, and the last reading still stands.
        if account is None and self.data:
            account = self.data.account
        data = replace(self.data or ThamesWaterData(), account=account)

        # Hourly statistics
        if hourly_usage:
            hourly_stats = []
            for window_start, usage in hourly_usage:
                hourly_stats.extend(
                    _generate_hourly_statistics_from_meter_usage(
                        window_start, usage, running_total
                    )
                )
                running_total = hourly_stats[-1]["sum"]
            _LOGGER.info("Fetched %d hourly entries", len(hourly_stats))
            data = ThamesWaterData(
                latest_read=usage.Lines[-1].Read,
                last_reading_time=hourly_stats[-1]["start"],
                account=account,
            )
            self._inject_statistics(
                f"{DOMAIN}:thameswater_consumption_hourly",
                "Thames Water Consumption (Hourly)",
                hourly_stats,
            )
            self._inject_statistics(
                CONSUMPTION_STATISTIC_ID,
                "Thames Water Consumption",
                hourly_stats,
            )
            await self._async_write_cost_statistics(hourly_stats)
            # The chosen history is in, so later refreshes resume as usual.
            if "import_from" in self.config_entry.data:
                data_without = dict(self.config_entry.data)
                del data_without["import_from"]
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=data_without
                )
        return data

    async def _async_write_cost_statistics(
        self, consumption: list[StatisticData]
    ) -> None:
        """Write what the readings cost, for the Energy dashboard."""
        tariff = self._tariff_coordinator.data
        if tariff is None:
            _LOGGER.debug("No tariff available yet, so nothing was priced")
            return

        priced_through, running_total = await self._async_cost_watermark(
            max(
                consumption[0]["start"],
                datetime.combine(tariff.effective_date, time.min, LONDON_TZ),
            )
        )
        # Readings recorded but never priced are priced too, such as those from
        # before the tariff was available.
        unpriced = [
            row
            for row in await self._async_stored_statistics(
                CONSUMPTION_STATISTIC_ID, priced_through
            )
            if row["start"] < consumption[0]["start"]
        ]

        rows = _price_readings(
            unpriced + consumption, tariff, priced_through, running_total
        )
        if not rows:
            return
        _LOGGER.debug(
            "Injecting %d cost statistics (first: %s, last: %s)",
            len(rows),
            rows[0]["start"],
            rows[-1]["start"],
        )
        async_add_external_statistics(
            self.hass,
            StatisticMetaData(
                has_mean=False,
                has_sum=True,
                mean_type=StatisticMeanType.NONE,
                name="Thames Water Consumption Cost",
                source=DOMAIN,
                statistic_id=COST_STATISTIC_ID,
                unit_class=None,
                unit_of_measurement="GBP",
            ),
            rows,
        )

    async def _async_cost_watermark(
        self, since: datetime
    ) -> tuple[datetime | None, float]:
        """Return how far cost is priced before the given hour, and the total there."""
        priced = await self._async_stored_statistics(COST_STATISTIC_ID, since)
        if priced:
            # Hours before the first priced one added nothing to the sum, so
            # sum - state is the total at `since - 1h`.
            return since - timedelta(hours=1), priced[0]["sum"] - priced[0]["state"]
        last = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, COST_STATISTIC_ID, True, {"sum"}
        )
        rows = last.get(COST_STATISTIC_ID)
        if not rows:
            return None, 0.0
        return dt_util.utc_from_timestamp(rows[0]["start"]), rows[0].get("sum") or 0.0

    async def _async_stored_statistics(
        self, statistic_id: str, since: datetime | None
    ) -> list[StatisticData]:
        """Return the statistic's rows on record from the given hour on."""
        history = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            since or dt_util.utc_from_timestamp(0),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return [
            StatisticData(
                start=dt_util.utc_from_timestamp(row["start"]),
                state=row["state"],
                sum=row["sum"],
            )
            for row in history.get(statistic_id, [])
        ]


class ThamesWaterBalanceSensor(CoordinatorEntity[ThamesWaterCoordinator], SensorEntity):
    """Sensor exposing the outstanding balance on the Thames Water account."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "GBP"
    _attr_state_class = SensorStateClass.TOTAL
    _attr_name = "Thames Water Outstanding Balance"

    def __init__(
        self,
        coordinator: ThamesWaterCoordinator,
        account_number: str,
    ) -> None:
        """Initialize the balance sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"thames_water_balance_{account_number}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for the balance sensor."""
        return DeviceInfo(
            identifiers={(DOMAIN, "thames_water")},
            manufacturer="Thames Water",
            model="Thames Water",
            name="Thames Water Meter",
        )

    @property
    def native_value(self) -> float | None:
        """Return the amount due, or nothing if the account could not be fetched."""
        account = self.coordinator.data.account
        return float(account.paymentDueAmount) if account else None

    @property
    def extra_state_attributes(self) -> dict[str, float | bool | None]:
        """Expose the broader balance picture as attributes."""
        account = self.coordinator.data.account
        return {
            "current_balance": float(account.currentBalance) if account else None,
            "is_in_credit": account.isInCredit if account else None,
        }


class ThamesWaterTariffCoordinator(DataUpdateCoordinator[Tariff]):
    """Coordinator that scrapes the current Thames Water tariff once a day."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the tariff coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Thames Water tariff",
            update_interval=TARIFF_SCAN_INTERVAL,
        )

    async def _async_update_data(self) -> Tariff:
        """Fetch and parse the tariff (blocking work runs in an executor)."""
        try:
            return await self.hass.async_add_executor_job(get_tariff)
        except TariffError as err:
            raise UpdateFailed(str(err)) from err


@dataclass(frozen=True, kw_only=True)
class ThamesWaterTariffSensorDescription(SensorEntityDescription):
    """Describes a Thames Water tariff sensor."""

    value_fn: Callable[[Tariff], float]


TARIFF_SENSORS: tuple[ThamesWaterTariffSensorDescription, ...] = (
    ThamesWaterTariffSensorDescription(
        key="unit_rate",
        name="Thames Water Unit Rate",
        native_unit_of_measurement="GBP/L",
        icon="mdi:cash",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=6,
        value_fn=lambda tariff: tariff.unit_rate_per_litre,
    ),
    ThamesWaterTariffSensorDescription(
        key="standing_charge",
        name="Thames Water Standing Charge",
        native_unit_of_measurement="GBP/day",
        icon="mdi:cash-clock",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
        value_fn=lambda tariff: tariff.standing_charge_per_day,
    ),
    ThamesWaterTariffSensorDescription(
        key="volumetric_rate",
        name="Thames Water Volumetric Rate",
        native_unit_of_measurement="GBP/m³",
        icon="mdi:cash",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
        value_fn=lambda tariff: tariff.volumetric_rate_per_m3,
    ),
    ThamesWaterTariffSensorDescription(
        key="clean_water_rate",
        name="Thames Water Clean Water Rate",
        native_unit_of_measurement="GBP/m³",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
        entity_registry_enabled_default=False,
        value_fn=lambda tariff: tariff.clean_water_rate_per_m3,
    ),
    ThamesWaterTariffSensorDescription(
        key="wastewater_rate",
        name="Thames Water Wastewater Rate",
        native_unit_of_measurement="GBP/m³",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
        entity_registry_enabled_default=False,
        value_fn=lambda tariff: tariff.wastewater_rate_per_m3,
    ),
    ThamesWaterTariffSensorDescription(
        key="water_fixed_charge",
        name="Thames Water Water Fixed Charge",
        native_unit_of_measurement="GBP/year",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda tariff: tariff.water_fixed_per_year,
    ),
    ThamesWaterTariffSensorDescription(
        key="wastewater_fixed_charge",
        name="Thames Water Wastewater Fixed Charge",
        native_unit_of_measurement="GBP/year",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda tariff: tariff.wastewater_fixed_per_year,
    ),
)


def _lapse_date(effective_date: date) -> date:
    """The 1 April on which charges that took effect on that date lapse."""
    return date(effective_date.year + 1, 4, 1)


def _still_in_force(effective_date: date) -> bool:
    """Whether charges that took effect on that date still apply.

    A charging year runs from 1 April to 31 March, so charges lapse on the
    1 April after the one they started on.
    """
    lapses = _lapse_date(effective_date)
    return datetime.now(LONDON_TZ).date() < lapses


class ThamesWaterTariffSensor(
    CoordinatorEntity[ThamesWaterTariffCoordinator], RestoreSensor
):
    """A sensor derived from the scraped Thames Water tariff.

    The figures hold for a charging year, so the last known ones are worth
    more than nothing while the page is unreachable or a restart is in
    progress. They are restored until a scrape succeeds, or until the
    charging year they belong to ends, whichever comes first.
    """

    entity_description: ThamesWaterTariffSensorDescription

    def __init__(
        self,
        coordinator: ThamesWaterTariffCoordinator,
        description: ThamesWaterTariffSensorDescription,
    ) -> None:
        """Initialize the tariff sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_name = description.name
        self._attr_unique_id = f"thames_water_tariff_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "thames_water_tariff")},
            manufacturer="Thames Water",
            model="Tariff",
            name="Thames Water Tariff",
        )
        self._restored_value: float | None = None
        self._restored_effective_date: date | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the last known figure, unless its charging year has ended."""
        await super().async_added_to_hass()

        last_state = await self.async_get_last_state()
        last_data = await self.async_get_last_sensor_data()
        if last_state is None or last_data is None:
            return

        stored = last_state.attributes.get("effective_date")
        if stored is None:
            return

        effective_date = date.fromisoformat(stored)
        if _still_in_force(effective_date):
            self._restored_value = last_data.native_value
            self._restored_effective_date = effective_date

    @property
    def native_value(self) -> float | None:
        """Return the value derived from the current tariff."""
        if self.coordinator.data is None:
            return self._restored_value
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Expose when the figures took effect.

        A restart reads this back to decide whether the value it restores
        is still the rate in force.
        """
        tariff = self.coordinator.data
        effective_date = (
            tariff.effective_date if tariff else self._restored_effective_date
        )
        if effective_date is None:
            return None
        return {"effective_date": effective_date.isoformat()}
