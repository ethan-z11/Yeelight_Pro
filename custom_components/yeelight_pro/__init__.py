import logging
import asyncio
import datetime
import json
import voluptuous as vol

from homeassistant.helpers import discovery, service
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.const import (
    CONF_HOST,
    EVENT_HOMEASSISTANT_STOP,
    SERVICE_RELOAD,
    EntityCategory,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity import Entity, DeviceInfo
from homeassistant.helpers.reload import (
    async_integration_yaml_config,
    async_reload_integration_platforms,
)
from homeassistant.components import persistent_notification
import homeassistant.helpers.device_registry as dr
import homeassistant.helpers.config_validation as cv

from .core.const import *
from .core.gateway import ProGateway
from .core.device import XDevice, GatewayDevice, WifiPanelDevice
from .core.converters.base import Converter

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = datetime.timedelta(seconds=60)

GATEWAY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): cv.string,
    },
    extra=vol.ALLOW_EXTRA,
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(CONF_GATEWAYS): vol.All(cv.ensure_list, [GATEWAY_SCHEMA]),
            },
        ),
    },
    extra=vol.ALLOW_EXTRA,
)


def init_integration_data(hass):
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(CONF_GATEWAYS, {})


async def async_setup(hass: HomeAssistant, hass_config: dict):
    init_integration_data(hass)

    gws = hass_config.get(DOMAIN, {}).get(CONF_GATEWAYS) or []
    for gwc in gws:
        host = gwc.get(CONF_HOST)
        if not host:
            continue
        gtw = await get_gateway_from_config(hass, gwc)
        gwc['gateway'] = gtw
        hass.data[DOMAIN][CONF_GATEWAYS][host] = gtw

        await asyncio.gather(
            *[
                discovery.async_load_platform(hass, domain, DOMAIN, gwc, gwc)
                for domain in SUPPORTED_DOMAINS
            ]
        )
        await gtw.start()

    ComponentServices(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    init_integration_data(hass)
    await hass.config_entries.async_forward_entry_setups(entry, SUPPORTED_DOMAINS)

    if gtw := await get_gateway_from_config(hass, entry):
        await gtw.start()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, gtw.stop)
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    unload_ok = await hass.config_entries.async_unload_platforms(entry, SUPPORTED_DOMAINS)
    if unload_ok:
        gtw = hass.data[DOMAIN][CONF_GATEWAYS].get(entry.entry_id)
        if isinstance(gtw, ProGateway):
            await gtw.stop()
            hass.data[DOMAIN][CONF_GATEWAYS].pop(entry.entry_id)

    return unload_ok


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry) -> bool:
    """Supported from Hass v2022.3"""
    return True


async def async_add_setuper(hass: HomeAssistant, config, domain, setuper):
    gtw = await get_gateway_from_config(hass, config)
    if isinstance(gtw, ProGateway):
        gtw.add_setup(domain, setuper)


async def get_gateway_from_config(hass, config, renew=False):
    if isinstance(config, ConfigEntry):
        cfg = {
            **config.data,
            **config.options,
            'hass': hass,
            'entry_id': config.entry_id,
            'config_entry': config,
        }
    else:
        cfg = {
            **config,
            'hass': hass,
            'entry_id': config.get(CONF_HOST),
        }
    if not (eid := cfg.get('entry_id')):
        _LOGGER.warning('Config invalid: %s', cfg)
        return None
    host = cfg.pop(CONF_HOST, None)
    if renew:
        return ProGateway(host, **cfg)
    gtw = hass.data[DOMAIN][CONF_GATEWAYS].get(eid)
    if not gtw:
        gtw = ProGateway(host, **cfg)
        hass.data[DOMAIN][CONF_GATEWAYS][eid] = gtw
    return gtw


async def async_reload_integration_config(hass, config):
    hass.data[DOMAIN]['config'] = config
    return config


class ComponentServices:
    def __init__(self, hass: HomeAssistant):
        self.hass = hass

        service.async_register_admin_service(
            hass, DOMAIN, SERVICE_RELOAD, self.handle_reload_config
        )

        hass.services.async_register(
            DOMAIN, 'send_command', self.async_send_command,
            schema=vol.Schema({
                vol.Required(CONF_HOST): cv.string,
                vol.Required('method'): cv.string,
                vol.Optional('params', default=None): vol.Any(dict, None),
                vol.Optional('throw', default=False): cv.boolean,
            }),
        )

        hass.services.async_register(
            DOMAIN, 'get_gateway_health', self.async_get_gateway_health,
            schema=vol.Schema({
                vol.Optional(CONF_HOST): cv.string,
            }),
        )

    async def handle_reload_config(self, call):
        config = await async_integration_yaml_config(self.hass, DOMAIN)
        if not config or DOMAIN not in config:
            return
        await async_reload_integration_config(self.hass, config.get(DOMAIN) or {})
        current_entries = self.hass.config_entries.async_entries(DOMAIN)
        reload_tasks = [
            self.hass.config_entries.async_reload(entry.entry_id)
            for entry in current_entries
        ]
        await asyncio.gather(*reload_tasks)
        await async_reload_integration_platforms(self.hass, DOMAIN, SUPPORTED_DOMAINS)

    async def async_send_command(self, call):
        dat = call.data or {}
        gip = dat.get(CONF_HOST)
        gtw = None
        for g in self.hass.data[DOMAIN][CONF_GATEWAYS].values():
            if not isinstance(gtw, ProGateway):
                continue
            if g.host == gip or not gip:
                gtw = g
                break
        if not gtw:
            _LOGGER.warning('Gateway %s not found.', gip)
            return False
        method = dat['method']
        params = dat.get('params')
        rdt = await gtw.send(method, params=params, wait_result=True)
        if dat.get('throw', True):
            persistent_notification.async_create(
                self.hass, f'{rdt}', 'Yeelight Pro command result', f'{DOMAIN}-debug',
            )
        self.hass.bus.async_fire(f'{DOMAIN}.send_command', {
            'host': gip,
            'method': method,
            'params': params,
            'result': rdt,
        })
        return rdt

    async def async_get_gateway_health(self, call):
        dat = call.data or {}
        gip = dat.get(CONF_HOST)
        result = {}
        for g in self.hass.data[DOMAIN][CONF_GATEWAYS].values():
            if not isinstance(g, ProGateway):
                continue
            if gip and g.host != gip:
                continue
            result[g.host] = g.health_snapshot()
        persistent_notification.async_create(
            self.hass, json.dumps(result, ensure_ascii=False, indent=2),
            'Yeelight Pro gateway health', f'{DOMAIN}-health',
        )
        self.hass.bus.async_fire(f'{DOMAIN}.gateway_health', result)
        return result


class XEntity(Entity):
    added = False
    _attr_should_poll = False

    def __init__(self, device: XDevice, conv: Converter, option=None):
        self.device = device
        self.hass = device.hass
        self._name = conv.attr
        self._option = (option or getattr(conv, 'option', {}))
        self._attr_name = self._option.get('name', f'{device.name} {conv.attr}'.strip())
        self._attr_unique_id = f'{device.id}-{conv.attr}'
        self.entity_id = device.entity_id(conv)
        self._attr_icon = self._option.get('icon')
        self._attr_entity_picture = self._option.get('picture')
        self._attr_device_class = self._option.get('class')
        category = self._option.get('category')
        if isinstance(category, str):
            category = EntityCategory(category)
        self._attr_entity_category = category
        self._attr_entity_registry_enabled_default = self._option.get('enabled_default', True)
        self._attr_translation_key = self._option.get('translation_key', conv.attr)
        self._attr_native_unit_of_measurement = self._option.get('unit')

        group = device.group_info
        if group:
            identifiers = {(DOMAIN, group[0])}
            device_name = group[1]
            model = group[2] or device.pid or device.type or ''
        else:
            identifiers = {(DOMAIN, device.id)}
            device_name = device.name
            model = device.pid or device.type or ''
        via_device_id = None
        if not group and not isinstance(device, (GatewayDevice, WifiPanelDevice)) and self.hass:
            gateway = device.gateway
            if gateway and gateway.device:
                via_devices = dr.async_get(self.hass).async_get_devices(
                    identifiers={(DOMAIN, gateway.device.id)}
                )
                if via_devices:
                    via_device_id = via_devices[0].id
        self._attr_device_info = DeviceInfo(
            identifiers=identifiers,
            name=device_name,
            model=str(model),
            via_device_id=via_device_id,
            sw_version=(
                str(device.firmware_version)
                if device.firmware_version is not None
                else None
            ),
            manufacturer=DEFAULT_NAME,
        )
        self._attr_extra_state_attributes = {}
        self._vars = {}
        self.subscribed_attrs = device.subscribe_attrs(conv)
        device.entities[conv.attr] = self

    async def async_added_to_hass(self):
        self.added = True
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self):
        self.added = False
        await super().async_will_remove_from_hass()

    @callback
    def async_entity_id_changed(self, old_entity_id: str):
        pass

    @property
    def available(self) -> bool:
        gateways = getattr(self.device, 'gateways', None) or []
        if not gateways:
            gateway = getattr(self.device, 'gateway', None)
            if gateway:
                gateways = [gateway]
        if not gateways:
            return True
        return any(getattr(g, 'available', True) for g in gateways)

    @callback
    def async_restore_last_state(self, state: str, attrs: dict):
        """Restore previous state."""
        self._attr_state = state

    @callback
    def async_set_state(self, data: dict):
        if self._name in data:
            self._attr_state = data[self._name]
        for k in self.subscribed_attrs:
            if k not in data:
                continue
            self._attr_extra_state_attributes[k] = data[k]
        _LOGGER.info('%s: State changed: %s', self.entity_id, data)

    async def device_send_props(self, value: dict):
        payload = self.device.encode(value)
        if not payload:
            return False
        return await self.device.set_prop(**payload)
