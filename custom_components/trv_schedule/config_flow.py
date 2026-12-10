"""Create a management entry for the YAML-backed schedule controller."""

from __future__ import annotations

from homeassistant import config_entries

from . import DOMAIN


class TrvScheduleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_abort(reason="requires_yaml")

    async def async_step_import(self, user_input):
        await self.async_set_unique_id("yaml")
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="TRV Schedule Controller", data={})
