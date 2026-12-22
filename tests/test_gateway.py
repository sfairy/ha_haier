"""Exercise v2.2.0 message formats against HA's in-memory state machine.

No HA server, account, network sockets or real devices are used.
"""
import asyncio
import base64
import gzip
import json
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import WSMsgType
from homeassistant.components.climate import HVACMode
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.haier import DOMAIN
from custom_components.haier.climate import HaierClimate
from custom_components.haier.core import device_gateway as gw
from custom_components.haier.core.attribute import HaierAttribute
from custom_components.haier.core.device import HaierDevice
from custom_components.haier.services import async_setup_services

OFF = dict(onOffStatus='false', operationMode='1', targetTemperature='26',
           indoorTemperature='23', windSpeed='2')
HEAT = dict(OFF, onOffStatus='true', operationMode='4',
            targetTemperature='28', indoorTemperature='23.5')


def encode(data, compress=False):
    raw = json.dumps(data).encode()
    return base64.b64encode(gzip.compress(raw) if compress else raw).decode()


def message(kind, data):
    return json.dumps({'topic': 'GenMsgDown', 'content': {'businType': kind, 'data': encode(data)}})


def digital(device_id='ac', **attributes):
    items = [{'name': key, 'value': value} for key, value in attributes.items()]
    items.append({'name': 'ignored'})  # no value in this frame
    return message('DigitalModel', {'dev': device_id, 'args': encode({'attributes': items}, True)})


class Socket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.sent = []
        self.closed = False
        self.fail_topic = None
        self.block_topic = None

    def feed(self, data=None, kind=WSMsgType.TEXT):
        self.inbox.put_nowait(SimpleNamespace(type=kind, data=data))

    async def send_str(self, raw):
        frame = json.loads(raw)
        self.sent.append(frame)
        if frame['topic'] == self.fail_topic:
            raise ConnectionResetError('synthetic-secret')
        if frame['topic'] == self.block_topic:
            await asyncio.Future()

    async def receive(self):
        return await self.inbox.get()

    async def close(self):
        self.closed = True

    @property
    def commands(self):
        return [f['content']['data'][0]['cmdArgs'] for f in self.sent if f['topic'] == 'BatchCmdReq']


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(self.enterContext(TemporaryDirectory()))
        self.runtime = self.hass.data[DOMAIN] = {
            'ignore_device_offline': False, 'gateway_connected': False, 'gateway': None,
        }
        async_setup_services(self.hass)
        self.client = AsyncMock()
        self.client.get_device_gateway.return_value = 'wss://example.invalid'
        self.client.get_devices_online_status.return_value = {}
        self.client.get_device_snapshot_data.return_value = OFF.copy()
        self.devices = []
        self.ac = await self.add_ac('ac')
        self.ws = Socket()
        self.session = AsyncMock()
        self.session.ws_connect.return_value = self.ws
        self.enterContext(patch.object(gw, 'async_get_clientsession', return_value=self.session))
        self.gateway = gw.HaierDeviceGateway(self.hass, self.client, 'fake', 'client')
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def add_ac(self, device_id):
        device = HaierDevice(None, {'deviceId': device_id})
        self.devices.append(device)
        entity = HaierClimate(device, HaierAttribute(
            'climate', 'AC', Platform.CLIMATE, ext={'exist_multiple_vents': False},
        ))
        platform = SimpleNamespace(
            platform_data={}, config_entry=None,
            domain='climate', platform_name=DOMAIN, component_translations={}, platform_translations={},
        )
        entity.add_to_platform_start(self.hass, platform, None)
        await entity.add_to_platform_finish()
        return entity

    def state(self, entity=None):
        return self.hass.states.get((entity or self.ac).entity_id)

    def check_ac(self, mode, target, current):
        state = self.state()
        self.assertEqual((state.state, state.attributes['temperature'],
                          state.attributes.get('current_temperature')), (mode, target, current))

    async def until(self, condition, timeout=1):
        async with asyncio.timeout(timeout):
            while not condition():
                for task in self.tasks:
                    if task.done() and not task.cancelled() and task.exception():
                        task.result()
                await asyncio.sleep(0.001)

    def start(self, reconnect=False):
        run = self.gateway.connect if reconnect else self.gateway._connect
        task = asyncio.create_task(run(self.devices))
        self.tasks.append(task)
        return task

    async def raw_command(self):
        await self.hass.services.async_call(
            DOMAIN, 'send_raw_command', {'device_id': 'ac', 'attrs': {'targetTemperature': 27}},
            blocking=True,
        )

    async def test_split_reports_and_authoritative_values(self):
        other = await self.add_ac('other')
        self.start()
        await self.until(lambda: self.state(other).state == 'off')
        for field in ('onOffStatus', 'operationMode', 'targetTemperature', 'indoorTemperature'):
            self.ws.feed(digital(**{field: HEAT[field]}))
        await self.until(lambda: self.state().attributes.get('current_temperature') == 23.5)
        self.check_ac('heat', 28, 23.5)
        self.assertEqual(self.state(other).state, 'off')
        self.assertEqual(self.state(other).attributes['temperature'], 26)
        self.ws.feed(digital(onOffStatus=False, indoorTemperature='24'))
        await self.until(lambda: self.state().state == 'off')
        self.check_ac('off', 28, 24)
        self.ws.feed(digital(**HEAT))
        await self.until(lambda: self.state().state == 'heat')
        self.check_ac('heat', 28, 23.5)

    async def test_offline_online_requires_fresh_values(self):
        self.start()
        await self.until(lambda: self.ac.available)
        self.ws.feed(message('DevOfflineNotify', {'devs': ['ac']}))
        self.ws.feed(digital(**HEAT))
        self.ws.feed(message('DevOnlineNotify', {'devs': ['ac']}))
        self.ws.feed(digital(targetTemperature='25'))
        await self.until(lambda: self.ac._attributes_data.get('targetTemperature') == '25')
        self.assertEqual(self.state().state, 'unavailable')
        self.ws.feed(digital(onOffStatus='false'))
        await self.until(lambda: self.state().state == 'off')
        self.check_ac('off', 25, None)

    async def test_ignore_offline_does_not_ignore_disconnect(self):
        self.runtime['ignore_device_offline'] = True
        task = self.start()
        await self.until(lambda: self.ac.available)
        await self.gateway._parse_message(message('DevOfflineNotify', {'devs': ['ac']}))
        self.check_ac('off', 26, 23)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.state().state, 'unavailable')
        self.assertFalse(self.ac._attributes_data)

    async def test_reconnect_rebinds_without_replaying_command_or_old_attributes(self):
        second = Socket()
        self.session.ws_connect.side_effect = [self.ws, second]
        self.client.get_device_snapshot_data.side_effect = [OFF, {'onOffStatus': True}]
        self.start(reconnect=True)
        await self.until(lambda: self.ac.available)
        await self.ac.async_turn_off()
        self.ws.feed(kind=WSMsgType.CLOSE)
        await self.until(lambda: self.ws.closed)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertFalse(self.runtime['gateway_connected'])
        await self.until(lambda: self.client.get_device_snapshot_data.await_count == 2, timeout=2)
        self.assertTrue(self.runtime['gateway_connected'])
        self.assertEqual(self.state().state, 'unavailable')
        for ws in (self.ws, second):
            self.assertEqual(ws.sent[0], {'topic': 'BoundDevs', 'agClientId': 'client',
                                          'content': {'devs': ['ac']}})
        second.feed(digital(windSpeed='2', operationMode='4', targetTemperature='28'))
        await self.until(lambda: self.state().state == 'heat')
        self.check_ac('heat', 28, None)
        self.assertEqual(self.ws.commands, [{'onOffStatus': False}])
        self.assertEqual(second.commands, [])

    async def test_snapshot_failure_isolated_and_retried(self):
        other = await self.add_ac('other')
        self.enterContext(patch.object(gw, 'RETRY_INTERVAL', 0.04))
        self.client.get_devices_online_status.side_effect = [TimeoutError(), {}]
        results = {'ac': [TimeoutError(), HEAT], 'other': [OFF]}

        async def fetch(device_id):
            result = results[device_id].pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        self.client.get_device_snapshot_data.side_effect = fetch
        with self.assertLogs(gw.__name__, level='WARNING') as log:
            self.start()
            await self.until(lambda: self.state(other).state == 'off')
            self.assertEqual(self.state().state, 'unavailable')
            await self.until(lambda: self.state().state == 'heat')
        self.check_ac('heat', 28, 23.5)
        self.assertEqual(self.client.get_device_snapshot_data.await_count, 3)
        self.assertIn('Snapshot failed', str(log.output))
        self.assertIn('Online status', str(log.output))

    async def test_reconciliation_keeps_newer_push_and_fills_other_fields(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(device_id):
            if self.client.get_device_snapshot_data.await_count == 1:
                return OFF
            started.set()
            await release.wait()
            return HEAT

        self.enterContext(patch.object(gw, 'REFRESH_INTERVAL', 0.03))
        self.client.get_device_snapshot_data.side_effect = fetch
        self.start()
        await asyncio.wait_for(started.wait(), 1)
        self.check_ac('off', 26, 23)
        self.ws.feed(digital(targetTemperature='29'))
        await self.until(lambda: self.state().attributes.get('temperature') == 29)
        self.check_ac('off', 29, 23)
        self.assertEqual(self.client.get_device_snapshot_data.await_count, 2)
        release.set()
        await self.until(lambda: self.state().state == 'heat')
        self.check_ac('heat', 29, 23.5)

    async def test_offline_invalidates_inflight_snapshot(self):
        release = asyncio.Event()

        async def fetch(device_id):
            await release.wait()
            return HEAT

        self.client.get_device_snapshot_data.side_effect = fetch
        self.start()
        await self.until(lambda: self.client.get_device_snapshot_data.await_count)
        self.ws.feed(message('DevOfflineNotify', {'devs': ['ac']}))
        await self.until(lambda: 'ac' in self.gateway._offline)
        release.set()
        await self.until(lambda: not self.gateway._pending)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertFalse(self.ac._attributes_data)

    async def test_silence_expires_even_if_heartbeat_writes_succeed(self):
        self.enterContext(patch.object(gw, 'HEARTBEAT_INTERVAL', 0.01))
        self.enterContext(patch.object(gw, 'RECEIVE_TIMEOUT', 0.06))
        task = self.start()
        await self.until(lambda: self.ac.available)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 1)
        self.assertTrue(self.ws.closed)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertIn('HeartBeat', [f['topic'] for f in self.ws.sent])
        self.assertFalse(self.ws.commands)

    async def test_heartbeat_failure_interrupts_blocked_receive(self):
        self.enterContext(patch.object(gw, 'HEARTBEAT_INTERVAL', 0.03))
        self.ws.fail_topic = 'HeartBeat'
        with self.assertLogs(gw.__name__, level='WARNING') as logs:
            task = self.start()
            await self.until(lambda: self.ac.available)
            with self.assertRaises(ConnectionResetError):
                await asyncio.wait_for(task, 1)
        self.assertNotIn('synthetic-secret', str(logs.output))
        self.assertTrue(self.ws.closed)
        self.assertIsNone(self.runtime['gateway'])
        self.assertEqual(self.state().state, 'unavailable')

    async def test_commands_fail_when_not_subscribed(self):
        self.ws.block_topic = 'BoundDevs'
        task = self.start()
        await self.until(lambda: self.ws.sent)
        with self.assertRaises(HomeAssistantError):
            await self.ac.async_set_hvac_mode(HVACMode.OFF)
        with self.assertRaises(HomeAssistantError):
            await self.raw_command()
        self.assertFalse(self.ws.commands)
        self.assertEqual(self.state().state, 'unavailable')
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.ws.closed)

    async def test_command_write_is_not_confirmation(self):
        self.client.get_device_snapshot_data.return_value = HEAT
        self.start()
        await self.until(lambda: self.ac.available)
        await self.ac.async_set_hvac_mode(HVACMode.OFF)
        await self.raw_command()
        self.assertEqual(self.ws.commands, [{'onOffStatus': False}, {'targetTemperature': 27}])
        self.check_ac('heat', 28, 23.5)
        self.ws.feed(digital(onOffStatus=False, indoorTemperature='24'))
        await self.until(lambda: self.state().state == 'off')
        self.check_ac('off', 28, 24)

    async def test_write_timeout_fails_service_and_closes_session(self):
        self.enterContext(patch.object(gw, 'SEND_TIMEOUT', 0.03))
        self.ws.block_topic = 'BatchCmdReq'
        task = self.start()
        await self.until(lambda: self.ac.available)
        with self.assertRaises(HomeAssistantError):
            await self.raw_command()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertEqual(self.ws.commands, [{'targetTemperature': 27}])
        self.assertTrue(self.ws.closed)

    async def test_power_write_failure_aborts_mode_and_closes_session(self):
        self.ws.fail_topic = 'BatchCmdReq'
        task = self.start()
        await self.until(lambda: self.ac.available)
        with self.assertRaises(HomeAssistantError):
            await self.ac.async_set_hvac_mode(HVACMode.HEAT)
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertEqual(self.ws.commands, [{'onOffStatus': True}])

    async def test_decoder_deltas_without_full_fan_data(self):
        # Exercise the actual compressed decoder independently of the connection loop.
        self.runtime['gateway_connected'] = True
        for changes in (OFF, {'onOffStatus': True}, {'operationMode': '4'},
                        {'targetTemperature': '28'}, {'indoorTemperature': '23.5'}):
            await self.gateway._parse_message(digital(**changes))
            await self.hass.async_block_till_done()
        self.check_ac('heat', 28, 23.5)
        await self.gateway._parse_message(message('DevOfflineNotify', {'devs': ['ac']}))
        await self.gateway._parse_message(message('DevOnlineNotify', {'devs': ['ac']}))
        await self.gateway._parse_message(digital(onOffStatus=True, operationMode=1, targetTemperature=25))
        self.check_ac('cool', 25, None)
        self.assertIsNone(self.ac.fan_mode)

    async def test_cancel_rejects_late_snapshot_and_close_error_does_not_restart(self):
        async def late_snapshot(device_id):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return HEAT

        self.client.get_device_snapshot_data.side_effect = late_snapshot
        self.ws.close = AsyncMock(side_effect=ConnectionResetError('synthetic-secret'))
        task = self.start(reconnect=True)
        await self.until(lambda: self.client.get_device_snapshot_data.await_count)
        self.ws.feed(digital(**OFF))
        await self.until(lambda: self.ac.available)
        self.check_ac('off', 26, 23)
        with self.assertLogs(gw.__name__, level='WARNING') as logs:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.5)
        self.assertNotIn('synthetic-secret', str(logs.output))
        self.assertEqual(self.state().state, 'unavailable')
        self.assertFalse(self.ac._attributes_data)
        self.assertIsNone(self.runtime['gateway'])
        self.assertEqual(self.session.ws_connect.await_count, 1)

    async def test_exponential_backoff_is_bounded_and_cancellable(self):
        self.client.get_device_gateway.side_effect = OSError('synthetic-secret')
        delays = []

        async def fake_sleep(delay):
            delays.append(delay)
            if len(delays) == 11:
                raise asyncio.CancelledError

        with patch.object(gw.asyncio, 'sleep', fake_sleep), self.assertLogs(gw.__name__) as logs:
            with self.assertRaises(asyncio.CancelledError):
                await self.gateway.connect(self.devices)
        self.assertEqual(delays, [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300])
        self.assertNotIn('synthetic-secret', str(logs.output))
        self.assertFalse(self.runtime['gateway_connected'])
        self.assertEqual(self.state().state, 'unavailable')

    async def test_error_frames_and_empty_snapshot_recovery(self):
        self.enterContext(patch.object(gw, 'RETRY_INTERVAL', 0.03))
        self.client.get_device_snapshot_data.side_effect = [{}, HEAT]
        with self.assertLogs(gw.__name__, level='WARNING'):
            task = self.start()
            await self.until(lambda: self.client.get_device_snapshot_data.await_count)
            self.assertEqual(self.state().state, 'unavailable')
            await self.until(lambda: self.state().state == 'heat')
        self.check_ac('heat', 28, 23.5)
        self.ws.feed(json.dumps({'topic': 'Unspecified', 'content': {}}))
        self.ws.feed(digital(onOffStatus=False))
        await self.until(lambda: self.state().state == 'off')
        self.ws.feed(kind=WSMsgType.ERROR)
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertTrue(self.ws.closed)

    async def test_closed_socket_rejects_new_command_before_receive_exits(self):
        task = self.start()
        await self.until(lambda: self.ac.available)
        self.ws.closed = True
        with self.assertRaises(HomeAssistantError):
            await self.ac.async_turn_off()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.state().state, 'unavailable')
        self.assertFalse(self.ws.commands)

    async def test_offline_online_during_snapshot_refetches_before_recovery(self):
        self.enterContext(patch.object(gw, 'RETRY_INTERVAL', 0.03))
        release = asyncio.Event()

        async def fetch(device_id):
            if self.client.get_device_snapshot_data.await_count == 1:
                await release.wait()
                return OFF
            return HEAT

        self.client.get_device_snapshot_data.side_effect = fetch
        self.start()
        await self.until(lambda: self.client.get_device_snapshot_data.await_count)
        await self.gateway._parse_message(message('DevOfflineNotify', {'devs': ['ac']}))
        await self.gateway._parse_message(message('DevOnlineNotify', {'devs': ['ac']}))
        release.set()
        await self.until(lambda: not self.gateway._pending)
        self.assertEqual(self.state().state, 'unavailable')
        await self.until(lambda: self.state().state == 'heat')
        self.check_ac('heat', 28, 23.5)
        self.assertEqual(self.client.get_device_snapshot_data.await_count, 2)

    async def test_invalid_power_is_not_reported_as_off(self):
        self.client.get_device_snapshot_data.return_value = HEAT
        self.start()
        await self.until(lambda: self.ac.available)
        self.ws.feed(digital(onOffStatus=''))
        await self.until(lambda: not self.ac.available)
        self.assertEqual(self.state().state, 'unavailable')
        self.ws.feed(digital(onOffStatus='true'))
        await self.until(lambda: self.ac.available)
        self.check_ac('heat', 28, 23.5)
