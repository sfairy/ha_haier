import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, SUPPORTED_PLATFORMS, FILTER_TYPE_EXCLUDE, FILTER_TYPE_INCLUDE, TOKEN_BUFFER_INTERVAL
from .core.client import APP_SOURCE_OAUTH, HaierClient, HaierClientException, TokenInfo
from .core.config import AccountConfig, DeviceFilterConfig, EntityFilterConfig, EntityNameConfig, PreferencesConfig
from .core.device_gateway import HaierDeviceGateway
from .core.migration import CONFIG_ENTRY_MIGRATOR
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

# token 的刷新节流跨重载生效。
# 防止"刷新拿到的有效期比缓冲窗口还短"时陷入 刷新->重载->刷新 的死循环。
_TOKEN_REFRESHED_AT: dict[str, int] = {}
_TOKEN_REFRESH_GUARD_SECONDS = 300


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """迁移旧版配置。"""
    return CONFIG_ENTRY_MIGRATOR.migrate(hass, entry)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    entity_name_cfg = EntityNameConfig(hass, entry)

    data = {
        'cancel_token_updater': None,
        'token_task': None,
        'gateway_task': None,
        'gateway': None,
        'entity_names': entity_name_cfg.all_names,
        'gateway_connected': False,
    }

    try:
        update_token = await _prepare_token_updater(hass, entry, data)
    except HaierClientException as err:
        raise ConfigEntryNotReady('Haier authentication failed') from err

    account_cfg = AccountConfig(hass, entry)
    preferences_cfg = PreferencesConfig(hass, entry)
    client = HaierClient(hass, account_cfg.client_id, account_cfg.token, account_cfg.access_user_token, account_cfg.app_source)
    data['client'] = client

    # 是否忽略设备离线状态，供实体在收到离线事件时判断是否保留最后状态
    data['ignore_device_offline'] = preferences_cfg.ignore_device_offline

    devices = await client.get_devices()
    _LOGGER.info('共获取到{}个设备'.format(len(devices)))
    data['devices'] = devices
    hass.data[DOMAIN] = data
    try:
        gateway = HaierDeviceGateway(hass, client, account_cfg.token, account_cfg.client_id)
        await hass.config_entries.async_forward_entry_setups(entry, SUPPORTED_PLATFORMS)
    except (Exception, asyncio.CancelledError):
        if hass.data.get(DOMAIN) is data:
            del hass.data[DOMAIN]
        raise

    async_setup_services(hass)
    entry.async_on_unload(entry.add_update_listener(entry_update_listener))
    data['cancel_token_updater'] = async_track_time_interval(hass, update_token, timedelta(hours=1))

    # 实体完成注册后再启动网关，避免初始快照事件无人监听。
    data['gateway_task'] = hass.async_create_background_task(
        gateway.connect(devices),
        'haier-gateway'
    )

    return True


async def _refresh_oauth_token(hass: HomeAssistant, cfg: AccountConfig) -> TokenInfo | None:
    """网页授权账户只使用 ha.haier.net 的 OAuth2 端点。"""
    remaining = cfg.expires_at - int(time.time())
    if remaining > TOKEN_BUFFER_INTERVAL:
        return None

    client = HaierClient(hass, cfg.client_id, cfg.token, cfg.access_user_token, cfg.app_source)
    try:
        return await client.oauth_refresh_token(cfg.refresh_token)
    except HaierClientException as err:
        if remaining <= 0:
            raise ConfigEntryAuthFailed(
                'web-auth token expired, re-authorization required'
            ) from err

        # 提前续期没成功，现有 token 仍可用，下一轮再试。
        _LOGGER.warning('web-auth token refresh failed, keep current token (%s)', type(err).__name__)
        return None


async def _prepare_token_updater(hass: HomeAssistant, entry: ConfigEntry, data: dict):
    """首次检查 token，返回注册到定时器的回调。"""
    async def try_update_token():
        if time.time() - _TOKEN_REFRESHED_AT.get(entry.entry_id, 0) < _TOKEN_REFRESH_GUARD_SECONDS:
            return

        account = entry.data.get('account')
        cfg = AccountConfig(hass, entry)
        if cfg.app_source == APP_SOURCE_OAUTH:
            token_info = await _refresh_oauth_token(hass, cfg)
            if token_info is None:
                return
        else:
            client = HaierClient(hass, cfg.client_id, cfg.token, cfg.access_user_token, cfg.app_source)
            try:
                await client.get_user_info()
            except HaierClientException:
                pass
            else:
                if cfg.expires_at - int(time.time()) > TOKEN_BUFFER_INTERVAL:
                    return
            token_info = await client.refresh_token(cfg.refresh_token)

        # 请求完成时可能已开始卸载，或账号已被重新授权。
        if data['token_task'] is not None and data['cancel_token_updater'] is None:
            return
        if entry.data.get('account') is not account:
            return

        cfg.token = token_info.token
        cfg.refresh_token = token_info.refresh_token
        cfg.expires_at = int(time.time()) + token_info.expires_in
        # cfg.save() 可能立即触发 entry_update_listener，由重载统一重建客户端及网关。
        data['token_task'] = None
        _TOKEN_REFRESHED_AT[entry.entry_id] = int(time.time())
        cfg.save()
        _LOGGER.info('token refreshed, expires_in=%s', token_info.expires_in)

    async def task(now):
        # 注销定时器不会取消已排队或执行中的回调。
        if data['cancel_token_updater'] is None or data['token_task'] is not None:
            return
        data['token_task'] = asyncio.current_task()
        try:
            await try_update_token()
        except ConfigEntryAuthFailed:
            # 续期失败且 token 已过期：让用户重新授权，别静默空转
            _LOGGER.warning('token expired, starting re-authorization')
            entry.async_start_reauth(hass)
        except Exception as err:
            _LOGGER.warning('token update failed (%s)', type(err).__name__)
        finally:
            data['token_task'] = None

    # 手动执行一次更新
    try:
        await try_update_token()
    except ConfigEntryAuthFailed:
        _LOGGER.warning('token expired during setup, starting re-authorization')
        entry.async_start_reauth(hass)

    return task


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    if not await hass.config_entries.async_unload_platforms(entry, SUPPORTED_PLATFORMS):
        return False

    data = hass.data[DOMAIN]
    data['cancel_token_updater']()
    data['cancel_token_updater'] = None
    async_unload_services(hass)

    # 等待旧连接的 finally 及在途刷新完成，再允许重载创建新网关。
    tasks = [t for t in (data['gateway_task'], data['token_task']) if t is not None]
    for task in tasks:
        task.cancel()
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, Exception):
            _LOGGER.warning('background task failed during unload (%s)', type(result).__name__)

    if hass.data.get(DOMAIN) is data:
        del hass.data[DOMAIN]
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """删除配置时才清理刷新记录，保留重载时的节流保护。"""
    _TOKEN_REFRESHED_AT.pop(entry.entry_id, None)


async def entry_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    _LOGGER.info('reload haier integration...')
    await hass.config_entries.async_reload(entry.entry_id)

async def async_remove_config_entry_device(hass: HomeAssistant, config: ConfigEntry, device: DeviceEntry) -> bool:
    device_id = list(device.identifiers)[0][1]

    _LOGGER.info('Device [{}] removing...'.format(device_id))

    for device in hass.data[DOMAIN]['devices']:
        if device.id.lower() == device_id:
            target_device = device
            break
    else:
        _LOGGER.error('Device [{}] not found'.format(device_id))
        return False

    cfg = DeviceFilterConfig(hass, config)
    if cfg.filter_type == FILTER_TYPE_EXCLUDE:
        cfg.add_device(target_device.id)
    else:
        cfg.remove_device(target_device.id)

    cfg.save()

    _LOGGER.info('Device [{}] removed'.format(device_id))

    return True

async def async_register_entity(hass: HomeAssistant, entry: ConfigEntry, async_add_entities, platform, setup) -> None:
    entities = []
    for device in hass.data[DOMAIN]['devices']:
        if DeviceFilterConfig.is_skip(hass, entry, device.id):
            continue

        for attribute in device.attributes:
            if attribute.platform != platform:
                continue

            if EntityFilterConfig.is_skip(hass, entry, device.id, attribute.key):
                continue

            entities.append(setup(device, attribute))

    async_add_entities(entities)
