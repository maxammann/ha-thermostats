"""Admin-only week planner inside the TRV Schedule integration settings."""

from __future__ import annotations

from pathlib import Path

import voluptuous as vol

from homeassistant.components import panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback

from .schedule import parse_week, serialize_week

DOMAIN = "trv_schedule"
PANEL_PATH = "trv-schedule"


async def async_register(hass: HomeAssistant) -> None:
    frontend = Path(__file__).parent / "frontend"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/{DOMAIN}/frontend", str(frontend), False)]
    )
    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="trv-schedule-panel",
        frontend_url_path=PANEL_PATH,
        module_url=f"/{DOMAIN}/frontend/week-planner.js",
        require_admin=True,
        config_panel_domain=DOMAIN,
    )
    websocket_api.async_register_command(hass, ws_get_schedules)
    websocket_api.async_register_command(hass, ws_set_schedule)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_schedules"})
@websocket_api.require_admin
@callback
def ws_get_schedules(hass, connection, msg) -> None:
    coordinator = hass.data.get(DOMAIN)
    if coordinator is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Integration is not running")
        return
    connection.send_result(msg["id"], coordinator.schedule_data())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_schedule",
        vol.Required("name"): str,
        vol.Optional("revision"): str,
        vol.Optional("week"): dict,
        vol.Optional("preview"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set_schedule(hass, connection, msg) -> None:
    coordinator = hass.data.get(DOMAIN)
    if coordinator is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Integration is not running")
        return
    name = msg["name"]
    if name not in coordinator.rooms:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Unknown room")
        return
    try:
        if msg.get("preview"):
            week = parse_week(msg["week"])
            connection.send_result(msg["id"], {"week": serialize_week(week)})
            return
        await coordinator.set_schedule(name, msg.get("week"), msg.get("revision"))
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    connection.send_result(msg["id"], coordinator.schedule_data())
