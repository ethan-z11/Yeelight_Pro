import asyncio
import datetime
import logging
import random
import re
import json
from typing import Callable, Dict, Union, Optional

from .const import *
from .device import XDevice, GatewayDevice, WifiPanelDevice, BOX_PID
from .converters.base import Converter

_LOGGER = logging.getLogger(__name__)
MSG_SPLIT = b'\r\n'
RECONNECT_DELAY_MIN = 2
RECONNECT_DELAY_MAX = 60
RECONNECT_STABLE_TIME = 60
READ_TIMEOUT = 660
AVAILABILITY_GRACE = 60
NODE_ID_MASK = (1 << 56) - 1


def merge_nodes(nodes):
    merged = {}
    order = []
    for node in nodes:
        nid = node.get('id')
        if nid is None:
            order.append(node)
            continue
        cur = merged.get(nid)
        if cur is None:
            cur = dict(node)
            merged[nid] = cur
            order.append(cur)
            continue
        for key, value in node.items():
            if key == 'params':
                params = dict(cur.get('params') or {})
                params.update(value or {})
                cur['params'] = params
            elif value is not None:
                cur[key] = value
    return order


class ProGateway:
    host: str = None
    port: int = 65443
    device: "XDevice" = None

    reader: Optional[asyncio.StreamReader] = None
    writer: Optional[asyncio.StreamWriter] = None
    main_task: Optional[asyncio.Task] = None

    def __init__(self, host: str, **options):
        self.host = host
        self.pid = options.get('pid', 1)
        self.hass = options.get('hass')
        self.timeout = options.get('timeout', 5)
        self.keepalive = options.get('keepalive', 60)
        self.entry_id = options.get('entry_id')
        self.devices: Dict[str, "XDevice"] = {}
        self.groups: Dict[int, tuple] = {}
        self.node_meta: Dict[int, dict] = {}
        self.setups: Dict[str, Callable] = {}
        self.log = options.get('logger', _LOGGER)
        self._msgs: Dict[Union[int, str], asyncio.Future] = {}
        self.connected = False
        self._connect_lock = asyncio.Lock()
        self._reconnect_delay = RECONNECT_DELAY_MIN
        self._connected_at = None
        self._disconnected_at = None
        self._availability_task: Optional[asyncio.Task] = None
        self.health = {
            'reconnect_attempts': 0,
            'sent': 0,
            'received': 0,
            'ack': 0,
            'ack_timeout': 0,
            'read_timeout': 0,
            'last_error': None,
            'last_error_at': None,
            'last_message_at': None,
            'last_connected_at': None,
            'disconnected_since': None,
        }

        self.log.debug('Gateway: %s, pid: %s', host, self.pid)

    @property
    def available(self):
        if self.connected:
            return True
        if self._disconnected_at is None:
            return False
        return (self._loop_time() - self._disconnected_at) < AVAILABILITY_GRACE

    def _loop_time(self):
        if self.hass:
            return self.hass.loop.time()
        return asyncio.get_event_loop().time()

    def health_snapshot(self):
        return {
            'host': self.host,
            'connected': self.connected,
            'devices': len(self.devices),
            'reconnect_attempts': self.health['reconnect_attempts'],
            'reconnect_delay': round(self._reconnect_delay, 1),
            'sent': self.health['sent'],
            'received': self.health['received'],
            'ack': self.health['ack'],
            'ack_timeout': self.health['ack_timeout'],
            'read_timeout': self.health['read_timeout'],
            'last_error': self.health['last_error'],
            'last_error_at': self.health['last_error_at'],
            'last_message_at': self.health['last_message_at'],
            'last_connected_at': self.health['last_connected_at'],
            'disconnected_since': self.health['disconnected_since'],
        }

    def _record_error(self, exc):
        self.health['last_error'] = f'{type(exc).__name__}: {exc}'
        self.health['last_error_at'] = datetime.datetime.now().isoformat(timespec='seconds')

    def _set_connected(self, value: bool):
        if self.connected == value:
            return
        self.connected = value
        now = self._loop_time()
        if value:
            self._connected_at = now
            self._disconnected_at = None
            self.health['last_connected_at'] = datetime.datetime.now().isoformat(timespec='seconds')
            self.health['disconnected_since'] = None
            if self._availability_task:
                self._availability_task.cancel()
                self._availability_task = None
            self._notify_availability()
        else:
            self._disconnected_at = now
            self.health['disconnected_since'] = datetime.datetime.now().isoformat(timespec='seconds')
            if self._availability_task:
                self._availability_task.cancel()
            if self.main_task:
                self._availability_task = asyncio.create_task(self._availability_timeout())

    async def _availability_timeout(self):
        await asyncio.sleep(AVAILABILITY_GRACE)
        if not self.connected:
            self._notify_availability()

    def _notify_availability(self):
        for device in list(self.devices.values()):
            for entity in list(device.entities.values()):
                if not getattr(entity, 'added', False):
                    continue
                try:
                    entity.async_write_ha_state()
                except Exception:
                    pass

    def add_setup(self, domain: str, handler):
        if '.' in domain:
            _, domain = domain.rsplit('.', 1)
        self.setups[domain] = handler
        self.log.debug('Setup %s added for %s', domain, self.host)

    async def setup_entity(self, domain: str, device: "XDevice", conv: "Converter"):
        handler = self.setups.get(domain)
        if handler:
            handler(device, conv)
        else:
            self.log.warning('Setup %s not ready for %s', domain, [device, conv])

    async def add_device(self, device: "XDevice"):
        if not device.hass:
            device.hass = self.hass
        if device.id not in self.devices:
            self.devices[device.id] = device
        if self not in device.gateways:
            device.gateways.append(self)

        self.log.info('Setup device: %s', [device.unique_id, device.name, device])

        if len(device.gateways) > 1:
            return
        await device.setup_entities()

    async def start(self):
        self._msgs['ready'] = asyncio.get_event_loop().create_future()
        self.main_task = asyncio.create_task(self.run_forever())
        await self.ready()

    async def ready(self):
        if not self.writer:
            if not (fut := self._msgs.get('ready')):
                return None
            try:
                await asyncio.wait_for(fut, self.timeout)
            except asyncio.TimeoutError:
                return None

        await self.topology(wait_result=True)

    async def stop(self, *args):
        if self._availability_task:
            self._availability_task.cancel()
            self._availability_task = None
        if self.main_task and not self.main_task.cancelled():
            self.main_task.cancel()

        if self.writer:
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception:
                pass
            self.writer = None
        self.connected = False

        for device in self.devices.values():
            if self in device.gateways:
                device.gateways.remove(self)

    async def run_forever(self):
        """Main thread loop."""
        while True:
            try:
                if not await self.connect():
                    await self._backoff()
                    continue
                await self.readline()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._record_error(exc)
                self.log.error('Main loop error: %s', [type(exc), exc], exc_info=exc)
            if not self.writer:
                await self._backoff()
        self.log.debug('Stop main loop')

    async def _backoff(self):
        if (
            self._connected_at
            and (self._loop_time() - self._connected_at) >= RECONNECT_STABLE_TIME
        ):
            self._reconnect_delay = RECONNECT_DELAY_MIN
        delay = self._reconnect_delay
        self._reconnect_delay = min(delay * 2, RECONNECT_DELAY_MAX)
        wait = max(1.0, delay * random.uniform(0.8, 1.2))
        self.health['reconnect_attempts'] += 1
        self.log.warning(
            'Gateway %s reconnect in %.1fs (attempt %s, last error: %s)',
            self.host, wait, self.health['reconnect_attempts'],
            self.health['last_error'],
        )
        await asyncio.sleep(wait)

    async def connect(self):
        try:
            res = await asyncio.wait_for(self._connect(), self.timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            res = False
            self._record_error(exc)
            self.log.error('Gateway connect error: %s', [self.host, type(exc), exc])
        return res

    async def _connect(self):
        async with self._connect_lock:
            if not self.writer:
                self.log.debug('Connect gateway: %s', self.host)
                self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
                if not self.writer:
                    return False
                self._set_connected(True)
                if fut := self._msgs.get('ready'):
                    fut.set_result(True)
                    del self._msgs['ready']
                elif self.main_task:
                    asyncio.create_task(self._resync())
            return True

    async def _resync(self):
        try:
            await self.topology(wait_result=False)
            self.log.info('Gateway %s topology resync requested', self.host)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_error(exc)

    async def check_available(self):
        try:
            await asyncio.wait_for(self._connect(), self.timeout)
        except Exception as exc:
            self.log.error('Gateway connect error')
            return exc
        await self._close_writer()
        return None

    async def _close_writer(self):
        if not self.writer:
            self._set_connected(False)
            return
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass
        self.writer = None
        self.reader = None
        self._set_connected(False)

    async def readline(self):
        msg = b''
        while True:
            try:
                buf = await asyncio.wait_for(self.reader.readline(), READ_TIMEOUT)
            except asyncio.TimeoutError as exc:
                self.health['read_timeout'] += 1
                self._record_error(exc)
                self.log.warning(
                    'Gateway %s read timeout after %ss', self.host, READ_TIMEOUT,
                )
                await self._close_writer()
                return msg
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_error(exc)
                self.log.error('Readline error: %s', [type(exc), exc])
                await self._close_writer()
                return msg
            if not buf:
                self.log.warning('Gateway %s connection closed by peer', self.host)
                await self._close_writer()
                return msg
            msg += buf
            if buf[-2:] == MSG_SPLIT:
                await self.on_message(msg)
                return msg
        return msg

    def track_nodes(self, nodes):
        changed = False
        for node in nodes:
            if node.get('nt') != 2:
                continue
            try:
                nid = int(node.get('id'))
            except (TypeError, ValueError):
                continue
            meta = self.node_meta.get(nid)
            if meta is None:
                meta = {'id': nid, 'nt': 2}
                self.node_meta[nid] = meta
                changed = True
            for key in ('n', 'pid', 'pt'):
                value = node.get(key)
                if value is not None and meta.get(key) != value:
                    meta[key] = value
                    changed = True
        if changed:
            self.build_groups()

    def build_groups(self):
        buckets = {}
        for node in self.node_meta.values():
            buckets.setdefault(node['id'] & NODE_ID_MASK, []).append(node)
        groups = {}
        for base, items in buckets.items():
            if len(items) < 2:
                continue
            items.sort(key=lambda n: int(n['id']) >> 56)
            names = [n.get('n') or '' for n in items]
            name = names[0]
            if len(set(names)) > 1:
                for other in names[1:]:
                    i = 0
                    while i < min(len(name), len(other)) and name[i] == other[i]:
                        i += 1
                    name = name[:i]
                name = re.sub(r'[-\s_]*\d*$', '', name) or names[0]
            pid = items[0].get('pid')
            group_id = f'box_{self.host}_{pid}' if pid == BOX_PID else f'group_{base}'
            for node in items:
                groups[int(node['id'])] = (group_id, name, pid)
        self.groups = groups

    async def on_message(self, msg):
        dat = json.loads(msg.decode()) or {}
        cmd = dat.get('method')
        cid = cmd if cmd == 'gateway_post.topology' else dat.get('id')
        nodes = dat.get('nodes') or []
        self.health['received'] += 1
        self.health['last_message_at'] = datetime.datetime.now().isoformat(timespec='seconds')
        if ack := self._msgs.get(cid):
            self.health['ack'] += 1
            ack.set_result(dat)
        else:
            self.log.info('Gateway message: %s', [cid, dat])

        if is_topology := cmd in ['gateway_post.topology', 'device_post.topology']:
            if not self.device:
                self.device = GatewayDevice(self)
                await self.add_device(self.device)

        if not nodes and 'params' in dat:
            nodes = [dat['params']]

        if nodes:
            nodes = merge_nodes(nodes)
            self.track_nodes(nodes)

        async def process_node(node):
            if not (nid := node.get('id')):
                return
            if is_topology:
                await XDevice.from_node(self, node)
                if node.get('nt') == 6:
                    return
            if cmd in ['device_post.topology'] and not self.device:
                self.device = WifiPanelDevice(node)
                await self.add_device(self.device)
            if node.get('nt') == 6 and self.device:
                dvc = self.device
            elif not (dvc := self.devices.get(nid)):
                await XDevice.from_node(self, node)
                dvc = self.devices.get(nid)
                if not dvc:
                    if node.get('nt') == 6:
                        return
                    self.log.warning('Device not found: %s', node)
                    return
            if cmd in ['gateway_post.prop', 'device_post.prop']:
                await dvc.prop_changed(node)
            if cmd in ['gateway_post.event', 'device_post.event']:
                await dvc.event_fired(node)

        if nodes:
            await asyncio.gather(*(process_node(node) for node in nodes))

    async def send(self, method, wait_result=True, **kwargs):
        if not self.writer:
            await self.connect()
        if not self.writer:
            self._record_error(RuntimeError('Gateway not connected'))
            return None
        if method == 'gateway_get.topology':
            cid = 'gateway_post.topology'
        else:
            cid = random.randint(1_000_000_000, 2_147_483_647)
        fut = None
        if wait_result:
            fut = asyncio.get_event_loop().create_future()
            self._msgs[cid] = fut

        dat = {
            'id': cid,
            'method': method,
            **kwargs,
        }
        self.log.info('Send command: %s', dat)
        self.health['sent'] += 1
        try:
            self.writer.write(json.dumps(dat).encode() + MSG_SPLIT)
            await self.writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_error(exc)
            if fut:
                self._msgs.pop(cid, None)
            await self._close_writer()
            return None

        if not fut:
            return None
        try:
            await asyncio.wait_for(fut, self.timeout)
        except asyncio.TimeoutError as exc:
            self.health['ack_timeout'] += 1
            self._record_error(exc)
            return None
        finally:
            self._msgs.pop(cid, None)
        res = fut.result()
        return res

    async def topology(self, wait_result=False):
        cmd = 'device_get.topology' if self.pid == PID_WIFI_PANEL else 'gateway_get.topology'
        await self.send(cmd, wait_result=wait_result)

    async def get_node(self, nid=0, wait_result=True):
        cmd = 'device_get.node' if self.pid == PID_WIFI_PANEL else 'gateway_get.node'
        return await self.send(cmd, params={'id': nid}, wait_result=wait_result)

    async def get_room(self, rid=0, wait_result=True):
        return await self.send('gateway_get.room', params={'id': rid}, wait_result=wait_result)

    async def get_scene(self, rid=0, wait_result=True):
        res = await self.send('gateway_get.scene', params={'id': rid}, wait_result=wait_result)
        if res:
            res = res.get('scenes', [])
        return res
