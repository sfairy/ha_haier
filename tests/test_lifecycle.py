"""Exercise reloads with a gateway whose cancellation takes time."""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from custom_components import haier


class GatewayLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.started = []
        self.tasks = []
        self.entry = Mock(
            entry_id=self.id(),
            data={'account': {
                'token': 'first', 'app_source': haier.APP_SOURCE_OAUTH,
                'expires_at': int(time.time()) + 172800,
            }},
        )
        self.hass = Mock(data={})
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        self.hass.config_entries.async_forward_entry_unload = AsyncMock(return_value=True)
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        self.hass.async_create_background_task = self.spawn
        self.hass.config_entries.async_update_entry = self.update
        self.hass.config_entries.async_reload = self.reload
        self.client = self.enterContext(patch.object(haier, 'HaierClient')).return_value
        self.client.get_devices = AsyncMock(return_value=[])
        self.client.oauth_refresh_token = AsyncMock(return_value=SimpleNamespace(
            token='second', refresh_token='refresh', expires_in=60,
        ))
        self.timer = self.enterContext(patch.object(haier, 'async_track_time_interval'))
        self.enterContext(patch.object(haier, 'HaierDeviceGateway', self.gateway))
        self.enterContext(patch.object(haier, 'async_setup_services'))
        self.enterContext(patch.object(haier, 'async_unload_services'))

    async def asyncTearDown(self):
        self.release.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def spawn(self, coro, name=None):
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return task

    def gateway(self, hass, client, token, client_id):
        async def connect(devices):
            self.started.append(token)
            hass.data[haier.DOMAIN]['gateway_connected'] = True
            try:
                await asyncio.Future()
            finally:
                self.closing.set()
                await self.release.wait()
                if haier.DOMAIN in hass.data:
                    hass.data[haier.DOMAIN]['gateway_connected'] = False
        return SimpleNamespace(connect=connect)

    def update(self, entry, *, data, title):
        entry.data = data
        # Home Assistant schedules registered listeners on ConfigEntry changes.
        if not entry.add_update_listener.called:
            return
        listener = entry.add_update_listener.call_args.args[0]
        self.reloading = asyncio.Task(
            listener(self.hass, entry), loop=asyncio.get_running_loop(), eager_start=True,
        )
        self.tasks.append(self.reloading)

    async def reload(self, entry_id):
        await haier.async_unload_entry(self.hass, self.entry)
        self.entry.add_update_listener.reset_mock()
        await haier.async_setup_entry(self.hass, self.entry)

    async def setup_gateway(self):
        await haier.async_setup_entry(self.hass, self.entry)
        await asyncio.sleep(0)
        self.entry.data['account']['expires_at'] = int(time.time()) + 3600
        return self.timer.call_args.args[1]

    async def test_refresh_waits_for_disconnect_and_reconnects_once(self):
        tick = await self.setup_gateway()
        await tick(None)
        await asyncio.wait_for(self.closing.wait(), 1)
        await asyncio.sleep(0)
        self.assertEqual(self.started, ['first'])
        self.release.set()
        await asyncio.wait_for(self.reloading, 1)
        await asyncio.sleep(0)
        self.assertEqual(self.started, ['first', 'second'])
        self.assertTrue(self.hass.data[haier.DOMAIN]['gateway_connected'])
        # A short-lived token should not cause another refresh during reload.
        self.assertEqual(self.client.oauth_refresh_token.await_count, 1)

    async def test_unload_stops_inflight_and_queued_refreshes(self):
        tick = await self.setup_gateway()
        entered = asyncio.Event()

        async def slow_refresh(*args):
            if entered.is_set():
                return self.client.oauth_refresh_token.return_value
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                # An HTTP response can complete concurrently with unload.
                return self.client.oauth_refresh_token.return_value

        self.client.oauth_refresh_token.side_effect = slow_refresh
        running = self.spawn(tick(None))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(tick(None), 1)
        self.release.set()
        await asyncio.wait_for(haier.async_unload_entry(self.hass, self.entry), 1)
        self.assertTrue(running.done())
        self.assertEqual(self.entry.data['account']['token'], 'first')
        self.assertNotIn(haier.DOMAIN, self.hass.data)
        self.entry.data['account']['expires_at'] = int(time.time()) + 172800
        await self.setup_gateway()
        await asyncio.wait_for(tick(None), 1)
        self.assertEqual(self.client.oauth_refresh_token.await_count, 1)
        self.assertTrue(self.hass.data[haier.DOMAIN]['gateway_connected'])

    async def test_refresh_does_not_overwrite_new_account(self):
        tick = await self.setup_gateway()

        async def refresh(*args):
            self.entry.data = {'account': {'token': 'new-login'}}
            return self.client.oauth_refresh_token.return_value

        self.client.oauth_refresh_token.side_effect = refresh
        await tick(None)
        self.assertEqual(self.entry.data['account']['token'], 'new-login')
        self.assertEqual(self.started, ['first'])

    async def test_failed_setup_leaves_no_timer_or_gateway(self):
        self.client.get_devices.side_effect = RuntimeError('offline')
        with self.assertRaises(RuntimeError):
            await haier.async_setup_entry(self.hass, self.entry)
        self.assertNotIn(haier.DOMAIN, self.hass.data)
        self.timer.assert_not_called()
        self.assertEqual(self.started, [])
