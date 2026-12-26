"""Local Bold Classic entry control, scoped to the entrance cylinder."""

import asyncio
from collections.abc import Coroutine
from datetime import timedelta
import logging
from time import monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import Event, EventStateChangedData, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.json import load_json_object

from .boldsmartlock import (
    COMMAND_ACTIVATE,
    BoldError,
    BoldEventType,
    async_send_command,
)
from .entity import BoldEntity, command_error
from .unlock import UnlockMethod

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from bleak_retry_connector import BleakClientWithServiceCache

    from .boldsmartlock import BoldDevice
    from .coordinator import BoldRuntimeData
    from .lock import BoldLock as _EntryBase
else:
    # The actual base is supplied by EntryLock in lock.py.
    _EntryBase = object

_LOG = logging.getLogger(__name__)
BT_FIRST = (UnlockMethod.PREFER_BLUETOOTH, UnlockMethod.BLUETOOTH_ONLY)
OPTIONS = {
    "preconexion": (
        "Preconexión tras cancela (s)",
        ["0", "4", "8", "10", "15", "30"],
        "10",
    ),
    "reintentos": ("Reintentos de conexión", ["0", "1", "2"], "2"),
}


def load_entry_config(path: str) -> tuple[int | None, str]:
    """Read the optional gate pairing outside the integration directory."""
    config = load_json_object(path)
    if not config:
        return None, ""
    cylinder, gate = config.get("cylinder"), config.get("gate")
    if (
        type(cylinder) is not int
        or cylinder <= 0
        or not isinstance(gate, str)
        or not gate.startswith("button.")
        or not valid_entity_id(gate)
    ):
        raise HomeAssistantError("Invalid cylinder or gate in bold_entry.json")
    return cylinder, gate


def settings(data: BoldRuntimeData) -> dict[str, Any]:
    """Share the selected options between the lock and its controls."""
    if not data.entry_options:
        data.entry_options.update({k: v[2] for k, v in OPTIONS.items()})
    return data.entry_options


class EntryOption(BoldEntity, SelectEntity, RestoreEntity):
    """Select a preparation window or a connection retry limit."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:bluetooth-settings"

    def __init__(self, data: BoldRuntimeData, device: BoldDevice, key: str) -> None:
        """Bind the control to the configured lock."""
        super().__init__(data.devices, device, key)
        self._options = settings(data)
        self._key = key
        self._attr_name, self._attr_options, _ = OPTIONS[key]

    @property
    def current_option(self) -> str:
        """Return the selected value."""
        return str(self._options[self._key])

    async def async_added_to_hass(self) -> None:
        """Initialize the entity and its subscriptions."""
        await super().async_added_to_hass()
        old = await self.async_get_last_state()
        if old and old.state in self.options:
            self._options[self._key] = old.state

    async def async_select_option(self, option: str) -> None:
        """Apply an option and release any obsolete connection."""
        if option not in self.options:
            raise HomeAssistantError("Opción de acceso no válida")
        self._options[self._key] = option
        if self._key == "preconexion" and (reset := self._options.get("release")):
            reset()
        self.async_write_ha_state()


class EntryMixin(_EntryBase):
    """Preconnect only. The gate cannot request an activation."""

    async def async_added_to_hass(self) -> None:
        """Initialize the entity and its subscriptions."""
        self._prefs = settings(self._data)
        self._warm: BleakClientWithServiceCache | None = None
        self._pending: asyncio.Task[None] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._busy = self._removed = False
        self._phase = self._route_used = ""
        self._quiet = self._next_gate = self._until = 0.0
        self._prep_result = "Sin probar"
        self._prep_ms: int | None = None
        self._prep_tries = 0
        self._lost_ms: int | None = None
        self._generation = 0
        self._attempt = 0
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._data.entry_gate], self._gate
            )
        )
        self.async_on_remove(
            self.hass.bus.async_listen(
                "bold_diagnostico_preconexion", self._diagnose_preparation
            )
        )
        self._prefs["release"] = self._stop_warm
        self.async_on_remove(
            self._data.unlock_methods.async_add_listener(
                self.device_id, self._stop_warm
            )
        )
        self.async_on_remove(self._shutdown_entry)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Report preparation and command progress."""
        attrs = dict(super().extra_state_attributes or {})
        phase = self._phase
        if self._is_active:
            phase = "Activada"
        elif (self._warm is not None and not self._warm.is_connected) or not phase:
            phase = "Lista"
        attrs.update(
            estado_apertura=phase,
            via_apertura=self._route_used,
            intento_conexion=self._attempt,
            preconexion_resultado=self._prep_result,
            preconexion_ms=self._prep_ms,
            preconexion_intentos=self._prep_tries,
            preconexion_perdida_ms=self._lost_ms,
        )
        return attrs

    def _show(self, phase: str) -> None:
        self._phase = phase
        if not self._removed:
            self.async_write_ha_state()

    def _method(self) -> UnlockMethod:
        return self._data.unlock_methods.get(self.device_id)

    def _background(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        return self.coordinator.config_entry.async_create_background_task(
            self.hass, coro, "Bold: enlace previo"
        )

    @callback
    def _gate(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if (
            not old
            or not new
            or old.state == new.state
            or new.attributes.get("restored")
        ):
            return
        stamp = dt_util.parse_datetime(new.state)
        if (
            not stamp
            or stamp.tzinfo is None
            or not -1 <= (dt_util.utcnow() - stamp).total_seconds() <= 5
        ):
            return
        self._start_preparation()

    async def _diagnose_preparation(self, event: Event) -> None:
        """Admin-only connection check, independent of all door actions."""
        if not event.context.user_id or event.data.get("entity_id") != self.entity_id:
            return
        user = await self.hass.auth.async_get_user(event.context.user_id)
        if user and user.is_admin and user.is_active:
            self._start_preparation()

    @callback
    def _start_preparation(self) -> None:
        seconds = int(self._prefs["preconexion"])
        if (
            not seconds
            or self._removed
            or self._busy
            or self._pending
            or self._warm
            or self._is_active
            or monotonic() < max(self._quiet, self._next_gate)
            or self._method() not in BT_FIRST
            or self._bluetooth_lock.locked()
            or not self._data.bluetooth.is_reachable(self.device_id)
        ):
            return
        started = monotonic()
        self._next_gate = started + 30
        self._until = started + seconds
        self._prep_ms = None
        self._lost_ms = None
        self._prep_tries = 0
        self._prep_result = "En curso"
        self._launch_preparation(started)

    @callback
    def _launch_preparation(self, started: float) -> None:
        task = self._background(self._prepare(started))
        self._pending = None if task.done() else task
        task.add_done_callback(self._clear_pending)

    @callback
    def _clear_pending(self, task: asyncio.Task[None]) -> None:
        if self._pending is task:
            self._pending = None

    @callback
    def _watch_warm(self, started: float) -> None:
        """Check the cached connection flag locally. Never ping the cylinder."""
        self._timer = None
        if self._warm is None:
            return
        now = monotonic()
        left = self._until - now
        if (
            self._removed
            or self._is_active
            or left <= 0
            or self._method() not in BT_FIRST
        ):
            self._discard()
            return
        if self._warm.is_connected:
            self._timer = self.hass.loop.call_later(
                min(0.25, left), self._watch_warm, started
            )
            return
        self._lost_ms = round(1000 * (now - started))
        self._discard()
        # A previous success still counts toward the two-attempt cap.
        if (
            left >= 2
            and self._prep_tries == 1
            and int(self._prefs["reintentos"])
            and not self._busy
            and not self._pending
            and not self._bluetooth_lock.locked()
            and int(self._prefs["preconexion"])
            and self._data.bluetooth.is_reachable(self.device_id)
        ):
            self._prep_ms = None
            self._launch_preparation(started)

    @staticmethod
    async def _release(client: BleakClientWithServiceCache) -> None:
        try:
            async with asyncio.timeout(3):
                await client.disconnect()
        except Exception as exc:  # noqa: BLE001 - best-effort background task
            _LOG.debug("Bold: cierre del enlace %s", type(exc).__name__)

    @callback
    def _discard(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._warm is not None:
            client, self._warm = self._warm, None
            self._prep_result = (
                "Enlace perdido"
                if not client.is_connected
                else "Fin de ventana"
                if monotonic() >= self._until - 0.01
                else "Liberada"
            )
            self._background(self._release(client))
        if self._phase in ("Preparando", "Bluetooth listo"):
            self._show("")

    @callback
    def _stop_warm(self) -> None:
        if self._pending:
            self._pending.cancel()
        self._discard()

    @callback
    def _shutdown_entry(self) -> None:
        self._prefs.pop("release", None)
        self._removed = True
        self._generation += 1
        if self._pending:
            self._pending.cancel()
        self._discard()

    async def _connect(
        self, device: BLEDevice, timeout: float
    ) -> BleakClientWithServiceCache:
        from bleak_retry_connector import (  # noqa: PLC0415
            BleakClientWithServiceCache,
            establish_connection,
        )

        async with asyncio.timeout(timeout):
            return await establish_connection(
                BleakClientWithServiceCache,
                device,
                device.name or device.address,
                max_attempts=1,
            )

    async def _prepare(self, started: float) -> None:  # noqa: C901
        """Overlap the gate request, including a slow initial BLE connection."""
        from bleak.exc import BleakError  # noqa: PLC0415

        client = None
        try:
            # One optional retry inside the same window. When unlock is
            # already waiting, hand a failed connection back to its own loop.
            tries = 1 + min(1, int(self._prefs["reintentos"]))
            for attempt in range(self._prep_tries + 1, tries + 1):
                if attempt > 1:
                    if self._busy or self._until - monotonic() < 1.25:
                        return
                    await asyncio.sleep(0.25)
                    if self._busy:
                        return
                dev = self._data.bluetooth.ble_device(self.device_id)
                if (
                    not dev
                    or self._is_active
                    or self._removed
                    or self._method() not in BT_FIRST
                    or not int(self._prefs["preconexion"])
                    or monotonic() >= self._until
                ):
                    self._prep_result = "Sin dispositivo disponible"
                    return
                self._prep_tries = attempt
                self._prep_result = "En curso"
                if not self._busy:
                    self._show("Preparando")
                try:
                    # The gate usually returns at +4 s. Do not cancel a
                    # healthy connection at +3.5 s, just before handoff.
                    client = await self._connect(
                        dev, min(6.0, max(0, self._until - monotonic()))
                    )
                except (TimeoutError, OSError, BleakError) as exc:
                    self._prep_result = type(exc).__name__
                    continue
                break
            if client is None:
                return
            left = self._until - monotonic()
            if (
                self._removed
                or self._is_active
                or left <= 0
                or self._method() not in BT_FIRST
                or not int(self._prefs["preconexion"])
                or not client.is_connected
            ):
                self._prep_result = "Enlace no utilizable"
                return
            self._warm, client = client, None
            self._timer = self.hass.loop.call_later(
                min(0.25, left), self._watch_warm, started
            )
            self._prep_result = "Lista"
            self._prep_ms = round(1000 * (monotonic() - started))
            if not self._busy:
                self._show("Bluetooth listo")
        except asyncio.CancelledError:
            self._prep_result = "Cancelada"
            raise
        except Exception as exc:  # noqa: BLE001 - best-effort background task
            self._prep_result = type(exc).__name__
            _LOG.debug("Bold: sin preconexión (%s)", type(exc).__name__)
        finally:
            if self._prep_ms is None:
                self._prep_ms = round(1000 * (monotonic() - started))
            if client is not None:
                self._background(self._release(client))
            if self._phase == "Preparando":
                self._show("")

    @callback
    def _handle_events_update(self) -> None:
        before = self._is_active
        super()._handle_events_update()
        if self._is_active:
            self._phase = ""
            self._quiet = 0.0
            if self._pending:
                self._pending.cancel()
            self._discard()
            if not before:
                self.async_write_ha_state()
        for event in self._events.data or []:
            if event.device_id != self.device_id:
                continue
            if (
                event.type in (BoldEventType.DEACTIVATION, BoldEventType.LOCKED)
                and abs((dt_util.utcnow() - event.time).total_seconds()) < 12
            ):
                self._generation += 1
                self._discard()
                if self._pending:
                    self._pending.cancel()

    def _check(self, generation: int, method: UnlockMethod) -> None:
        if (
            self._removed
            or self._generation != generation
            or self._method() != method
            or self._is_active
            or self.device_id not in self.coordinator.data
        ):
            raise HomeAssistantError("Bold: petición cancelada por cambio de estado")

    async def async_lock(self, **kwargs: Any) -> None:
        """Cancel preparation before delegating the explicit lock action."""
        self._generation += 1
        if self._pending:
            self._pending.cancel()
        self._discard()
        if self._busy:
            raise HomeAssistantError("Bold: solicitud en curso")
        await super().async_lock(**kwargs)

    async def async_unlock(self, **kwargs: Any) -> None:
        """Serialize activation and guard against duplicate sends."""
        if self._is_active:
            self._show("")
            return
        if self._removed or self._busy or monotonic() < self._quiet:
            raise HomeAssistantError("Bold: espera a que termine el intento anterior")
        self._deadline = monotonic() + 11.5
        self._busy = True
        self._attempt = 0
        self._sent = False
        self._route_used = ""
        try:
            self._show("Conectando")
            await super().async_unlock(**kwargs)
        except Exception, asyncio.CancelledError:
            if self._is_active:
                self._show("")
            elif self._sent:
                self._quiet = monotonic() + max(
                    20, self._activation_time.total_seconds()
                )
                self._show("Error · sin confirmación, comprueba el pomo")
            else:
                self._quiet = monotonic() + 2
                self._show("Error · no se envió la apertura")
            raise
        else:
            self._show("")
        finally:
            self._busy = False
            self._attr_is_unlocking = self._attr_is_locking = False
            if not self._removed:
                self.async_write_ha_state()

    async def _async_send(self, command_type: str) -> timedelta | None:
        if command_type != COMMAND_ACTIVATE:
            return await super()._async_send(command_type)
        method = self._method()
        generation = self._generation
        can_connect = self._connect_usable()
        try:
            if method in BT_FIRST or (
                method == UnlockMethod.PREFER_CONNECT and not can_connect
            ):
                answer = await self._try_local(method, generation)
                if self._sent:
                    return answer
            self._check(generation, method)
            if monotonic() > self._deadline + 1:
                raise HomeAssistantError("Bold: petición caducada")
            if method == UnlockMethod.BLUETOOTH_ONLY or not self._connect_usable():
                raise HomeAssistantError("Bold: sin conexión disponible")
            self._discard()
            self._route_used = "Bold Connect"
            self._show("Abriendo")
            self._sent = True
            async with asyncio.timeout(10):
                return await self._async_send_connect(COMMAND_ACTIVATE)
        except BoldError as exc:
            raise command_error(exc) from exc
        except TimeoutError as exc:
            raise HomeAssistantError("Bold: tiempo agotado, verifica el pomo") from exc

    async def _try_local(  # noqa: C901
        self, method: UnlockMethod, generation: int
    ) -> timedelta | None:
        if self._pending:
            try:
                await asyncio.shield(self._pending)
            except asyncio.CancelledError:
                if (task := asyncio.current_task()) and task.cancelling():
                    raise
        async with self._bluetooth_lock:
            if self._disconnecting is not None:
                await self._disconnecting
                self._disconnecting = None
            tries = int(self._prefs["reintentos"]) + 1
            for n in range(tries):
                self._check(generation, method)
                if monotonic() >= self._deadline:
                    self._discard()
                    return None
                device = self._data.bluetooth.ble_device(self.device_id)
                keys = self._data.bluetooth_keys.get(self.device_id)
                cmd = self._data.bluetooth_keys.command(
                    self.device_id, COMMAND_ACTIVATE
                )
                if (
                    not device
                    or not keys
                    or cmd is None
                    or not self._data.bluetooth.is_reachable(self.device_id)
                ):
                    self._discard()
                    return None
                self._route_used = "Bluetooth"
                self._attempt = n + 1
                self._show(
                    "Conectando"
                    if n == 0
                    else f"Conectando · reintento {n}/{tries - 1}"
                )
                client = self._warm
                if client is not None:
                    if (
                        monotonic() >= self._until
                        or not client.is_connected
                        or client.address != device.address
                        or not int(self._prefs["preconexion"])
                    ):
                        self._discard()
                        client = None
                    else:
                        self._warm = None
                        self._discard()
                        self._prep_result = "Reutilizada"
                        self._route_used = "Bluetooth anticipado"
                if client is None:
                    try:
                        client = await self._connect(
                            device, min(3.5, max(0, self._deadline - monotonic()))
                        )
                    except Exception as exc:
                        from bleak.exc import BleakError  # noqa: PLC0415

                        if not isinstance(exc, (BleakError, OSError, TimeoutError)):
                            raise HomeAssistantError(
                                "Bold: fallo de preparación"
                            ) from exc
                        _LOG.info(
                            "Bold: conexión %s/%s fallida (%s)",
                            n + 1,
                            tries,
                            type(exc).__name__,
                        )
                        if n + 1 < tries:
                            await asyncio.sleep(0.35)
                        continue

                def before_send() -> None:
                    self._check(generation, method)
                    if monotonic() > self._deadline + 1:
                        raise HomeAssistantError("Bold: petición caducada")
                    self._show("Abriendo")
                    self._sent = True

                # From here on only the existing library may send one command.
                # Any exception while submitting or awaiting its answer is final.
                try:
                    seconds = await async_send_command(
                        device,
                        keys.handshake_key.value,
                        keys.handshake_payload.value,
                        cmd,
                        timeout=min(5, max(0.1, self._deadline - monotonic())) + 1,
                        disconnect_later=self._disconnect_later,
                        connected_client=client,
                        before_command=before_send,
                    )
                except BoldError as exc:
                    from bleak.exc import BleakError  # noqa: PLC0415

                    if self._sent or not isinstance(
                        exc.__cause__, (BleakError, TimeoutError, OSError)
                    ):
                        raise
                    if n + 1 < tries:
                        await asyncio.sleep(0.35)
                    continue
                return timedelta(seconds=seconds) if seconds else None
        return None
