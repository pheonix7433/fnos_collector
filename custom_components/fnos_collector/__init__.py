"""fnOS Collector 集成：通过 HA webhook 接收飞牛 NAS 的硬盘 + 系统信息。

关键点：实体用 SensorEntity + _attr_unique_id 创建，会进入 HA 实体注册表，
因此在 UI 里可改名 / 改图标 / 归类 / 禁用——这是 REST 推送做不到的。
集成安装时 (config_flow) 会后台验证是否真的收到采集器数据，收不到不放行。

v0.2.4 新增：
  - webhook 请求签名校验（HMAC-SHA256 + 时间戳窗口 + nonce 去重，防重放/防伪造）；
  - 离线检测：超过 OFFLINE_SECONDS 秒没收到数据，所有实体置为 unavailable，
    恢复推送后自动回到正常状态（由定时巡检触发刷新）。
v0.2.5 变化：
  - 实体按类别归入多个设备（fnOS NAS / 网络 / 存储 / 硬盘），去掉数字名前缀；
  - 新增「内存大小」实体；CPU 口径修正为不含 iowait（由采集器端计算）。
v0.2.6 变化：
  - 新增「CPU 温度」实体；总上下行流量改为固定创建（不再依赖首帧时序）；
  - 系统版本实体名改回「系统版本」，fnOS 前缀加到状态值前；内存占用率附另一口径属性。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable

from aiohttp import web
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .auth import ReplayCache, verify_request
from .const import (
    CONF_NODE,
    CONF_SECRET,
    CONF_WEBHOOK_ID,
    DEFAULT_NODE,
    DOMAIN,
    OFFLINE_SECONDS,
    PLATFORMS,
)

_LOGGER = logging.getLogger(__name__)

# 签名校验失败原因 -> 日志里的中文说明
_AUTH_REASON_TEXT = {
    "unsigned": "旧版采集器未带签名头，请把采集器镜像升级到 v0.2.4 及以上",
    "bad_timestamp": "时间戳格式不对",
    "expired": "时间戳超出允许窗口（两台设备时间不同步？）",
    "bad_signature": "签名不匹配（两边 Webhook ID / 签名密钥不一致）",
    "replay": "nonce 重复（疑似重放请求）",
}


@dataclass
class FNOSRuntime:
    """每个 config entry 一份运行时数据，webhook 与实体共享。"""

    entry_id: str
    node: str
    secret: str = ""
    disks: dict[str, dict[str, Any]] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    system: dict[str, Any] = field(default_factory=dict)
    volumes: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_update: float = 0.0
    hass: Any = None
    # 在线状态（由 update / refresh_online_state 维护）
    online: bool = False
    replay_cache: ReplayCache = field(default_factory=ReplayCache)
    _listeners: set[Callable[[], None]] = field(default_factory=set)
    _add_entities: Callable[[list], None] | None = None
    # 动态发现标记：避免重复创建 GPU / 网络实体
    _gpu_entity_created: bool = False
    _gpu_checked: bool = False
    _net_total_created: bool = False
    _net_ifaces: set[str] = field(default_factory=set)

    @property
    def is_online(self) -> bool:
        """采集器是否在线：OFFLINE_SECONDS 秒内收到过数据。"""
        if self.last_update <= 0:
            return False
        return (time.monotonic() - self.last_update) <= OFFLINE_SECONDS

    def refresh_online_state(self) -> bool:
        """按 last_update 重新判定在线状态；状态有变化时通知实体刷新。返回是否变化。"""
        current = self.is_online
        if current == self.online:
            return False
        self.online = current
        for cb in list(self._listeners):
            cb()
        return True

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    def set_entity_adder(self, cb: Callable[[list], None]) -> None:
        self._add_entities = cb

    def _remove_entity_if_exists(self, unique_id: str) -> None:
        """按 unique_id 把遗留实体从注册表移除（不存在则忽略）。"""
        if self.hass is None:
            return
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(self.hass)
        entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, unique_id)
        if entity_id:
            ent_reg.async_remove(entity_id)

    def discover_entity_extras(self, entity_factory) -> list:
        """按数据是否存在动态创建 GPU / 网络流量实体（读到才建，不建 unavailable 占位）。"""
        if not entity_factory:
            return []
        created: list = []
        system = self.system or {}

        # GPU：读到数值才建实体；确认读不到时移除 v0.2.3 遗留的旧 GPU 实体（只做一次）
        if not self._gpu_entity_created and system.get("gpu_usage") is not None:
            self._gpu_entity_created = True
            created.extend(entity_factory("gpu", None))
        if not self._gpu_checked and system.get("gpu_usage") is None:
            self._gpu_checked = True
            self._remove_entity_if_exists(f"{self.node}_sys_gpu_usage")

        # 网络流量：v0.2.6 起「总上下行」由 sensor 平台固定创建（不再依赖首帧时序），
        #   这里只负责按数据动态补建各物理网口实体。
        network = system.get("network")
        if isinstance(network, dict) and network:
            ifaces = network.get("ifaces") or {}
            if isinstance(ifaces, dict):
                for name in ifaces:
                    name = str(name)
                    if name and name not in self._net_ifaces:
                        self._net_ifaces.add(name)
                        created.extend(entity_factory("iface", name))
        return created

    def update(self, payload: dict[str, Any], entity_factory=None) -> None:
        """接收 webhook 数据：更新各表，必要时动态新增实体，再通知刷新。"""
        new_entities: list = []

        # --- 硬盘（动态发现新盘时补建实体）
        disks = payload.get("disks") or []
        if isinstance(disks, list):
            for disk in disks:
                if not isinstance(disk, dict):
                    continue
                slug = str(disk.get("slug") or "").strip()
                if not slug:
                    continue
                if slug not in self.disks and entity_factory:
                    new_entities.extend(entity_factory("disk", slug))
                self.disks[slug] = {
                    "serial": str(disk.get("serial") or ""),
                    "model": str(disk.get("model") or ""),
                    "dev": str(disk.get("dev") or ""),
                    "state": str(disk.get("state") or "unknown"),
                    "temp": disk.get("temp"),
                }

        # --- 汇总
        summary = payload.get("summary") or {}
        if isinstance(summary, dict):
            self.summary = dict(summary)

        # --- 系统信息（固定实体，首次到达时补建）
        system = payload.get("system") or {}
        if isinstance(system, dict) and system:
            first = not self.system
            self.system = dict(system)
            if first and entity_factory:
                new_entities.extend(entity_factory("system", None))
            if entity_factory:
                new_entities.extend(self.discover_entity_extras(entity_factory))

        # --- 存储卷（动态发现新卷时补建实体）
        volumes = payload.get("volumes") or []
        if isinstance(volumes, list):
            for vol in volumes:
                if not isinstance(vol, dict):
                    continue
                name = str(vol.get("name") or "").strip()
                if not name:
                    continue
                # v0.2.7：vol00/01/02 是飞牛系统保留卷，不作为用户存储实体。
                # 即使采集器是旧镜像仍在推送，也在 HA 端拦截不建实体。
                if name in ("vol00", "vol01", "vol02"):
                    continue
                if name not in self.volumes and entity_factory:
                    new_entities.extend(entity_factory("volume", name))
                self.volumes[name] = {
                    "total_gb": vol.get("total_gb"),
                    "used_pct": vol.get("used_pct"),
                }

        self.last_update = time.monotonic()
        self.online = True

        if new_entities and self._add_entities:
            self._add_entities(new_entities)
        for cb in list(self._listeners):
            cb()


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    node = entry.data.get(CONF_NODE, DEFAULT_NODE) or DEFAULT_NODE
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    secret = str(entry.data.get(CONF_SECRET) or "").strip() or webhook_id

    runtime = FNOSRuntime(entry_id=entry.entry_id, node=node, secret=secret, hass=hass)
    hass.data[DOMAIN][entry.entry_id] = runtime

    # 把验证阶段缓存的首帧数据灌入，让实体一加载就有值
    pending = hass.data[DOMAIN].get("_pending", {}).pop(webhook_id, None)
    if isinstance(pending, dict):
        # 此时还没有 entity_adder，仅填数据；实体由 sensor 平台 setup 时按现有数据创建
        runtime.update(pending)

    async def handle_webhook(hass_: HomeAssistant, wh_id: str, request: web.Request) -> web.Response:
        body = await request.read()
        ok, reason = verify_request(request.headers, body, runtime.secret, runtime.replay_cache)
        if not ok:
            _LOGGER.warning("拒绝 webhook 请求（%s）：%s",
                            reason, _AUTH_REASON_TEXT.get(reason, "校验失败"))
            return web.Response(status=401, text="rejected: " + reason)
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return web.Response(status=400, text="invalid json")
        if not isinstance(payload, dict):
            return web.Response(status=400, text="invalid payload")
        from .sensor import new_entities_factory

        runtime.update(payload, new_entities_factory(runtime))
        return web.json_response(
            {"ok": True, "node": runtime.node,
             "disks": len(runtime.disks), "volumes": len(runtime.volumes)}
        )

    from homeassistant.components import webhook

    webhook.async_register(hass, DOMAIN, "fnOS Collector", webhook_id, handle_webhook)
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))
    hass.data[DOMAIN].setdefault("_webhooks", {})[webhook_id] = entry.entry_id

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # 离线巡检：采集器停止推送超过 OFFLINE_SECONDS 秒后把实体刷成 unavailable，
    # 恢复推送后 update() 会重新置为在线并通知刷新。
    def _offline_watchdog(now) -> None:
        if runtime.refresh_online_state():
            if runtime.online:
                _LOGGER.info("fnOS 采集器恢复在线（节点 %s）", runtime.node)
            else:
                _LOGGER.warning("fnOS 采集器超过 %d 秒没有推送数据（节点 %s），实体已置为 unavailable",
                                OFFLINE_SECONDS, runtime.node)

    entry.async_on_unload(
        async_track_time_interval(hass, _offline_watchdog, timedelta(seconds=5))
    )

    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        wh = entry.data.get(CONF_WEBHOOK_ID)
        if wh:
            hass.data[DOMAIN].get("_webhooks", {}).pop(wh, None)
    return unloaded
