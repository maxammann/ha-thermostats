"""Actionable controller faults in Home Assistant Settings → System → Repairs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

DOMAIN = "trv_schedule"
GRACE = timedelta(minutes=10)


class Repairs:
    """Track one issue per condition and room, without changing valve policy."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._pending: dict[str, Callable[[], None]] = {}
        self._active: dict[str, tuple[str, dict[str, str]]] = {}
        self._stopped = False

    @staticmethod
    def _id(kind: str, room: str | None) -> str:
        return kind if room is None else f"{kind}:{room}"

    def report(
        self,
        kind: str,
        room: str | None = None,
        *,
        translation: str | None = None,
        **details: str,
    ) -> None:
        """Update an existing issue in place when its details change."""
        issue_id = self._id(kind, room)
        key = translation or kind
        if room is not None:
            details["room"] = room
        if self._stopped or self._active.get(issue_id) == (key, details):
            return
        warning = kind in {"room_sensor", "opening_limit"} or key == "bridge_interview_pending"
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False,
            severity=ir.IssueSeverity.WARNING if warning else ir.IssueSeverity.ERROR,
            translation_key=key, translation_placeholders=details or None,
        )
        self._active[issue_id] = (key, details)

    def clear(self, kind: str, room: str | None = None) -> None:
        issue_id = self._id(kind, room)
        if cancel := self._pending.pop(issue_id, None):
            cancel()
        if self._active.pop(issue_id, None) is not None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def watch(self, kind: str, room: str | None, failing: bool) -> None:
        """Allow startup, normal retries and short disconnects to settle."""
        if not failing:
            self.clear(kind, room)
            return
        issue_id = self._id(kind, room)
        if self._stopped or issue_id in self._pending or issue_id in self._active:
            return

        @callback
        def expired(_now: datetime) -> None:
            self._pending.pop(issue_id, None)
            self.report(kind, room)

        self._pending[issue_id] = async_call_later(self.hass, GRACE, expired)

    @contextmanager
    def track_io(self, kind: str, room: str | None = None) -> Iterator[None]:
        """Report a failed operation without masking its original exception."""
        try:
            yield
        except Exception:
            self.report(kind, room)
            raise
        self.clear(kind, room)

    def stop(self, *, failed_setup: bool = False) -> None:
        self._stopped = True
        for cancel in self._pending.values():
            cancel()
        self._pending.clear()
        # A failed controller cannot monitor or clear individual room faults.
        # On normal shutdown preserve Home Assistant's ignored-issue choices.
        if failed_setup:
            for issue_id in self._active:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._active.clear()
