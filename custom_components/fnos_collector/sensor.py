"""fnOS Collector sensor 平台。

实体按类别排序（HA 设备页按实体显示名本地化排序，故用类别数字前缀）：
  1) 系统信息：系统版本(带升级提示) / 运行状态 / CPU / 内存 / GPU(读到才建) / 运行时长
  2) 网络信息：总下行 / 总上行 / 各物理网口上下行（单位 kB/s，属性带 bytes/s 与 Mbps）
  3) 空间信息：每个存储池 空间大小(GB) + 占用率(%)
  4) 硬盘信息：每块物理硬盘 状态 + 温度；汇总（活跃硬盘数量）

v0.2.4 变化：
  - 实体按类别有序命名（1 系统 → 2 网络 → 3 空间 → 4 硬盘）；
  - 删除「采集器版本」实体（版本号仍在设备信息 sw_version 里）、
    「活跃硬盘最高温」、「系统负载」；
  - GPU 占用率读不到就不建实体（不显示 unavailable）；
  - 新增系统总上下行 + 各网口上下行流量实体（归入「2 网络」分类）；
  - 升级时自动清理旧实体注册表里的废弃实体；
  - 离线检测：采集器超过 OFFLINE_SECONDS 秒无数据，所有实体返回 unavailable。
"""

from __future__ import annotations

from typing import Any, Callable

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FNOSRuntime
from .const import DOMAIN, GPU_KEY, LEGACY_UNIQUE_IDS, SYSTEM_KEYS, VERSION


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    runtime: FNOSRuntime = hass.data[DOMAIN][entry.entry_id]
    runtime.set_entity_adder(async_add_entities)
    factory = new_entities_factory(runtime)

    # 清理已废弃实体（采集器版本 / 活跃硬盘最高温 / 系统负载），GPU 读不到时也清掉旧实体
    _cleanup_legacy_entities(hass, runtime)

    entities: list[SensorEntity] = []
    entities.append(FNOSSummarySensor(runtime, "active_count"))
    entities.extend(factory("system", None))               # 系统固定实体
    entities.extend(runtime.discover_entity_extras(factory))  # GPU(读到才建) + 网络流量
    for slug in list(runtime.disks):
        entities.extend(factory("disk", slug))             # 已有硬盘
    for name in list(runtime.volumes):
        entities.extend(factory("volume", name))           # 已有卷
    if entities:
        async_add_entities(entities)


def _cleanup_legacy_entities(hass: HomeAssistant, runtime: FNOSRuntime) -> None:
    """从实体注册表移除已废弃实体（采集器版本 / 活跃硬盘最高温 / 系统负载）。

    GPU 旧实体不在这里删：等首帧数据到达后由 runtime.discover_entity_extras
    按「是否有 gpu_usage」决定，避免 HA 重启时尚未收到数据就误删 GPU 实体。
    """
    ent_reg = er.async_get(hass)
    stale = {f"{runtime.node}_{suffix}" for suffix in LEGACY_UNIQUE_IDS}
    for uid in stale:
        entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, uid)
        if entity_id:
            ent_reg.async_remove(entity_id)


def new_entities_factory(runtime: FNOSRuntime) -> Callable[[str, str | None], list[SensorEntity]]:
    """返回实体工厂：kind in {disk, system, gpu, volume, net_total, iface}。"""
    def factory(kind: str, key: str | None) -> list[SensorEntity]:
        if kind == "disk" and key:
            return [FNOSSensor(runtime, key, "state"), FNOSSensor(runtime, key, "temp")]
        if kind == "system":
            return [FNOSSystemSensor(runtime, k) for k in SYSTEM_KEYS]
        if kind == "gpu":
            return [FNOSSystemSensor(runtime, GPU_KEY)]
        if kind == "volume" and key:
            return [FNOSVolumeSensor(runtime, key, "total_gb"), FNOSVolumeSensor(runtime, key, "used_pct")]
        if kind == "net_total":
            return [FNOSNetworkSensor(runtime, "total", "", "rx"),
                    FNOSNetworkSensor(runtime, "total", "", "tx")]
        if kind == "iface" and key:
            return [FNOSNetworkSensor(runtime, "iface", key, "rx"),
                    FNOSNetworkSensor(runtime, "iface", key, "tx")]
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

    @property
    def available(self) -> bool:
        """采集器长时间无数据（离线）时统一显示 unavailable。"""
        return self._runtime.is_online


# ------------------------------------------------------------------ 硬盘（4 硬盘）

class FNOSSensor(_RefreshEntity):
    """单块硬盘的状态 / 温度实体。"""

    def __init__(self, runtime: FNOSRuntime, slug: str, kind: str) -> None:
        self._runtime = runtime
        self._slug = slug
        self._kind = kind  # state | temp
        suffix = "状态" if kind == "state" else "温度"
        self._attr_unique_id = f"{runtime.node}_{slug}_{kind}"
        self._attr_name = f"4 硬盘 · {slug} {suffix}"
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


# ------------------------------------------------------------------ 系统信息（1 系统）

# key -> (中文名, 图标, 单位, 是否数值)
_SYSTEM_META = {
    "version":       ("1 系统 · 系统版本",     "mdi:information-outline", None, False),
    "status":        ("1 系统 · 运行状态",     "mdi:server",              None, False),
    "cpu_usage":     ("1 系统 · CPU 占用率",   "mdi:cpu-64-bit",          "%",   True),
    "mem_usage":     ("1 系统 · 内存占用率",   "mdi:memory",              "%",   True),
    "gpu_usage":     ("1 系统 · GPU 占用率",   "mdi:expansion-card",      "%",   True),
    "uptime_hours":  ("1 系统 · 运行时长",     "mdi:clock-outline",       "h",   True),
}


def _is_missing(value: Any) -> bool:
    return value is None or str(value).strip().lower() in ("", "unknown", "none", "null", "unavailable")


class FNOSSystemSensor(_RefreshEntity):
    """系统信息固定实体（含 GPU，靠动态发现控制是否创建）。"""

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
        value = self._runtime.system.get(self._key)
        if self._numeric:
            return _to_float(value)
        if _is_missing(value):
            return None
        return str(value)


# ------------------------------------------------------------------ 汇总（4 硬盘）

class FNOSSummarySensor(_RefreshEntity):
    """汇总实体：活跃硬盘数量。"""

    def __init__(self, runtime: FNOSRuntime, key: str) -> None:
        self._runtime = runtime
        self._key = key
        self._attr_unique_id = f"{runtime.node}_disks_{key}"
        self._attr_name = "4 硬盘 · 活跃硬盘数量"
        self._attr_icon = "mdi:harddisk"
        self._attr_device_info = _device_info(runtime)

    @property
    def native_value(self):
        value = self._runtime.summary.get(self._key)
        if value is None or str(value).strip().lower() in ("", "unknown"):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


# ------------------------------------------------------------------ 存储卷（3 空间）

class FNOSVolumeSensor(_RefreshEntity):
    """存储池实体：空间大小(GB) / 占用率(%)。"""

    def __init__(self, runtime: FNOSRuntime, name: str, kind: str) -> None:
        self._runtime = runtime
        self._name = name
        self._kind = kind  # total_gb | used_pct
        self._attr_unique_id = f"{runtime.node}_vol_{name}_{kind}"
        suffix = "空间大小" if kind == "total_gb" else "占用率"
        self._attr_name = f"3 空间 · {name} {suffix}"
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


# ------------------------------------------------------------------ 网络流量（2 网络）

class FNOSNetworkSensor(_RefreshEntity):
    """系统总上下行 + 各网口上下行流量（kB/s）。"""

    def __init__(self, runtime: FNOSRuntime, scope: str, iface: str, direction: str) -> None:
        self._runtime = runtime
        self._scope = scope          # total | iface
        self._iface = iface
        self._dir = direction        # rx(下行) | tx(上行)
        self._attr_device_info = _device_info(runtime)
        self._attr_native_unit_of_measurement = "kB/s"
        self._attr_device_class = SensorDeviceClass.DATA_RATE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = (
            "mdi:download-network-outline" if direction == "rx" else "mdi:upload-network-outline"
        )
        dir_name = "下行" if direction == "rx" else "上行"
        if scope == "total":
            self._attr_unique_id = f"{runtime.node}_net_total_{direction}"
            self._attr_name = f"2 网络 · 总{dir_name}流量"
        else:
            self._attr_unique_id = f"{runtime.node}_net_{iface}_{direction}"
            self._attr_name = f"2 网络 · {iface} {dir_name}流量"

    def _bps(self):
        net = self._runtime.system.get("network") or {}
        if not isinstance(net, dict):
            return None
        if self._scope == "total":
            return (net.get("total") or {}).get(f"{self._dir}_bps")
        return ((net.get("ifaces") or {}).get(self._iface) or {}).get(f"{self._dir}_bps")

    @property
    def native_value(self):
        bps = self._bps()
        if bps is None:
            return None
        return round(float(bps) / 1024.0, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        bps = self._bps()
        if bps is None:
            return {}
        return {
            "bytes_per_second": bps,
            "mbps": round(float(bps) * 8 / 1_000_000, 2),
            "interface": self._iface or "all",
            "direction": "rx" if self._dir == "rx" else "tx",
        }
