"""Sensors for the КОМЕТА integration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import CometaConfigEntry
from .const import BASE_URL, DOMAIN
from .coordinator import CometaCoordinator
from .parser import TARIFF_TOTAL, TZ, find_by_day, find_by_month

TARIFF_SLUGS = {"Сумма": "total", "День": "day", "Ночь": "night"}


def _slug(tariff: str, index: int) -> str:
    return TARIFF_SLUGS.get(tariff, f"tariff_{index}")


# --------------------------------------------------------------------------- #
# value functions: (device data, tariff name, now) -> float | None
# --------------------------------------------------------------------------- #
def _reading(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    shown = dev.get("readings_shown") or dev.get("readings") or {}
    return (shown.get("values") or {}).get(tariff)


def _reading_raw(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    """Readings exactly as on the meter display (without the CT ratio)."""
    return ((dev.get("readings") or {}).get("values") or {}).get(tariff)


def _estimate(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    return (dev.get("estimate") or {}).get(tariff)


def _today(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    row = find_by_day(dev.get("usage_days") or [], now.date())
    return row.get(tariff) if row else None


def _yesterday(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    row = find_by_day(dev.get("usage_days") or [], (now - timedelta(days=1)).date())
    return row.get(tariff) if row else None


def _month(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    row = find_by_month(dev.get("usage_months") or [], now.year, now.month)
    return row.get(tariff) if row else None


def _prev_month(dev: dict[str, Any], tariff: str, now: datetime) -> float | None:
    first = now.replace(day=1) - timedelta(days=1)
    row = find_by_month(dev.get("usage_months") or [], first.year, first.month)
    return row.get(tariff) if row else None


def _reading_attrs(dev: dict[str, Any]) -> dict[str, Any]:
    readings = dev.get("readings") or {}
    as_of = readings.get("as_of")
    attrs = {"reading_date": as_of.isoformat()} if as_of else {}
    if dev.get("ct_ratio", 1) != 1:
        attrs["ct_ratio"] = dev["ct_ratio"]
        attrs["units"] = (
            "с учётом коэффициента (реальные кВт·ч)" if dev.get("ct_primary")
            else "как на табло счётчика (без коэффициента)"
        )
    return attrs


def _reading_raw_attrs(dev: dict[str, Any]) -> dict[str, Any]:
    readings = dev.get("readings") or {}
    as_of = readings.get("as_of")
    attrs = {"reading_date": as_of.isoformat()} if as_of else {}
    attrs["ct_ratio"] = dev.get("ct_ratio", 1)
    attrs["units"] = "как на табло счётчика (без коэффициента), для передачи показаний"
    return attrs


def _estimate_attrs(dev: dict[str, Any]) -> dict[str, Any]:
    attrs = _reading_attrs(dev)
    attrs["note"] = (
        "Последние официальные показания плюс потребление по получасовым данным "
        "с того момента. Если счётчик ещё не передал часть интервалов, значение "
        "может быть немного занижено."
    )
    return attrs


# kind -> (name, state class, value function, attributes function)
ENERGY_KINDS: dict[str, tuple[str, SensorStateClass | None, Callable, Callable | None]] = {
    "reading": (
        "Показания на начало суток",
        SensorStateClass.TOTAL_INCREASING,
        _reading,
        _reading_attrs,
    ),
    "reading_raw": (
        "Показания на табло (без коэффициента)",
        SensorStateClass.TOTAL_INCREASING,
        _reading_raw,
        _reading_raw_attrs,
    ),
    "estimate": (
        "Показания текущие (оценка)",
        SensorStateClass.TOTAL_INCREASING,
        _estimate,
        _estimate_attrs,
    ),
    "today": ("Потребление сегодня", SensorStateClass.TOTAL_INCREASING, _today, None),
    "yesterday": ("Потребление вчера", None, _yesterday, None),
    "month": ("Потребление за месяц", SensorStateClass.TOTAL_INCREASING, _month, None),
    "prev_month": ("Потребление за прошлый месяц", None, _prev_month, None),
}


def _tariff_names(dev: dict[str, Any]) -> list[str]:
    """Tariff column names as published by the cabinet (Сумма, День, Ночь...)."""
    names = list(((dev.get("readings") or {}).get("values") or {}).keys())
    if not names and dev.get("usage_days"):
        names = list(dev["usage_days"][0][1].keys())
    return names or [TARIFF_TOTAL]


def _latest_power(dev: dict[str, Any]) -> dict[str, Any] | None:
    power = dev.get("power") or []
    return power[0] if power else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CometaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensors for every device."""
    coordinator = entry.runtime_data
    entities: list[CometaBase] = []
    for device_id in coordinator.device_ids:
        dev = (coordinator.data or {}).get(device_id, {})
        # Raw display readings are a separate set of sensors only for a meter
        # behind current transformers whose main readings are shown x ratio;
        # otherwise the main readings already are the display values.
        show_raw = dev.get("ct_ratio", 1) != 1 and bool(dev.get("ct_primary"))
        for kind in ENERGY_KINDS:
            if kind == "reading_raw" and not show_raw:
                continue
            for index, tariff in enumerate(_tariff_names(dev)):
                entities.append(CometaEnergySensor(coordinator, device_id, kind, tariff, index))
        entities.append(CometaHalfHourSensor(coordinator, device_id))

        latest = _latest_power(dev) or {}
        phases = sorted(set(latest.get("voltage", {})) | set(latest.get("current", {}))) or [1]
        for phase in phases:
            entities.append(CometaPowerSensor(coordinator, device_id, "voltage", phase))
            entities.append(CometaPowerSensor(coordinator, device_id, "current", phase))
        entities.append(CometaPowerSensor(coordinator, device_id, "frequency", None))
    async_add_entities(entities)


class CometaBase(CoordinatorEntity[CometaCoordinator], SensorEntity):
    """Common bits."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: CometaCoordinator, device_id: str, key: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"{device_id}_{key}"

    @property
    def _dev(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get(self._device_id, {})

    @property
    def device_info(self) -> DeviceInfo:
        info = self._dev.get("info") or {}
        serial = info.get("serial")
        return DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=f"Счётчик КОМЕТА {serial}" if serial else "Счётчик КОМЕТА",
            manufacturer=info.get("manufacturer") or "КОМЕТА",
            serial_number=serial,
            configuration_url=f"{BASE_URL}/user/devices/{self._device_id}/info/",
        )


class CometaEnergySensor(CometaBase):
    """Reading or consumption in kWh for one tariff."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(
        self,
        coordinator: CometaCoordinator,
        device_id: str,
        kind: str,
        tariff: str,
        index: int,
    ) -> None:
        super().__init__(coordinator, device_id, f"{kind}_{_slug(tariff, index)}")
        label, state_class, self._value_fn, self._attrs_fn = ENERGY_KINDS[kind]
        self._tariff = tariff
        self._attr_name = f"{label}: {tariff}"
        self._attr_state_class = state_class

    @property
    def native_value(self) -> float | None:
        return self._value_fn(self._dev, self._tariff, datetime.now(TZ))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self._attrs_fn(self._dev) if self._attrs_fn else None


class CometaHalfHourSensor(CometaBase):
    """Consumption of the latest half-hour interval that has data."""

    _unrecorded_attributes = frozenset({"half_hours"})
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    _attr_name = "Потребление за последние полчаса"

    def __init__(self, coordinator: CometaCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "last_half_hour")

    def _slots(self) -> list[tuple[datetime, float | None]]:
        rows = self._dev.get("usage_hh") or []
        return [(stamp, next(iter(vals.values()), None)) for stamp, vals in rows]

    @property
    def native_value(self) -> float | None:
        filled = [(s, v) for s, v in self._slots() if v is not None]
        return filled[-1][1] if filled else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots = self._slots()
        filled = [(s, v) for s, v in slots if v is not None]
        attrs: dict[str, Any] = {
            "today_total": round(sum(v for _, v in filled), 3) if filled else None,
            "intervals_with_data": len(filled),
            "half_hours": [
                {"start": s.isoformat(), "kwh": v} for s, v in slots
            ],
        }
        if filled:
            start = filled[-1][0]
            attrs["interval_start"] = start.isoformat()
            attrs["interval_end"] = (start + timedelta(minutes=30)).isoformat()
        return attrs


class CometaPowerSensor(CometaBase):
    """Latest voltage / current (per phase) and frequency from "Качество сети"."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: CometaCoordinator,
        device_id: str,
        quantity: str,
        phase: int | None,
    ) -> None:
        super().__init__(
            coordinator, device_id, f"{quantity}_{phase}" if phase else quantity
        )
        self._quantity = quantity
        self._phase = phase
        if quantity == "voltage":
            self._attr_name = f"Напряжение, фаза {phase}"
            self._attr_device_class = SensorDeviceClass.VOLTAGE
            self._attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
            self._attr_suggested_display_precision = 1
        elif quantity == "current":
            self._attr_name = f"Ток, фаза {phase}"
            self._attr_device_class = SensorDeviceClass.CURRENT
            self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
            self._attr_suggested_display_precision = 2
        else:
            self._attr_name = "Частота сети"
            self._attr_device_class = SensorDeviceClass.FREQUENCY
            self._attr_native_unit_of_measurement = UnitOfFrequency.HERTZ
            self._attr_suggested_display_precision = 2

    @property
    def native_value(self) -> float | None:
        latest = _latest_power(self._dev)
        if not latest:
            return None
        if self._quantity == "frequency":
            return latest.get("frequency")
        return (latest.get(self._quantity) or {}).get(self._phase)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        latest = _latest_power(self._dev)
        return {"measured_at": latest["time"].isoformat()} if latest else None

