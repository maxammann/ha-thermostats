"""Admin-only week planner in the sidebar and integration settings."""

from __future__ import annotations

from hashlib import sha256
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
    # A new URL keeps Chrome from reusing an older module after an upgrade.
    script = await hass.async_add_executor_job((frontend / "week-planner.js").read_bytes)
    planner_hash = sha256(script).hexdigest()[:10]
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/{DOMAIN}/frontend", str(frontend), False)]
    )
    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="trv-schedule-panel",
        frontend_url_path=PANEL_PATH,
        sidebar_title="Wochenplan",
        sidebar_icon="mdi:calendar-clock",
        module_url=f"/{DOMAIN}/frontend/week-planner.js?v={planner_hash}",
        config={"planner_hash": planner_hash},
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
