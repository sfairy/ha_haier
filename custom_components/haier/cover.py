import logging

from homeassistant.components.cover import CoverEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from . import async_register_entity
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity
from .helpers import try_read_as_bool

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    await async_register_entity(
        hass,
        entry,
        async_add_entities,
        Platform.COVER,
        lambda device, attribute: HaierCover(device, attribute)
    )

class HaierCover(HaierAbstractEntity, CoverEntity):
    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)

    def _update_value(self):
        self._attr_is_closed = try_read_as_bool(self._attributes_data['onOffStatus'])
        self._attr_current_cover_position = int(self._attributes_data['openDegree'])

    async def async_open_cover(self, **kwargs) -> None:
        _LOGGER.debug("执行窗帘打开")
        await self._send_command({
            'onOffStatus': True
        })

    async def async_close_cover(self, **kwargs) -> None:
        _LOGGER.debug("执行窗帘关闭")
        await self._send_command({
            'onOffStatus': False
        })

    async def async_stop_cover(self, **kwargs) -> None:
        _LOGGER.debug("执行窗帘暂停")
        await self._send_command({
            'pause': True
        })

    async def async_set_cover_position(self, **kwargs) -> None:
        _LOGGER.debug("执行设置窗帘开合度")
        await self._send_command({
            'openDegree': kwargs['position']
        })
