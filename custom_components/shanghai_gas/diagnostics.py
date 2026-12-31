"""Never serialize account data or API responses."""


async def async_get_config_entry_diagnostics(hass, entry):
    return {
        "version": entry.version,
        "refresh_hours": entry.options.get("hours", 24),
        "state": entry.state.value,
    }
