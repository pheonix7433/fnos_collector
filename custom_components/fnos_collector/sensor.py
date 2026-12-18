"""fnOS Collector sensor 平台。

实体分三类：
  1) 每块物理硬盘：state / temp 两个实体，unique_id 绑定 (节点, 序列号 slug)
  2) 系统信息：固定实体（系统版本/采集器版本/运行状态/CPU/内存/GPU/运行时长/负载）
  3) 每个存储池：大小(GB) + 占用率(%) 两个动态实体
所有实体都有 _attr_unique_id，进 HA 实体注册表，UI 可改名/归类/禁用。

v0.2.1 变化：
  - 版本号显示到集成：设备信息 sw_version + 「采集器版本」实体。
  - 移除「待升级版本」独立实体；改为在「系统版本」实体上用属性/图标/名称
    做升级提示，没有升级或已升级到最新时提示自动消失。
"""

from __future__ import annotations

from typing import Any, Callable

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FNOSRuntime
from .const import DOMAIN, INTEGRATION_VERSION_KEY, SYSTEM_KEYS, VERSION


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    runtime: FNOSRuntime = hass.data[DOMAIN][entry.entry_id]
    runtime.set_entity_adder(async_add_entities)
    factory = new_entities_factory(runtime)

    entities: list[SensorEntity] = []
    entities.extend([FNOSSummarySensor(runtime, "active_count"), FNOSSummarySensor(runtime, "max_temp")])
    entities.extend(factory("system", None))               # 系统固定实体
    for slug in list(runtime.disks):
        entities.extend(factory("disk", slug))             # 已有硬盘
    for name in list(runtime.volumes):
        entities.extend(factory("volume", name))           # 已有卷
    if entities:
        async_add_entities(entities)


def new_entities_factory(runtime: FNOSRuntime) -> Callable[[str, str | None], list[SensorEntity]]:
    """返回实体工厂：kind in {disk, system, volume}。webhook 动态发现时调用。"""
    def factory(kind: str, key: str | None) -> list[SensorEntity]:
        if kind == "disk" and key:
            return [FNOSSensor(runtime, key, "state"), FNOSSensor(runtime, key, "temp")]
        if kind == "system":
            # 固定系统实体 + 采集器版本实体（版本号显示在集成上）
            return [FNOSSystemSensor(runtime, k) for k in (*SYSTEM_KEYS, INTEGRATION_VERSION_KEY)]
        if kind == "volume" and key:
            return [FNOSVolumeSensor(runtime, key, "total_gb"), FNOSVolumeSensor(runtime, key, "used_pct")]
        return []
    return factory


def _device_info(runtime: FNOSRuntime) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, runtime.entry_id)},
        name=f"fnos_collector {VERSION}",
        manufacturer="fnOS Collector",
        model="NAS Monitor",
        sw_version=VERSION,  # 版本号显示在集成「设备信息」里
    )


def _to_float(value: Any):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    if text in ("", "unknown", "none", "unavailable", "null"):
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


class _RefreshEntity(SensorEntity):
    """公共基类：监听 runtime 更新刷新状态。"""

    _attr_should_poll = False
    _attr_has_entity_name = True

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._runtime.add_listener(self._handle_update))  # type: ignore[attr-defined]

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


# ------------------------------------------------------------------ 硬盘

class FNOSSensor(_RefreshEntity):
    """单块硬盘的状态 / 温度实体。"""

    def __init__(self, runtime: FNOSRuntime, slug: str, kind: str) -> None:
        self._runtime = runtime
        self._slug = slug
        self._kind = kind  # state | temp
        suffix = "状态" if kind == "state" else "温度"
        self._attr_unique_id = f"{runtime.node}_{slug}_{kind}"
        self._attr_name = f"{slug} {suffix}"
        self._attr_device_info = _device_info(runtime)
        self._attr_icon = "mdi:harddisk" if kind == "state" else "mdi:thermometer"
        if kind == "temp":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = "°C"
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        data = self._runtime.disks.get(self._slug, {})
        if self._kind == "temp":
            return _to_float(data.get("temp"))
        state = data.get("state", "unknown")
        return None if str(state).lower() in ("unknown", "none", "") else state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self._runtime.disks.get(self._slug, {})
        return {
            "serial_number": data.get("serial", ""),
            "device_model": data.get("model", ""),
            "disk_dev": data.get("dev", ""),
            "id_binding": "serial",
        }


# ------------------------------------------------------------------ 系统信息

# key -> (中文名, 图标, 单位, 是否数值)
_SYSTEM_META = {
    "version":            ("系统版本",   "mdi:information-outline", None, False),
    "collector_version":  ("采集器版本", "mdi:tag-text",            None, False),
    "status":             ("运行状态",   "mdi:server",              None, False),
    "cpu_usage":          ("CPU 占用率", "mdi:cpu-64-bit",          "%",   True),
    "mem_usage":          ("内存占用率", "mdi:memory",              "%",   True),
    "gpu_usage":          ("GPU 占用率", "mdi:expansion-card",      "%",   True),
    "uptime_hours":       ("运行时长",   "mdi:clock-outline",       "h",   True),
    "load_avg":           ("系统负载",   "mdi:chart-line",          None,  False),
}


def _is_missing(value: Any) -> bool:
    return value is None or str(value).strip().lower() in ("", "unknown", "none", "null", "unavailable")


class FNOSSystemSensor(_RefreshEntity):
    """系统信息固定实体。"""

    def __init__(self, runtime: FNOSRuntime, key: str) -> None:
        self._runtime = runtime
        self._key = key
        name, icon, unit, numeric = _SYSTEM_META.get(key, (key, "mdi:gauge", None, False))
        self._numeric = numeric
        self._base_name = name
        self._base_icon = icon
        self._attr_unique_id = f"{runtime.node}_sys_{key}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = _device_info(runtime)
        if unit:
            self._attr_native_unit_of_measurement = unit
        if key in ("cpu_usage", "mem_usage", "gpu_usage", "uptime_hours"):
            self._attr_state_class = SensorStateClass.MEASUREMENT

    # ---- 升级提示：仅「系统版本」实体有；无升级/已升级则完全不显示 ----
    def _upgrade_info(self) -> tuple[bool, str, str]:
        """返回 (是否有可用升级, 最新版本, 当前版本)。

        判定：待升级版本有效、且不等于当前版本才算有升级；
        待升级读不到(unknown/空)、或已升级到最新(两者相等)则无提示。
        """
        if self._key != "version":
            return False, "", ""
        current = str(self._runtime.system.get("version") or "").strip()
        latest = str(self._runtime.system.get("update_version") or "").strip()
        if _is_missing(latest) or _is_missing(current):
            return False, latest, current
        if latest.lower() == current.lower():
            return False, latest, current
        return True, latest, current

    @property
    def name(self) -> str:
        available, latest, _ = self._upgrade_info()
        if available:
            return f"{self._base_name} · 可升级 {latest}"
        return self._base_name

    @property
    def icon(self) -> str:
        available, _, _ = self._upgrade_info()
        if available:
            return "mdi:update"
        return self._base_icon

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        available, latest, current = self._upgrade_info()
        if not available:
            return {"update_available": False}
        return {
            "update_available": True,
            "latest_version": latest,
            "current_version": current,
            "upgrade_hint": f"🆕 发现新版本 {latest}（当前 {current}），建议升级",
        }

    @property
    def native_value(self):
        if self._key == INTEGRATION_VERSION_KEY:
            return VERSION
        value = self._runtime.system.get(self._key)
        if self._numeric:
            return _to_float(value)
        if _is_missing(value):
            return None
        return str(value)


# ------------------------------------------------------------------ 汇总

class FNOSSummarySensor(_RefreshEntity):
    """汇总实体：活跃盘数量 / 活跃盘最高温。"""

    def __init__(self, runtime: FNOSRuntime, key: str) -> None:
        self._runtime = runtime
        self._key = key
        self._attr_unique_id = f"{runtime.node}_disks_{key}"
        if key == "max_temp":
            self._attr_name = "活跃硬盘最高温"
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = "°C"
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_icon = "mdi:thermometer-high"
        else:
            self._attr_name = "活跃硬盘数量"
            self._attr_icon = "mdi:harddisk"
        self._attr_device_info = _device_info(runtime)

    @property
    def native_value(self):
        value = self._runtime.summary.get(self._key)
        if self._key == "max_temp":
            return _to_float(value)
        if value is None or str(value).strip().lower() in ("", "unknown"):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


# ------------------------------------------------------------------ 存储卷

class FNOSVolumeSensor(_RefreshEntity):
    """存储池实体：空间大小(GB) / 占用率(%)。"""

    def __init__(self, runtime: FNOSRuntime, name: str, kind: str) -> None:
        self._runtime = runtime
        self._name = name
        self._kind = kind  # total_gb | used_pct
        self._attr_unique_id = f"{runtime.node}_vol_{name}_{kind}"
        suffix = "空间大小" if kind == "total_gb" else "占用率"
        self._attr_name = f"{name} {suffix}"
        self._attr_device_info = _device_info(runtime)
        if kind == "total_gb":
            self._attr_icon = "mdi:harddisk"
            self._attr_native_unit_of_measurement = "GB"
            self._attr_device_class = SensorDeviceClass.DATA_SIZE
            self._attr_state_class = SensorStateClass.MEASUREMENT
        else:
            self._attr_icon = "mdi:chart-donut"
            self._attr_native_unit_of_measurement = "%"
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        return _to_float(self._runtime.volumes.get(self._name, {}).get(self._kind))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._runtime.volumes.get(self._name, {}))
