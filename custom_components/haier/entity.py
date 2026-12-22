import logging
from abc import ABC, abstractmethod

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.util import slugify

from . import DOMAIN
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .core.device_gateway import get_gateway
from .core.event import EVENT_DEVICE_DATA_CHANGED, \
    EVENT_DEVICE_ONLINE_CHANGED, EVENT_GATEWAY_DISCONNECTED
from .core.event import listen_event

_LOGGER = logging.getLogger(__name__)


class HaierAbstractEntity(Entity, ABC):

    _device: HaierDevice

    _attribute: HaierAttribute

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        self._attr_unique_id = '{}.{}_{}'.format(DOMAIN, device.id, attribute.key).lower()
        self.entity_id = '{}.{}'.format(attribute.platform, slugify(self._attr_unique_id))
        self._attr_should_poll = False

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.id.lower())},
            name=device.name,
            manufacturer='海尔智家',
            model=device.product_name,
            serial_number=device.id,
        )

        self._attr_name = attribute.display_name
        for key, value in attribute.options.items():
            setattr(self, '_attr_' + key, value)

        self._device = device
        self._attribute = attribute
        # 默认为不可用状态
        self._attr_available = False
        # 保存当前设备下所有attribute的数据
        self._attributes_data = {}

    def _get_gateway(self):
        if not self.hass or self.hass.data.get(DOMAIN) is not self._runtime or not self.available:
            raise HomeAssistantError('设备状态不可用，指令无法下发')
        return get_gateway(self.hass)

    async def _send_command(self, attributes):
        await self._get_gateway().send_command(self._device.id, attributes)

    @abstractmethod
    def _update_value(self):
        pass

    async def async_added_to_hass(self) -> None:
        self._runtime = self.hass.data[DOMAIN]
        entity_name_key = '{}.{}'.format(self._device.id, self._attribute.key)
        custom_name = self._runtime.get('entity_names', {}).get(entity_name_key, '')
        if custom_name:
            self._attr_name = custom_name

        # HA 总线在事件循环内依次分发，避免线程池中的旧回调覆盖重连后的状态。
        @callback
        def gateway_disconnected_callback(event):
            self._attributes_data.clear()
            self._attr_available = False
            self.async_write_ha_state()

        self.async_on_remove(listen_event(self.hass, EVENT_GATEWAY_DISCONNECTED, gateway_disconnected_callback))

        @callback
        def data_callback(event):
            if event.data['deviceId'] != self._device.id or not event.data['attributes']:
                return
            if self.hass.data.get(DOMAIN) is not self._runtime or not self._runtime['gateway_connected']:
                return

            # DigitalModel 和 HTTP 物模型都可能省略无 value 的属性。
            self._attributes_data.update(event.data['attributes'])
            self._attr_available = True
            try:
                self._update_value()
            except (KeyError, ValueError, TypeError) as err:
                self._attr_available = False
                _LOGGER.debug('Incomplete state for %s (%s)', self._attr_unique_id, type(err).__name__)
            self.async_write_ha_state()

        self.async_on_remove(listen_event(self.hass, EVENT_DEVICE_DATA_CHANGED, data_callback))

        @callback
        def device_online_callback(event):
            if event.data['deviceId'] != self._device.id or event.data['online']:
                # 上线通知没有属性，等收到有效数据再恢复可用。
                return
            if self._runtime['ignore_device_offline']:
                return
            self._attributes_data.clear()
            self._attr_available = False
            self.async_write_ha_state()

        self.async_on_remove(listen_event(self.hass, EVENT_DEVICE_ONLINE_CHANGED, device_online_callback))
