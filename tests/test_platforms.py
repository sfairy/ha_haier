"""Non-climate entities on a local HA event bus and state machine."""
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from custom_components.haier import DOMAIN
from custom_components.haier.core.attribute import HaierAttribute
from custom_components.haier.core.device import HaierDevice
from custom_components.haier.core.event import (
    EVENT_DEVICE_DATA_CHANGED,
    EVENT_GATEWAY_DISCONNECTED,
    fire_event,
)
from custom_components.haier.select import HaierSelect
from custom_components.haier.switch import HaierSwitch
from custom_components.haier.water_heater import HaierWaterHeater


class PlatformTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(self.enterContext(TemporaryDirectory()))
        self.gateway = SimpleNamespace(send_command=AsyncMock())
        self.hass.data[DOMAIN] = {
            'gateway_connected': True,
            'gateway': self.gateway,
            'ignore_device_offline': False,
        }
        self.device = HaierDevice(None, {'deviceId': 'test'})

    async def add(self, cls, platform, key, **kwargs):
        entity = cls(self.device, HaierAttribute(key, key, platform, **kwargs))
        platform = SimpleNamespace(
            platform_data={}, config_entry=None,
            domain=platform, platform_name=DOMAIN,
            component_translations={}, platform_translations={},
        )
        entity.add_to_platform_start(self.hass, platform, None)
        await entity.add_to_platform_finish()
        return entity

    async def push(self, **attributes):
        fire_event(self.hass, EVENT_DEVICE_DATA_CHANGED, {
            'deviceId': self.device.id, 'attributes': attributes,
        })
        await self.hass.async_block_till_done()

    def state(self, entity):
        return self.hass.states.get(entity.entity_id)

    async def test_select_waits_for_reported_option(self):
        select = await self.add(
            HaierSelect, Platform.SELECT, 'cycle_sel', options={'options': ['A', 'B']},
            ext={'data_key': 'cycle', 'value_comparison_table': {
                '1': 'A', '2': 'B', 'A': '1', 'B': '2',
            }},
        )
        await self.push(cycle='1')
        await select.async_handle_select_option('B')
        self.assertEqual(select.current_option, 'A')
        self.gateway.send_command.assert_awaited_once_with('test', {'cycle': '2'})
        await self.push(unrelated='other')
        self.assertEqual(self.state(select).state, 'A')
        await self.push(cycle='2')
        self.assertEqual(self.state(select).state, 'B')

    async def test_switch_needs_its_own_value(self):
        first = await self.add(HaierSwitch, Platform.SWITCH, 'first')
        second = await self.add(HaierSwitch, Platform.SWITCH, 'second')
        await self.push(first='true')
        self.assertEqual(self.state(first).state, 'on')
        self.assertFalse(second.available)
        self.assertEqual(self.state(second).state, 'unavailable')
        await self.push(second='false')
        self.assertEqual(self.state(first).state, 'on')
        self.assertEqual(self.state(second).state, 'off')
        await second.async_turn_on()
        self.gateway.send_command.assert_awaited_once_with('test', {'second': True})
        self.assertFalse(second.is_on)

    async def test_water_temperature_cannot_cross_connections(self):
        heater = await self.add(HaierWaterHeater, Platform.WATER_HEATER, 'water')
        await self.push(onOffStatus='true', targetTemp='42', outWaterTemp='38')
        self.assertEqual(self.state(heater).attributes['current_temperature'], 38)
        self.hass.data[DOMAIN]['gateway_connected'] = False
        fire_event(self.hass, EVENT_GATEWAY_DISCONNECTED, {})
        await self.hass.async_block_till_done()
        self.assertEqual(self.state(heater).state, 'unavailable')

        self.hass.data[DOMAIN]['gateway_connected'] = True
        await self.push(targetTemp='40')
        self.assertEqual(self.state(heater).state, 'unavailable')
        await self.push(onOffStatus='false')
        self.assertEqual(self.state(heater).state, 'off')
        self.assertEqual(self.state(heater).attributes['temperature'], 40)
        self.assertIsNone(self.state(heater).attributes.get('current_temperature'))
