"""fnOS Collector 集成：通过 HA webhook 接收飞牛 NAS 的硬盘 + 系统信息。

关键点：实体用 SensorEntity + _attr_unique_id 创建，会进入 HA 实体注册表，
因此在 UI 里可改名 / 改图标 / 归类 / 禁用——这是 REST 推送做不到的。
集成安装时 (config_flow) 会后台验证是否真的收到采集器数据，收不到不放行。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from aiohttp import web
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType

from .const import CONF_NODE, CONF_WEBHOOK_ID, DEFAULT_NODE, DOMAIN, PLATFORMS

_LOGGER = logging.getLogger(__name__)


@dataclass
class FNOSRuntime:
    """每个 config entry 一份运行时数据，webhook 与实体共享。"""

    entry_id: str
    node: str
    disks: dict[str, dict[str, Any]] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    system: dict[str, Any] = field(default_factory=dict)
    volumes: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_update: float = 0.0
    _listeners: set[Callable[[], None]] = field(default_factory=set)
    _add_entities: Callable[[list], None] | None = None

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    def set_entity_adder(self, cb: Callable[[list], None]) -> None:
        self._add_entities = cb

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

        # --- 存储卷（动态发现新卷时补建实体）
        volumes = payload.get("volumes") or []
        if isinstance(volumes, list):
            for vol in volumes:
                if not isinstance(vol, dict):
                    continue
                name = str(vol.get("name") or "").strip()
                if not name:
                    continue
                if name not in self.volumes and entity_factory:
                    new_entities.extend(entity_factory("volume", name))
                self.volumes[name] = {
                    "total_gb": vol.get("total_gb"),
                    "used_pct": vol.get("used_pct"),
                }

        self.last_update = time.monotonic()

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

    runtime = FNOSRuntime(entry_id=entry.entry_id, node=node)
    hass.data[DOMAIN][entry.entry_id] = runtime

    # 把验证阶段缓存的首帧数据灌入，让实体一加载就有值
    pending = hass.data[DOMAIN].get("_pending", {}).pop(webhook_id, None)
    if isinstance(pending, dict):
        # 此时还没有 entity_adder，仅填数据；实体由 sensor 平台 setup 时按现有数据创建
        runtime.update(pending)

    async def handle_webhook(hass_: HomeAssistant, wh_id: str, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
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
