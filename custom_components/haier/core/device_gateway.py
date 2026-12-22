import asyncio
import base64
import json
import logging
import random
import zlib
from typing import List

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..const import DOMAIN
from .client import HaierClient
from .device import HaierDevice
from .event import (
    EVENT_DEVICE_DATA_CHANGED,
    EVENT_DEVICE_ONLINE_CHANGED,
    EVENT_GATEWAY_DISCONNECTED,
    fire_event,
)

_LOGGER = logging.getLogger(__name__)

FORCE_REFRESH_PRODUCT_NAMES = ['JSQ30-16R3BWU1']
HEARTBEAT_INTERVAL = 60
# 没有约定的心跳应答。长时间没有任何入站消息时，保守地重新订阅。
RECEIVE_TIMEOUT = 15 * 60
SEND_TIMEOUT = 10
REQUEST_TIMEOUT = 30
REFRESH_INTERVAL = 5 * 60
RETRY_INTERVAL = 60
MAX_BACKOFF = 300


def random_str(length: int = 32) -> str:
    return ''.join(random.choice('abcdef1234567890') for _ in range(length))


class GatewayConnection:
    """控制请求绑定当前连接，发送失败或断开后不转发到下一条连接。"""

    def __init__(self, ws, client_id: str):
        self.ws = ws
        self.client_id = client_id
        self.closed = asyncio.Event()

    async def send_command(self, device_id: str, attributes: dict):
        """只等待本地写入，设备状态由推送或快照确认。"""
        if self.closed.is_set() or self.ws.closed:
            self.closed.set()
            raise HomeAssistantError('设备网关已断开，指令无法下发')

        sn = random_str(32)
        payload = json.dumps({
            'agClientId': self.client_id,
            'topic': 'BatchCmdReq',
            'content': {
                'trace': random_str(32),
                'sn': sn,
                'data': [{
                    'sn': sn,
                    'index': 0,
                    'delaySeconds': 0,
                    'subSn': sn + ':0',
                    'deviceId': device_id,
                    'cmdArgs': attributes
                }]
            }
        })
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await self.ws.send_str(payload)
        except Exception as err:
            self.closed.set()
            _LOGGER.warning('Command write failed (%s)', type(err).__name__)
            raise HomeAssistantError('网关写入失败，设备执行结果未知') from None
        if self.closed.is_set() or self.ws.closed:
            self.closed.set()
            raise HomeAssistantError('网关已断开，设备执行结果未知')


def get_gateway(hass: HomeAssistant) -> GatewayConnection:
    runtime = hass.data.get(DOMAIN, {})
    gateway = runtime.get('gateway')
    if gateway is None or not runtime.get('gateway_connected'):
        raise HomeAssistantError('集成未加载或设备网关未连接，指令无法下发')
    return gateway


class HaierDeviceGateway:

    def __init__(self, hass: HomeAssistant, client: HaierClient, token: str, client_id: str):
        self._hass = hass
        self._client = client
        self._token = token
        self._client_id = client_id or random_str(32)
        self._session = async_get_clientsession(hass)
        self._runtime = hass.data[DOMAIN]
        self._connection: GatewayConnection | None = None
        self._pending: dict[str, dict] = {}
        self._offline: set[str] = set()

    def _active(self) -> bool:
        return (
            self._connection is not None
            and not self._connection.closed.is_set()
            and self._hass.data.get(DOMAIN) is self._runtime
            and self._runtime.get('gateway') is self._connection
        )

    async def connect(self, target_devices: List[HaierDevice]):
        retry_delay = 1
        loop = asyncio.get_running_loop()
        while self._hass.data.get(DOMAIN) is self._runtime:
            started = loop.time()
            try:
                await self._connect(target_devices)
            except Exception as err:
                # aiohttp 的异常文本可能含 URL 中的 token。
                if loop.time() - started >= HEARTBEAT_INTERVAL:
                    retry_delay = 1
                _LOGGER.warning('Gateway disconnected (%s), retry in %ds', type(err).__name__, retry_delay)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, MAX_BACKOFF)

    async def _connect(self, target_devices: List[HaierDevice]):
        async with asyncio.timeout(REQUEST_TIMEOUT):
            server = await self._client.get_device_gateway()
            params = {'token': self._token, 'agClientId': self._client_id}
            ws = await self._session.ws_connect(f'{server}/userag', params=params)

        connection = GatewayConnection(ws, self._client_id)
        tasks = []
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await ws.send_str(json.dumps({
                    'agClientId': self._client_id,
                    'topic': 'BoundDevs',
                    'content': {'devs': [device.id for device in target_devices]}
                }))
            if self._hass.data.get(DOMAIN) is not self._runtime:
                return

            self._offline.clear()
            self._connection = connection
            self._runtime.update(gateway=connection, gateway_connected=True)
            _LOGGER.debug('Gateway connected, subscription sent')
            # 快照不能阻塞收包。任一循环结束或控制写入失败都要清理整个会话。
            tasks = [
                asyncio.create_task(self._refresh_devices(target_devices)),
                asyncio.create_task(self._receive(ws)),
                asyncio.create_task(self._heartbeat(connection, target_devices)),
                asyncio.create_task(connection.closed.wait()),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            raise ConnectionError('gateway closed')
        finally:
            connection.closed.set()
            self._pending.clear()
            for task in tasks:
                task.cancel()
            if self._runtime.get('gateway') is connection:
                self._runtime.update(gateway=None, gateway_connected=False)
                if self._hass.data.get(DOMAIN) is self._runtime:
                    fire_event(self._hass, EVENT_GATEWAY_DISCONNECTED, {})
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                # 关闭超时不能吞掉取消信号，否则卸载时可能重新进入重试循环。
                try:
                    async with asyncio.timeout(SEND_TIMEOUT):
                        await ws.close()
                except Exception as err:
                    _LOGGER.warning('WebSocket close failed (%s)', type(err).__name__)

    async def _receive(self, ws):
        while True:
            try:
                async with asyncio.timeout(RECEIVE_TIMEOUT):
                    msg = await ws.receive()
            except TimeoutError:
                _LOGGER.warning('No inbound gateway messages for %ss', RECEIVE_TIMEOUT)
                raise
            if not self._active():
                return
            if msg.type == aiohttp.WSMsgType.TEXT:
                await self._parse_message(msg.data)
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                              aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                _LOGGER.debug('WebSocket ended (%s)', msg.type.name)
                raise ConnectionError('WebSocket closed')
            else:
                _LOGGER.debug('Ignoring WebSocket frame type %s', msg.type)

    async def _heartbeat(self, connection, devices):
        force_refresh = [d for d in devices if d.product_name in FORCE_REFRESH_PRODUCT_NAMES]
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            try:
                async with asyncio.timeout(SEND_TIMEOUT):
                    await connection.ws.send_str(json.dumps({
                        'agClientId': self._client_id,
                        'topic': 'HeartBeat',
                        'content': {'sn': random_str(32), 'duration': 0}
                    }))
            except Exception as err:
                _LOGGER.warning('Heartbeat write failed (%s)', type(err).__name__)
                raise
            for device in force_refresh:
                await connection.send_command(device.id, {'getAllProperty': 'getAllProperty'})

    async def _refresh_devices(self, devices):
        """首次、重连和低频对账共用单一循环，失败只补拉出错的设备。"""
        retry = []
        while self._active():
            failed = await self._init_devices(retry or devices)
            if not self._active():
                return
            retry = [] if retry else failed
            await asyncio.sleep(RETRY_INTERVAL if retry else REFRESH_INTERVAL)

    async def _init_devices(self, devices):
        # 从查询在线状态开始记录并发推送。上下线通知使本轮该设备的快照失效。
        self._pending = {device.id: {} for device in devices}
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                status = await self._client.get_devices_online_status()
        except Exception as err:
            _LOGGER.warning('Online status unavailable (%s), fetching snapshots', type(err).__name__)
            status = {}

        limit = asyncio.Semaphore(3)
        failed = []

        async def fetch(device):
            device_id = device.id
            async with limit:
                if device_id not in self._pending or not self._active():
                    return
                if status.get(device_id) is False and not self._pending[device_id]:
                    self._set_online(device_id, False)
                    return
                if status.get(device_id) is True and device_id in self._offline:
                    self._set_online(device_id, True)
                if device_id in self._offline:
                    return
                try:
                    async with asyncio.timeout(REQUEST_TIMEOUT):
                        snapshot = await self._client.get_device_snapshot_data(device_id)
                    if not isinstance(snapshot, dict) or not snapshot:
                        raise ValueError('empty snapshot')
                except Exception as err:
                    _LOGGER.warning('Snapshot failed for %s (%s)', device_id, type(err).__name__)
                    failed.append(device)
                    return

                changes = self._pending.get(device_id)
                if changes is not None and self._active():
                    _LOGGER.debug('Snapshot received (%d values, %d concurrent keys)', len(snapshot), len(changes))
                    fire_event(self._hass, EVENT_DEVICE_DATA_CHANGED, {
                        'deviceId': device_id,
                        'attributes': snapshot | changes,
                    })

        try:
            async with asyncio.TaskGroup() as group:
                for device in devices:
                    group.create_task(fetch(device))
            # 查询期间发生上下线切换的设备不能用旧快照，重新上线后补拉一次。
            for device in devices:
                if device.id not in self._pending and device.id not in self._offline and device not in failed:
                    failed.append(device)
        finally:
            self._pending.clear()
        return failed

    def _set_online(self, device_id, online):
        if online:
            self._offline.discard(device_id)
        else:
            self._offline.add(device_id)
        fire_event(self._hass, EVENT_DEVICE_ONLINE_CHANGED, {'deviceId': device_id, 'online': online})

    async def _parse_message(self, msg):
        msg = json.loads(msg)
        if msg['topic'] != 'GenMsgDown':
            _LOGGER.debug('Ignoring gateway topic %s', msg['topic'])
            return

        # {
        #     "agClientId": "xxxxxxx",
        #     "topic": "GenMsgDown",
        #     "content": {
        #         "businType": "DigitalModel",
        #         "data": "base64...",
        #         "dataFmt": "",
        #         "sn": "xxxxxxxxx"
        #     }
        # }

        data = base64.b64decode(msg['content']['data'])
        data = json.loads(data)

        # 设备attributes数据变动
        if msg['content']['businType'] == 'DigitalModel':
            await self._process_digital_model(data)
            return

        # 设备在线/离线监听
        if msg['content']['businType'] in ('DevOfflineNotify', 'DevOnlineNotify'):
            for device_id in data['devs']:
                self._pending.pop(device_id, None)
                self._set_online(device_id, msg['content']['businType'] == 'DevOnlineNotify')
            return

        _LOGGER.debug('Ignoring gateway message type %s', msg['content']['businType'])

    async def _process_digital_model(self, data):
        # {
        #     "args": "xxxxxxx",
        #     "dev": "deviceId.."
        # }
        deviceId = data['dev']
        data = zlib.decompress(base64.b64decode(data['args']), 16 + zlib.MAX_WBITS)
        data = json.loads(data.decode('utf-8'))

        # {
        #     "alarms": [],
        #     "attributes": [
        #         {
        #             "defaultValue": "35",
        #             "desc": "目标温度",
        #             "invisible": false,
        #             "name": "targetTemp",
        #             "operationType": "IG",
        #             "readable": true,
        #             "value": "40",
        #             "valueRange": {
        #                 "dataStep": {
        #                     "dataType": "Integer",
        #                     "maxValue": "60",
        #                     "minValue": "35",
        #                     "step": "1"
        #                 },
        #                 "type": "STEP"
        #             },
        #             "writable": true
        #         }
        #         ....
        #     ],
        #     "businessAttr": []
        # }
        attributes = {}
        for attribute in data['attributes']:
            # 有些attribute没有value字段。。。
            if 'value' not in attribute:
                continue

            attributes[attribute['name']] = attribute['value']

        if not attributes or (deviceId in self._offline and not self._runtime['ignore_device_offline']):
            return
        _LOGGER.debug(
            'DigitalModel received (%d values, power=%s, mode=%s, target=%s)',
            len(attributes), 'onOffStatus' in attributes, 'operationMode' in attributes,
            'targetTemperature' in attributes,
        )
        if deviceId in self._pending:
            self._pending[deviceId].update(attributes)
        fire_event(self._hass, EVENT_DEVICE_DATA_CHANGED, {
            'deviceId': deviceId,
            'attributes': attributes
        })
