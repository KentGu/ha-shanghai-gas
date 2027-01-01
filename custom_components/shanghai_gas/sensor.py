from datetime import date
from decimal import Decimal

from homeassistant.components.sensor import SensorDeviceClass as DC
from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import DATES, NUMBERS
from .coordinator import DOMAIN

PARALLEL_UPDATES = 0

FIELDS = {
    k: (
        (DC.MONETARY, "CNY")
        if k.endswith("amount")
        else (None, "CNY/m³")
        if k == "price"
        else (DC.GAS, "m³")
    )
    for k in NUMBERS
}
FIELDS.update({k: (DC.DATE, None) for k in DATES})
FIELDS.update(period=(None, None), status=(None, None), synced=(DC.TIMESTAMP, None))


FIELDS["energy_meter"] = FIELDS["meter"]


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(GasSensor(entry, key) for key in FIELDS)


class GasSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry, key):
        super().__init__(entry.runtime_data)
        self._attr_translation_key = key
        if key == "energy_meter":
            self._attr_state_class = SensorStateClass.TOTAL
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title
        )
        self._attr_device_class, self._attr_native_unit_of_measurement = FIELDS[key]

    @property
    def native_value(self):
        if self.translation_key == "energy_meter":
            return self.coordinator.guard.value
        if self.translation_key == "synced":
            return self.coordinator.synced
        return self.coordinator.data[0][self.translation_key]

    @property
    def extra_state_attributes(self):
        if self.translation_key != "period":
            return None
        return {
            "bills": [
                {
                    k: str(v) if isinstance(v, (Decimal, date)) else v
                    for k, v in b.items()
                }
                for b in self.coordinator.data[:13]
            ]
        }
