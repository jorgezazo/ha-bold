"""Simulate the entry path without any physical locks or network connections."""

# These isolated unittest simulations exercise the internal connection lifecycle.
# ruff: noqa: SLF001, PT009, PT027, D101, D102, D103, D107

import asyncio
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bleak.exc import BleakError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.bold.bold_access import EntryMixin, EntryOption
from custom_components.bold.boldsmartlock import (
    COMMAND_ACTIVATE,
    COMMAND_DEACTIVATE,
    BoldError,
    BoldEventType,
)
from custom_components.bold.unlock import UnlockMethod

CYLINDER = 1


class Base:
    extra_state_attributes = {}
    _is_active = False
    _activation_time = timedelta(seconds=20)
    _disconnecting = None
    device_id = CYLINDER

    def __init__(self):
        self._data = NS(
            entry_gate="button.gate",
            entry_options={},
            bluetooth=NS(
                ble_device=lambda _: NS(address="A"), is_reachable=lambda _: True
            ),
            unlock_methods=NS(get=lambda _: self.mode, async_add_listener=Mock()),
            bluetooth_keys=NS(
                get=lambda _: NS(
                    handshake_key=NS(value=None), handshake_payload=NS(value=None)
                ),
                command=lambda *_: True,
            ),
        )
        self._events = NS(data=[])
        self.mode = UnlockMethod.PREFER_BLUETOOTH
        self._bluetooth_lock = asyncio.Lock()
        self._async_send_connect = AsyncMock()
        self.entity_id = "lock.front_door"
        self.hass = NS(
            loop=asyncio.get_running_loop(),
            bus=NS(async_listen=Mock()),
            auth=NS(
                async_get_user=AsyncMock(return_value=NS(is_admin=True, is_active=True))
            ),
        )
        self.coordinator = NS(
            data={CYLINDER: 1},
            config_entry=NS(
                async_create_background_task=lambda hass, coro, name: (
                    asyncio.create_task(coro)
                )
            ),
        )
        self.client = NS(is_connected=True, address="A", disconnect=AsyncMock())
        self._connect = AsyncMock(return_value=self.client)
        self._disconnect_later = Mock()

    def _connect_usable(self):
        return True

    async def async_added_to_hass(self):
        pass

    async def async_unlock(self):
        await self._async_send(COMMAND_ACTIVATE)
        self._is_active = True

    def _handle_events_update(self):
        if getattr(self, "activated", False):
            self._is_active = True

    async def async_lock(self):
        await self._async_send(COMMAND_DEACTIVATE)

    async def _async_send(self, command_type):
        self.delegated = command_type

    def async_on_remove(self, *a):
        pass

    def async_write_ha_state(self):
        pass


class Lock(EntryMixin, Base):
    pass


def gate(age=0):
    return NS(
        data={
            "old_state": NS(state="unknown"),
            "new_state": NS(
                state=(dt_util.utcnow() - timedelta(seconds=age)).isoformat(),
                attributes={},
            ),
        }
    )


class Check(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(
            patch("custom_components.bold.bold_access.async_track_state_change_event")
        )
        self.lock = lock = Lock()
        await lock.async_added_to_hass()
        self.commands = 0

        async def send(*args, **kw):
            kw["before_command"]()
            self.commands += 1
            return 20

        self.send = self.enterContext(
            patch(
                "custom_components.bold.bold_access.async_send_command",
                new=AsyncMock(side_effect=send),
            )
        )

    async def test_warm_and_consume(self):
        lock = self.lock
        lock._gate(gate())
        await lock._pending
        self.assertEqual(self.commands, 0)
        self.assertEqual(
            lock.extra_state_attributes["estado_apertura"], "Bluetooth listo"
        )
        await lock.async_unlock()
        await lock.async_unlock()
        self.assertEqual(self.commands, 1)
        self.assertEqual(lock._connect.await_count, 1)
        self.assertEqual(lock._route_used, "Bluetooth anticipado")
        self.assertEqual(
            lock.extra_state_attributes["preconexion_resultado"], "Reutilizada"
        )

    async def test_late_connection_overlaps_real_gate_duration(self):
        lock = self.lock

        async def late(device, timeout):
            async with asyncio.timeout(timeout):
                await asyncio.sleep(4.25)
                return lock.client

        lock._connect.side_effect = late
        lock._gate(gate())
        await asyncio.sleep(4.014)
        self.assertEqual(self.commands, 0)
        await lock.async_unlock()
        self.assertEqual(
            (lock._connect.await_count, self.commands, lock._route_used),
            (1, 1, "Bluetooth anticipado"),
        )
        self.assertGreaterEqual(lock._prep_ms, 4200)
        self.assertEqual(lock._prep_tries, 1)

    async def test_preparation_retry(self):
        lock = self.lock
        lock._connect.side_effect = [BleakError(), lock.client]
        lock._gate(gate())
        await lock._pending
        self.assertEqual((lock._prep_tries, self.commands), (2, 0))
        await lock.async_unlock()
        self.assertEqual((lock._route_used, self.commands), ("Bluetooth anticipado", 1))

    async def test_waiting_unlock_owns_retries(self):
        lock = self.lock
        lock._connect.side_effect = [TimeoutError(), lock.client]
        lock._gate(gate())
        await lock.async_unlock()
        self.assertEqual(
            (lock._prep_tries, lock._connect.await_count, self.commands), (1, 2, 1)
        )
        self.assertEqual(lock._prep_result, "TimeoutError")

    async def test_configured_limits(self):
        lock = self.lock
        lock._prefs.update(preconexion="4", reintentos="0")
        lock._connect.side_effect = TimeoutError()
        lock._gate(gate())
        await lock._pending
        self.assertLessEqual(lock._connect.await_args.args[1], 4)
        self.assertEqual(
            (lock._prep_tries, lock._prep_result, self.commands), (1, "TimeoutError", 0)
        )

    async def test_diagnostic_cannot_activate(self):
        lock = self.lock
        event = NS(context=NS(user_id="test"), data={"entity_id": lock.entity_id})
        await lock._diagnose_preparation(event)
        await lock._pending
        self.assertEqual(lock._prep_result, "Lista")
        lock._until = monotonic()
        lock._discard()
        await asyncio.sleep(0.01)
        self.assertEqual(lock._prep_result, "Fin de ventana")
        lock.client.disconnect.assert_awaited_once()
        self.assertEqual(self.commands, 0)
        lock._async_send_connect.assert_not_called()

    async def test_diagnostic_non_admin(self):
        lock = self.lock
        event = NS(context=NS(user_id="test"), data={"entity_id": lock.entity_id})
        lock.hass.auth.async_get_user.return_value.is_admin = False
        await lock._diagnose_preparation(event)
        self.assertIsNone(lock._pending)
        lock._connect.assert_not_called()

    async def test_lost_during_prepare_and_recover(self):
        lock = self.lock
        lock._connect.side_effect = [BleakError(), TimeoutError(), lock.client]
        lock._gate(gate())
        await lock._pending
        self.assertEqual(lock._prep_result, "TimeoutError")
        await lock.async_unlock()
        self.assertEqual((lock._route_used, self.commands), ("Bluetooth", 1))

    async def test_retry_2(self):
        lock = self.lock
        lock._connect.side_effect = [TimeoutError(), BleakError(), lock.client]
        await lock.async_unlock()
        self.assertEqual(
            (
                lock._connect.await_count,
                self.commands,
                lock._async_send_connect.await_count,
            ),
            (3, 1, 0),
        )

    async def test_timeout_after_send(self):
        lock = self.lock

        async def lost(*a, **kw):
            kw["before_command"]()
            raise BoldError from TimeoutError()

        self.send.side_effect = lost
        for _ in range(2):
            with self.assertRaises(HomeAssistantError):
                await lock.async_unlock()
        self.assertEqual(self.send.await_count, 1)
        lock._async_send_connect.assert_not_called()
        self.assertIn(
            "sin confirmación", lock.extra_state_attributes["estado_apertura"]
        )

    async def test_auto_entry(self):
        lock = self.lock

        async def native(*a, **kw):
            lock._is_active = True
            lock._handle_events_update()
            kw["before_command"]()
            self.fail()

        self.send.side_effect = native
        with self.assertRaises(HomeAssistantError):
            await lock.async_unlock()
        lock._async_send_connect.assert_not_called()
        self.assertEqual(lock.extra_state_attributes["estado_apertura"], "Activada")

    async def test_release(self):
        lock = self.lock
        lock._gate(gate(90))
        self.assertIsNone(lock._pending)
        lock._gate(gate())
        await lock._pending
        lock._discard()
        await asyncio.sleep(0.01)
        lock.client.disconnect.assert_awaited_once()
        self.assertEqual(self.commands, 0)
        lock._gate(gate())
        self.assertIsNone(lock._pending)

    async def test_no_retry(self):
        lock = self.lock
        lock._prefs["reintentos"] = "0"
        lock._connect.side_effect = TimeoutError()
        await lock.async_unlock()
        self.assertEqual(
            (lock._connect.await_count, lock._async_send_connect.await_count), (1, 1)
        )

    async def test_no_fallback_bluetooth_only(self):
        lock = self.lock
        lock.mode = UnlockMethod.BLUETOOTH_ONLY
        lock._connect.side_effect = TimeoutError()
        with self.assertRaises(HomeAssistantError):
            await lock.async_unlock()
        lock._async_send_connect.assert_not_called()

    async def test_connect_only(self):
        lock = self.lock
        lock.mode = UnlockMethod.CONNECT_ONLY
        lock._gate(gate())
        await lock.async_unlock()
        lock._connect.assert_not_called()
        lock._async_send_connect.assert_awaited_once()

    async def test_simultaneous(self):
        async def waiting(*a):
            await asyncio.sleep(0.015)
            return self.lock.client

        self.lock._connect.side_effect = waiting
        res = await asyncio.gather(
            self.lock.async_unlock(), self.lock.async_unlock(), return_exceptions=True
        )
        self.assertEqual(self.commands, 1)
        self.assertIsInstance(res[1], HomeAssistantError)

    async def test_access_denied(self):
        self.send.side_effect = BoldError()
        with self.assertRaises(HomeAssistantError):
            await self.lock.async_unlock()
        self.lock._async_send_connect.assert_not_called()

    async def test_auto_entry_during_warm(self):
        lock = self.lock
        lock._gate(gate())
        await lock._pending
        lock._is_active = True
        lock._handle_events_update()
        await asyncio.sleep(0.01)
        self.assertIsNone(lock._warm)
        lock.client.disconnect.assert_awaited_once()
        await lock.async_unlock()
        self.assertEqual(self.commands, 0)

    async def test_no_gate(self):
        lock = self.lock
        lock._prefs["preconexion"] = "0"
        lock._gate(gate())
        self.assertIsNone(lock._pending)

    async def test_link_dropped(self):
        lock = self.lock
        lock._gate(gate())
        await lock._pending
        lock._warm.is_connected = False
        lock._connect.return_value = NS(address="A", is_connected=True)
        await lock.async_unlock()
        self.assertEqual((lock._connect.await_count, self.commands), (2, 1))

    async def test_early_loss_recovers_once(self):
        lock = self.lock
        lock._gate(gate())
        await lock._pending
        deadline = lock._until
        lock._connect.return_value = NS(
            address="A", is_connected=True, disconnect=AsyncMock()
        )
        lock._warm.is_connected = False
        await asyncio.sleep(0.60)
        self.assertEqual(
            (lock._prep_tries, lock._until, lock._warm.is_connected),
            (2, deadline, True),
        )
        self.assertGreater(lock._lost_ms, 0)
        lock._warm.is_connected = False
        await asyncio.sleep(0.55)
        self.assertIsNone(lock._warm)
        self.assertEqual((lock._connect.await_count, self.commands), (2, 0))

    async def test_expiry_no_new_connection(self):
        lock = self.lock
        lock._gate(gate())
        await lock._pending
        lock._until = monotonic() + 0.3
        await asyncio.sleep(0.42)
        self.assertEqual(lock._prep_result, "Fin de ventana")
        self.assertIsNone(lock._timer)
        lock.client.disconnect.assert_awaited_once()
        self.assertEqual((lock._connect.await_count, self.commands), (1, 0))

    async def test_loss_before_native_entry(self):
        lock = self.lock
        lock._gate(gate())
        await lock._pending
        lock._warm.is_connected = False
        await asyncio.sleep(0.32)
        lock._is_active = True
        lock._handle_events_update()
        await asyncio.sleep(0.3)
        self.assertEqual((lock._connect.await_count, self.commands), (1, 0))
        self.assertIsNone(lock._pending)

    async def test_control_restores_and_resets_window(self):
        with (
            patch(
                "custom_components.bold.bold_access.BoldEntity.async_added_to_hass",
                new=AsyncMock(),
            ),
            patch(
                "custom_components.bold.bold_access.BoldEntity.__init__",
                return_value=None,
            ),
        ):
            self.lock._data.devices = Mock()
            entity = EntryOption(self.lock._data, Mock(), "preconexion")
            entity.async_write_ha_state = Mock()
            entity.async_get_last_state = AsyncMock(return_value=NS(state="4"))
            await entity.async_added_to_hass()
            self.assertEqual(entity.current_option, "4")
            with self.assertRaises(HomeAssistantError):
                await entity.async_select_option("invalid")
            self.lock._gate(gate())
            task = self.lock._pending
            await entity.async_select_option("0")
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(entity.current_option, "0")

    async def test_invalid_triggers_and_shutdown(self):
        lock = self.lock
        lock._gate(NS(data={}))
        await lock._diagnose_preparation(NS(context=NS(user_id=None)))
        lock._watch_warm(monotonic())
        self.assertIsNone(lock._pending)
        lock._gate(gate())
        task = lock._pending
        lock._shutdown_entry()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.commands, 0)

    async def test_connection_adapter(self):
        device = NS(name=None, address="A")
        with patch(
            "bleak_retry_connector.establish_connection",
            new=AsyncMock(return_value=self.lock.client),
        ) as connect:
            client = await EntryMixin._connect(self.lock, device, 2)
            self.assertIs(client, self.lock.client)
            self.assertEqual(connect.await_args.kwargs["max_attempts"], 1)
        client.disconnect.side_effect = OSError()
        await self.lock._release(client)
        client.disconnect.assert_awaited_once()

    async def test_failed_preparations(self):
        lock = self.lock
        lock._until = monotonic() + 10
        lock._connect.side_effect = ValueError()
        await lock._prepare(monotonic())
        self.assertEqual(lock._prep_result, "ValueError")
        lock._prep_tries = 0
        lock._connect.side_effect = None
        lock.client.is_connected = False
        await lock._prepare(monotonic())
        self.assertEqual(lock._prep_result, "Enlace no utilizable")
        lock._data.bluetooth.ble_device = lambda _: None
        lock._prep_tries = 0
        await lock._prepare(monotonic())
        self.assertEqual(lock._prep_result, "Sin dispositivo disponible")
        self.assertEqual(self.commands, 0)

    async def test_gate_retry_yields_to_unlock(self):
        lock = self.lock
        lock._connect.side_effect = [TimeoutError(), lock.client]
        lock._gate(gate())
        await asyncio.sleep(0)
        await lock.async_unlock()
        self.assertEqual((lock._prep_tries, self.commands), (1, 1))

    async def test_external_lock_cancels_preparation(self):
        lock = self.lock
        lock._gate(gate())
        lock._events.data = [
            NS(device_id=42),
            NS(device_id=CYLINDER, type=BoldEventType.LOCKED, time=dt_util.utcnow()),
        ]
        task = lock._pending
        lock._handle_events_update()
        with self.assertRaises(asyncio.CancelledError):
            await task
        lock.activated = True
        lock._handle_events_update()
        self.assertTrue(lock._is_active)
        self.assertEqual(self.commands, 0)

    async def test_lock_during_prepare_or_unlock(self):
        lock = self.lock
        lock._gate(gate())
        await lock.async_lock()
        self.assertEqual(lock.delegated, COMMAND_DEACTIVATE)
        lock._busy = True
        with self.assertRaises(HomeAssistantError):
            await lock.async_lock()
        self.assertEqual(self.commands, 0)

    async def test_expired_before_fallback(self):
        lock = self.lock

        async def late():
            lock._deadline = monotonic() - 5

        lock._disconnecting = late()
        with self.assertRaisesRegex(HomeAssistantError, "caducada"):
            await lock.async_unlock()
        lock._async_send_connect.assert_not_called()
        self.assertEqual(self.commands, 0)

    async def test_missing_device_and_cloud_timeout(self):
        lock = self.lock
        lock._data.bluetooth.ble_device = lambda _: None
        lock._async_send_connect.side_effect = TimeoutError()
        with self.assertRaisesRegex(HomeAssistantError, "tiempo agotado"):
            await lock.async_unlock()
        lock._async_send_connect.assert_awaited_once()
        self.assertEqual(self.commands, 0)

    async def test_cancelled_unlock_waiting_for_preparation(self):
        lock = self.lock
        lock._pending = asyncio.create_task(asyncio.sleep(60))
        task = asyncio.create_task(lock.async_unlock())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(lock._pending.cancelled())
        lock._pending.cancel()
        self.assertEqual(self.commands, 0)

    async def test_unexpected_error_does_not_fall_back(self):
        self.lock._connect.side_effect = ValueError()
        with self.assertRaisesRegex(HomeAssistantError, "preparación"):
            await self.lock.async_unlock()
        self.lock._async_send_connect.assert_not_called()

    async def test_expiry_immediately_before_submission(self):
        async def late(*args, **kwargs):
            self.lock._deadline = monotonic() - 5
            kwargs["before_command"]()

        self.send.side_effect = late
        with self.assertRaisesRegex(HomeAssistantError, "caducada"):
            await self.lock.async_unlock()
        self.lock._async_send_connect.assert_not_called()
        self.assertFalse(self.lock._sent)

    async def test_retry_transport_error_before_submission(self):
        send = self.send.side_effect

        async def flaky(*args, **kwargs):
            if self.send.await_count == 1:
                raise BoldError from OSError()
            return await send(*args, **kwargs)

        self.send.side_effect = flaky
        await self.lock.async_unlock()
        self.assertEqual((self.send.await_count, self.commands), (2, 1))
