"""Support for water heaters."""
import asyncio
import logging

from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    STATE_GAS,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, UnitOfTemperature, Platform
from homeassistant.core import HomeAssistant

from . import async_register_entity
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity
from .helpers import try_read_as_bool

_LOGGER = logging.getLogger(__name__)

SUPPORT_FLAGS = (
    WaterHeaterEntityFeature.AWAY_MODE | WaterHeaterEntityFeature.TARGET_TEMPERATURE | WaterHeaterEntityFeature.OPERATION_MODE
)

# HA 2026.11 起 water_heater 使用 native_temperature_* 属性，旧版本仍用 temperature_* 属性
NATIVE_TEMPERATURE = hasattr(WaterHeaterEntity, 'native_current_temperature')


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    await async_register_entity(
        hass,
        entry,
        async_add_entities,
        Platform.WATER_HEATER,
        lambda device, attribute: (
            HaierElectricWaterHeater(device, attribute)
            if attribute.ext.get('water_heater_type') == 'electric'
            else HaierWaterHeater(device, attribute)
        )
    )


class HaierWaterHeaterBase(HaierAbstractEntity, WaterHeaterEntity):
    def _set_temperatures(self, current, target):
        current = float(current) if current is not None else None
        target = float(target) if target is not None else None
        if NATIVE_TEMPERATURE:
            self._attr_native_current_temperature = current
            self._attr_native_target_temperature = target
        else:
            self._attr_current_temperature = current
            self._attr_target_temperature = target


class HaierWaterHeater(HaierWaterHeaterBase):

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        if NATIVE_TEMPERATURE:
            self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        else:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_supported_features = SUPPORT_FLAGS

    @property
    def operation_list(self):
        """List of available operation modes."""
        return [STATE_OFF, STATE_GAS]

    async def async_set_temperature(self, **kwargs) -> None:
        await self._send_command({
            'targetTemp': kwargs['temperature']
        })

    def _update_value(self):
        current = self._attributes_data.get('outWaterTemp')
        target = self._attributes_data.get('targetTemp')
        self._set_temperatures(current, target)

        if not try_read_as_bool(self._attributes_data['onOffStatus']):
            self._attr_current_operation = STATE_OFF
            self._attr_is_away_mode_on = True
        else:
            self._attr_current_operation = STATE_GAS
            self._attr_is_away_mode_on = False

    async def async_turn_away_mode_on(self):
        """Turn away mode on."""
        await self._send_command({
            'onOffStatus': False
        })

    async def async_turn_away_mode_off(self):
        """Turn away mode off."""
        await self._send_command({
            'onOffStatus': True
        })

    async def async_set_operation_mode(self, operation_mode):
        """Set operation mode"""
        if operation_mode == STATE_GAS:
            power_state = True
        else:
            power_state = False
        await self._send_command({
            'onOffStatus': power_state
        })


class HaierElectricWaterHeater(HaierWaterHeaterBase):
    """储水式电热水器。

    物模型中 targetTemperature 为只读属性，控温实际使用可写的组命令
    scourTargetTemp（“洗浴温度”）；heatingMode（半胆加热/整胆加热）只在
    开机状态下写入才会生效，因此从关机状态切换到加热模式时会先开机，
    待设备真正开机后再下发模式命令。
    """

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)

        if NATIVE_TEMPERATURE:
            self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        else:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS

        self._attr_supported_features = (
            WaterHeaterEntityFeature.TARGET_TEMPERATURE
            | WaterHeaterEntityFeature.OPERATION_MODE
            | WaterHeaterEntityFeature.ON_OFF
        )

        ext = attribute.ext
        self._set_temperature_key = ext.get('set_temperature_key', 'scourTargetTemp')
        self._target_temperature_key = ext.get('target_temperature_key', 'targetTemperature')
        self._current_temperature_key = ext.get('current_temperature_key', 'currentTemperature')
        self._on_off_key = ext.get('on_off_key', 'onOffStatus')
        self._heating_mode_key = ext.get('heating_mode_key', 'heatingMode')
        self._heating_mode_value_by_option = ext.get(
            'heating_mode_value_by_option', {'半胆加热': '1', '整胆加热': '2'}
        )
        self._heating_mode_option_by_value = ext.get(
            'heating_mode_option_by_value', {'1': '半胆加热', '2': '整胆加热'}
        )
        self._default_operation = ext.get('default_operation', '整胆加热')

        self._attr_current_operation = STATE_OFF

    @property
    def operation_list(self):
        """List of available operation modes."""
        return [STATE_OFF, *self._heating_mode_value_by_option.keys()]

    async def async_set_temperature(self, **kwargs) -> None:
        """Set new target temperature."""
        temperature = kwargs.get('temperature')
        if temperature is None:
            return

        value = float(temperature)
        # 物模型 dataType 为 Integer，云端接受的属性值为字符串
        if float(self._attribute.options.get('target_temperature_step') or 1) >= 1:
            value = int(round(value))

        await self._send_command({
            self._set_temperature_key: str(value)
        })

    async def async_turn_on(self, **kwargs) -> None:
        """Turn the water heater on."""
        await self._send_command({
            self._on_off_key: True
        })

    async def async_turn_off(self, **kwargs) -> None:
        """Turn the water heater off."""
        await self._send_command({
            self._on_off_key: False
        })

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set new operation mode."""
        if operation_mode == STATE_OFF:
            await self._send_command({
                self._on_off_key: False
            })
            return

        mode_value = self._heating_mode_value_by_option.get(operation_mode)
        if mode_value is None:
            raise ValueError('Unsupported operation mode: {}'.format(operation_mode))

        if self._is_power_on():
            await self._send_command({
                self._heating_mode_key: mode_value
            })
            return

        # 保留原有开机顺序和延迟，但不能将第二条指令交给重连后的新会话。
        gateway = self._get_gateway()
        await gateway.send_command(self._device.id, {self._on_off_key: True})
        await asyncio.sleep(3)
        await gateway.send_command(self._device.id, {self._heating_mode_key: mode_value})

    def _is_power_on(self) -> bool:
        try:
            return try_read_as_bool(self._attributes_data.get(self._on_off_key))
        except ValueError:
            return False

    def _update_value(self):
        data = self._attributes_data
        self._set_temperatures(data.get(self._current_temperature_key), data.get(self._target_temperature_key))

        if not try_read_as_bool(data[self._on_off_key]):
            self._attr_current_operation = STATE_OFF
            return

        self._attr_current_operation = self._heating_mode_option_by_value.get(
            str(data[self._heating_mode_key]), self._default_operation
        )
