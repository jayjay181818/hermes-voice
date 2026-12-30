"""Bind one ESPHome satellite by its registry identity, not a display name."""

import probatio as vol

from homeassistant.config_entries import ConfigFlow
from homeassistant.const import __version__
from homeassistant.helpers import entity_registry as er, selector

from .api import client_tls, endpoint
from .const import CORE, DOMAIN, NAME, VERSION as ENTRY_VERSION

USER_SCHEMA = vol.Schema(
    {
        vol.Required("satellite"): selector.EntitySelector(
            selector.EntitySelectorConfig(
                filter={"domain": "assist_satellite", "integration": "esphome"}
            )
        ),
        vol.Required("address"): str,
        vol.Required("port"): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        vol.Required("bundle"): str,
    }
)


class PrivateTurnsFlow(ConfigFlow, domain=DOMAIN):
    VERSION = ENTRY_VERSION

    async def async_step_user(self, user_input=None):
        if __version__ != CORE:
            return self.async_abort(reason="unsupported_core")
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        errors = {}
        if user_input is not None:
            satellite = er.async_get(self.hass).async_get(user_input["satellite"])
            if not satellite or satellite.platform != "esphome" or not satellite.device_id:
                errors["satellite"] = "invalid_satellite"
            else:
                try:
                    endpoint(user_input["address"], user_input["port"])
                    await self.hass.async_add_executor_job(client_tls, user_input["bundle"])
                except (OSError, ValueError):
                    errors["base"] = "invalid_connection"
                else:
                    await self.async_set_unique_id(DOMAIN)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=NAME,
                        data={**user_input, "satellite": satellite.id, "device": satellite.device_id},
                    )
        return self.async_show_form(step_id="user", data_schema=USER_SCHEMA, errors=errors)
