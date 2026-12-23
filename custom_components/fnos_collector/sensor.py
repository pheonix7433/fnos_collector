"""fnOS Collector sensor 平台。

v0.2.6：CPU 温度实体（读到才显示值）；总上下行固定创建不再依赖首帧时序；
        系统版本改回实体名「系统版本」，fnOS 前缀加到状态值上。
v0.2.5：实体按类别归入多个「设备」，HA 设备页按设备分组展示，
不再用「1 系统 / 2 网络 / 3 空间 / 4 硬盘」数字名前缀排序：
  主设备 fnOS NAS：系统版本(值带 fnOS 前缀) / 运行状态 / CPU / 内存 / 内存大小 /
                   CPU 温度 / GPU(读到才建) / 运行时长
  子设备 fnOS 网络：总下行 / 总上行 / 各物理网口上下行（kB/s，属性带 bytes/s 与 Mbps）
  子设备 fnOS 存储：每个存储池 空间大小(GB) + 占用率(%)（按 st_dev 去重）
  子设备 fnOS 硬盘：每块物理硬盘 状态 + 温度；汇总（活跃硬盘数量）

所有实体的 unique_id 保持不变，升级后 entity_id 不变，不打断现有自动化。
离线检测：采集器超过 OFFLINE_SECONDS 秒无数据，所有实体返回 unavailable。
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

    # 清理已废弃实体（采集器版本 / 活跃硬盘最高温 / 系统负载）
    _cleanup_legacy_entities(hass, runtime)

    entities: list[SensorEntity] = []
    entities.append(FNOSSummarySensor(runtime, "active_count"))
    entities.extend(factory("system", None))               # 系统固定实体
    # v0.2.6：总上下行固定创建，不再依赖首帧 network 时序，杜绝「一个网络实体都没有」
    entities.extend(factory("net_total", None))
    entities.extend(runtime.discover_entity_extras(factory))  # GPU(读到才建) + 各网口流量
    for slug in list(runtime.disks):
        entities.extend(factory("disk", slug))             # 已有硬盘
    for name in list(runtime.volumes):
        entities.extend(factory("volume", name))           # 已有卷
    if entities:
        async_add_entities(entities)


def _cleanup_legacy_entities(hass: HomeAssistant, runtime: FNOSRuntime) -> None:
    """从实体注册表移除已废弃实体（采集器版本 / 活跃硬盘最高温 / 系统负载 / vol00-02 系统卷）。"""
    ent_reg = er.async_get(hass)
    stale = {f"{runtime.node}_{suffix}" for suffix in LEGACY_UNIQUE_IDS}
    # v0.2.7：彻底删除 vol00/vol01/vol02 系统卷实体（这些是飞牛系统保留卷，
    # 不是用户存储空间，无意义）。采集器已不推送，但旧实体会残留在注册表，
    # 重启 HA 也不会自动消失，这里按 unique_id 显式移除。
    for vol in ("vol00", "vol01", "vol02"):
        for kind in ("total_gb", "used_pct"):
            stale.add(f"{runtime.node}_vol_{vol}_{kind}")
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


# ------------------------------------------------------------------ 设备分组

def _main_device(runtime: FNOSRuntime) -> DeviceInfo:
    """主设备：fnOS NAS（系统实体归这里）。"""
    return DeviceInfo(
        identifiers={(DOMAIN, runtime.entry_id)},
        name="fnOS NAS",
        manufacturer="fnOS Collector",
        model="NAS Monitor",
        sw_version=VERSION,  # 版本号显示在集成「设备信息」里
    )


def _device_info(runtime: FNOSRuntime, group: str) -> DeviceInfo:
    """子设备：按类别分组，通过 via_device 挂到主设备下。"""
    if group == "system":
        return _main_device(runtime)
    labels = {
        "network": ("fnOS 网络", "mdi:network"),
        "storage": ("fnOS 存储", "mdi:database"),
        "disk": ("fnOS 硬盘", "mdi:harddisk"),
    }
    name, icon = labels.get(group, (f"fnOS {group}", "mdi:server"))
    return DeviceInfo(
        identifiers={(DOMAIN, f"{runtime.entry_id}_{group}")},
        name=name,
        manufacturer="fnOS Collector",
        model="NAS Monitor",
        sw_version=VERSION,
        via_device=(DOMAIN, runtime.entry_id),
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


# ------------------------------------------------------------------ 硬盘（fnOS 硬盘 设备）

class FNOSSensor(_RefreshEntity):
    """单块硬盘的状态 / 温度实体。"""

    def __init__(self, runtime: FNOSRuntime, slug: str, kind: str) -> None:
        self._runtime = runtime
        self._slug = slug
        self._kind = kind  # state | temp
        suffix = "状态" if kind == "state" else "温度"
        self._attr_unique_id = f"{runtime.node}_{slug}_{kind}"
        self._attr_name = f"{slug} {suffix}"
        self._attr_device_info = _device_info(runtime, "disk")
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


# ------------------------------------------------------------------ 系统信息（fnOS NAS 主设备）

# key -> (中文名, 图标, 单位, 是否数值)
_SYSTEM_META = {
    "version":       ("系统版本",         "mdi:information-outline", None, False),
    "status":        ("运行状态",         "mdi:server",              None, False),
    "cpu_usage":     ("CPU 占用率",       "mdi:cpu-64-bit",          "%",   True),
    "mem_usage":     ("内存占用率",       "mdi:memory",              "%",   True),
    "mem_total_gb":  ("内存大小",         "mdi:memory",              "GB",  True),
    "cpu_temp":      ("CPU 温度",         "mdi:thermometer",         "°C",  True),
    "gpu_usage":     ("GPU 占用率",       "mdi:expansion-card",      "%",   True),
    "uptime_hours":  ("运行时长",         "mdi:clock-outline",       "h",   True),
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
        self._attr_device_info = _device_info(runtime, "system")
        if unit:
            self._attr_native_unit_of_measurement = unit
        if key in ("cpu_usage", "mem_usage", "gpu_usage", "uptime_hours", "cpu_temp"):
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if key == "mem_total_gb":
            self._attr_device_class = SensorDeviceClass.DATA_SIZE
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if key == "cpu_temp":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE

    # ---- 升级提示：仅「系统版本」实体有；无升级/已升级则完全不显示 ----
    def _upgrade_info(self) -> tuple[bool, str, str]:
        """返回 (是否有可用升级, 最新版本, 当前版本)。"""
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
        attrs: dict[str, Any] = {}
        # 系统版本：升级提示
        if self._key == "version":
            available, latest, current = self._upgrade_info()
            if available:
                attrs.update({
                    "update_available": True,
                    "latest_version": latest,
                    "current_version": current,
                    "upgrade_hint": f"🆕 发现新版本 {latest}（当前 {current}），建议升级",
                })
            else:
                attrs["update_available"] = False
        # 内存占用率：附带另一口径值，方便和飞牛面板数值对比
        if self._key == "mem_usage":
            alt = self._runtime.system.get("mem_usage_alt")
            if alt is not None:
                attrs["另一口径占用率"] = _to_float(alt)
        return attrs

    @property
    def native_value(self):
        value = self._runtime.system.get(self._key)
        if self._numeric:
            return _to_float(value)
        if _is_missing(value):
            return None
        # v0.2.6：fnOS 前缀加到「版本号」值前面，而不是实体名字上
        if self._key == "version":
            text = str(value).strip()
            if not text.lower().startswith("fnos"):
                return f"fnOS {text}"
            return text
        return str(value)


# ------------------------------------------------------------------ 汇总（fnOS 硬盘 设备）

class FNOSSummarySensor(_RefreshEntity):
    """汇总实体：活跃硬盘数量。"""

    def __init__(self, runtime: FNOSRuntime, key: str) -> None:
        self._runtime = runtime
        self._key = key
        self._attr_unique_id = f"{runtime.node}_disks_{key}"
        self._attr_name = "活跃硬盘数量"
        self._attr_icon = "mdi:harddisk"
        self._attr_device_info = _device_info(runtime, "disk")

    @property
    def native_value(self):
        value = self._runtime.summary.get(self._key)
        if value is None or str(value).strip().lower() in ("", "unknown"):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


# ------------------------------------------------------------------ 存储卷（fnOS 存储 设备）

class FNOSVolumeSensor(_RefreshEntity):
    """存储池实体：空间大小(GB) / 占用率(%)。"""

    def __init__(self, runtime: FNOSRuntime, name: str, kind: str) -> None:
        self._runtime = runtime
        self._name = name
        self._kind = kind  # total_gb | used_pct
        self._attr_unique_id = f"{runtime.node}_vol_{name}_{kind}"
        suffix = "空间大小" if kind == "total_gb" else "占用率"
        self._attr_name = f"{name} {suffix}"
        self._attr_device_info = _device_info(runtime, "storage")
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


# ------------------------------------------------------------------ 网络流量（fnOS 网络 设备）

class FNOSNetworkSensor(_RefreshEntity):
    """系统总上下行 + 各网口上下行流量（kB/s）。"""

    def __init__(self, runtime: FNOSRuntime, scope: str, iface: str, direction: str) -> None:
        self._runtime = runtime
        self._scope = scope          # total | iface
        self._iface = iface
        self._dir = direction        # rx(下行) | tx(上行)
        self._attr_device_info = _device_info(runtime, "network")
        self._attr_native_unit_of_measurement = "kB/s"
        self._attr_device_class = SensorDeviceClass.DATA_RATE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = (
            "mdi:download-network-outline" if direction == "rx" else "mdi:upload-network-outline"
        )
        dir_name = "下行" if direction == "rx" else "上行"
        if scope == "total":
            self._attr_unique_id = f"{runtime.node}_net_total_{direction}"
            self._attr_name = f"总{dir_name}流量"
        else:
            self._attr_unique_id = f"{runtime.node}_net_{iface}_{direction}"
            self._attr_name = f"{iface} {dir_name}流量"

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
        # v0.2.7：飞牛面板按 1000 进制显示 KB/s（v0.2.6 用 1024 是 KiB，数值偏小 2.4%）
        return round(float(bps) / 1000.0, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        bps = self._bps()
        attrs: dict[str, Any] = {
            "bytes_per_second": bps,
            "mbps": round(float(bps) * 8 / 1_000_000, 2) if bps is not None else None,
            "interface": self._iface or "all",
            "direction": "rx" if self._dir == "rx" else "tx",
        }
        # v0.2.7：总流量实体附带各物理网卡速率，方便和飞牛「网络」页逐口核对
        if self._scope == "total":
            net = self._runtime.system.get("network") or {}
            ifaces = net.get("ifaces") or {} if isinstance(net, dict) else {}
            attrs["per_interface"] = {
                name: {
                    "rx_bps": (v or {}).get("rx_bps"),
                    "tx_bps": (v or {}).get("tx_bps"),
                }
                for name, v in (ifaces.items() if isinstance(ifaces, dict) else [])
            }
        return attrs
