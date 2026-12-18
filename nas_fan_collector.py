#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞牛 NAS 状态采集器  ->  Home Assistant webhook（无需 MQTT，无需令牌）

核心特性（v0.2.1）：
  v0.2.1：待升级版本不再单独建实体，改为在 HA「系统版本」实体上做升级提示。
          采集器仍上报 system.update_version 作为提示数据源（本地读不到时可用
          UPDATE_VERSION 手动指定；与当前版本相同/为空则 HA 端不显示提示）。
  1. 只走 webhook：容器内**不再**向 HA 强制推送实体。数据 POST 到 HA 集成
     注册的 /api/webhook/<ID>，只有装了 fnos_collector 集成才会出现实体。
  2. Webhook ID 自动生成：WEBHOOK_ID 留空时自动生成随机 ID 并持久化到
     /data/webhook_id（需把 ./config 挂到 /data），日志醒目打印，直接复制到 HA 集成。
  3. 自动发现所有物理硬盘，实体 ID 绑定硬盘序列号（物理唯一），盘符漂移不错位；
     休眠盘只上报 unknown、绝不读温度（读温度会唤醒盘）。
  4. 新增系统信息采集（从只读挂载的宿主机根 /host 读取）：
       系统版本 / 待升级版本 / 系统运行状态 / CPU 占用率 / 内存占用率 /
       GPU 占用率 / 运行时长 / 负载 / 各存储池大小与占用率。
  5. 汇总实体：<node>_disks_active_count / _max_temp 供自动化直接使用。

依赖：仅 Python 标准库；smartctl 兜底读序列号/温度（镜像已装 smartmontools）。

环境变量（飞牛 Docker 的"环境变量"栏）：
  WEBHOOK_ID       HA 集成里配置的 Webhook ID；**留空=自动生成**（推荐，日志里看）
  HA_URL           HA 地址（同机 http://127.0.0.1:8123）
  NODE             节点前缀，默认 nas（要和 HA 集成里填的一致）
  DISK_EXCLUDE     排除的盘符，逗号分隔，如 nvme0n1（可选）
  SUMMARY_DISKS    参与汇总实体的盘序列号 slug，逗号分隔；留空=全部盘（可选）
  INTERVAL_STATE   状态轮询秒数（默认 1）
  INTERVAL_TEMP    温度轮询秒数（默认 10）
  INTERVAL_SYS     系统信息轮询秒数（默认 10）
  FORCE_TEMP_CMD   1=强制 smartctl 读温度（默认 0）
  UPDATE_VERSION   待升级版本号（可选）；飞牛升级检查在官方服务器，本地读不到时
                   默认 unknown，高级用户可在此手动填一个版本号
  LOG_LEVEL        日志级别（默认 INFO）

挂载要求（compose 已配好）：
  /sys:/sys:ro          硬盘 smartctl / hwmon 温度
  /:/host:ro            系统信息（CPU/内存/版本/存储池）
  ./config:/data        持久化随机 Webhook ID

本文件可被 import 做单元测试：读取/决策逻辑均为纯函数，main() 仅直接运行时执行。
"""

import glob
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

LOG = logging.getLogger("fnos_collector")

STATE_ACTIVE = {"active", "idle"}
STATE_SLEEP = {"standby", "sleep", "off"}
ACTIVE_WORDS = STATE_ACTIVE | {"running", "awake", "on", "运行中", "活动", "工作"}

VIRTUAL_PREFIX = ("loop", "ram", "dm-", "md", "sr", "fd", "zram")
PHYSICAL_PATTERNS = (r"sd[a-z]+", r"nvme[0-9]+n[0-9]+", r"vd[a-z]+", r"mmcblk[0-9]+")

# 宿主机根挂载点（compose 里 /:/host:ro）；测试时可用 HOST_ROOT 覆盖
HOST_ROOT = os.getenv("HOST_ROOT", "/host")
DATA_DIR = os.getenv("FNOS_DATA_DIR", "/data")


# ---------------------------------------------------------------- 基础工具

def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def env_float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def sanitize(text):
    """把任意字符串压成 HA entity_id 安全 slug。"""
    text = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(text)).strip("_")
    return text or "nas"


def slugify(text):
    s = re.sub(r"[^a-zA-Z0-9]+", "_", str(text)).strip("_").lower()
    return re.sub(r"_+", "_", s)


def ensure_webhook_id():
    """WEBHOOK_ID 留空时自动生成随机 ID 并持久化到 /data/webhook_id。"""
    configured = sanitize(os.getenv("WEBHOOK_ID", ""))
    if configured and configured != "nas":
        return configured, "configured"
    # 尝试读取已持久化的
    id_file = os.path.join(DATA_DIR, "webhook_id")
    try:
        if os.path.isfile(id_file):
            with open(id_file, "r", encoding="utf-8") as fh:
                saved = sanitize(fh.read().strip())
            if saved and saved != "nas":
                return saved, "persisted"
    except (OSError, IOError):
        pass
    # 生成新的随机 ID
    new_id = "fnos_" + secrets.token_hex(6)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(id_file, "w", encoding="utf-8") as fh:
            fh.write(new_id + "\n")
        src = "generated"
    except (OSError, IOError) as exc:
        LOG.warning("无法持久化 Webhook ID 到 %s（重启后会变，请改挂 ./config:/data）: %s",
                    id_file, exc)
        src = "generated_volatile"
    return new_id, src


class Config:
    def __init__(self):
        self.ha_url = os.getenv("HA_URL", "http://127.0.0.1:8123").rstrip("/")
        self.webhook_id, self.webhook_src = ensure_webhook_id()
        self.node = sanitize(os.getenv("NODE") or socket.gethostname())
        self.exclude = set(x.strip() for x in os.getenv("DISK_EXCLUDE", "").split(",") if x.strip())
        self.summary_slugs = set(sanitize(x) for x in os.getenv("SUMMARY_DISKS", "").split(",") if x.strip())
        self.interval_state = max(0.2, env_float("INTERVAL_STATE", 1.0))
        self.interval_temp = max(1.0, env_float("INTERVAL_TEMP", 10.0))
        self.interval_sys = max(2.0, env_float("INTERVAL_SYS", 10.0))
        self.force_temp_cmd = os.getenv("FORCE_TEMP_CMD", "0") == "1"
        self.update_version = os.getenv("UPDATE_VERSION", "").strip()

    def disk_entity(self, slug, kind):
        return "sensor.%s_disk_%s_%s" % (self.node, slug, kind)

    def summary_entity(self, name):
        return "sensor.%s_disks_%s" % (self.node, name)


# ---------------------------------------------------------------- 硬盘发现与读取

def discover_disks(cfg):
    try:
        names = sorted(os.listdir("/sys/block"))
    except OSError:
        return []
    found = []
    for name in names:
        if name.startswith(VIRTUAL_PREFIX) or name in cfg.exclude:
            continue
        if not any(re.fullmatch(p, name) for p in PHYSICAL_PATTERNS):
            continue
        found.append(name)
    return found


def byid_links_for(disk):
    links = []
    for link in glob.glob("/dev/disk/by-id/*"):
        base = os.path.basename(link)
        if "-part" in base:
            continue
        try:
            if os.path.basename(os.path.realpath(link)) == disk:
                links.append(link)
        except OSError:
            continue
    return sorted(links)


_WARN_CACHE = {}


def warn_once(key, message):
    if _WARN_CACHE.get(key) != message:
        _WARN_CACHE[key] = message
        LOG.warning(message)


def run_smartctl(dev, base_args, accept):
    variants = [
        ["smartctl"] + base_args + [dev],
        ["smartctl"] + base_args + ["-d", "sat", dev],
        ["smartctl"] + base_args + ["-d", "ata", dev],
    ]
    last = None
    for cmd in variants:
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=12)
        except (OSError, subprocess.SubprocessError) as exc:
            last = exc
            continue
        if accept(result):
            return result
        last = result
    return last


def smart_identity(dev):
    def ok(result):
        out = (getattr(result, "stdout", b"") or b"").lower()
        return getattr(result, "returncode", -1) == 0 and b"serial number" in out
    result = run_smartctl(dev, ["-i"], ok)
    out = (getattr(result, "stdout", b"") or b"").decode("utf-8", "ignore")
    serial = ""
    model = ""
    m = re.search(r"Serial Number:\s*(\S+)", out, re.IGNORECASE)
    if m:
        serial = m.group(1).strip()
    m = re.search(r"(?:Device Model|Model Number|Model Name|Product Name|Product|Model)\s*:\s*(.+)",
                  out, re.IGNORECASE)
    if m:
        model = m.group(1).strip()
    return serial, model


def model_from_byid(link):
    name = os.path.basename(link or "")
    for prefix in ("ata-", "nvme-", "scsi-", "usb-"):
        if name.startswith(prefix):
            core = name[len(prefix):]
            break
    else:
        return ""
    parts = [p for p in core.split("_") if p]
    if len(parts) < 2:
        return ""
    return " ".join(parts[:-1])


def serial_from_byid(link):
    name = os.path.basename(link)
    rest = name
    for prefix in ("ata-", "wwn-", "nvme-", "scsi-", "usb-"):
        if name.startswith(prefix):
            rest = name[len(prefix):]
            break
    if rest.lower().startswith("0x"):
        return rest
    parts = [p for p in rest.split("_") if p]
    for part in reversed(parts):
        if len(part) >= 6 and re.search(r"[A-Za-z0-9]", part):
            return part
    return rest or name


def build_disk_infos(cfg):
    names = discover_disks(cfg)
    infos = []
    slug_counts = {}
    for name in names:
        dev = "/dev/" + name
        links = byid_links_for(name)
        serial, model = ("", "")
        if os.path.exists(dev):
            serial, model = smart_identity(dev)
        byid = links[0] if links else ""
        if not serial and byid:
            serial = serial_from_byid(byid)
        if not model or model.lower() in ("unknown", ""):
            for link in links:
                guessed = model_from_byid(link)
                if guessed:
                    model = guessed
                    break
        stable = bool(serial)
        slug = slugify(serial) if stable else ""
        if not slug:
            slug = slugify(name)
            warn_once("unstable_" + name,
                      "[%s] 读不到序列号，实体 ID 回退为盘符（重启后可能漂移）" % name)
        base = slug
        if base in slug_counts:
            slug_counts[base] += 1
            slug = "%s_%d" % (base, slug_counts[base])
        else:
            slug_counts[base] = 1
        wwn = next((l for l in links if os.path.basename(l).startswith("wwn-")), None)
        if wwn:
            byid = wwn
        infos.append({
            "name": name, "dev": dev, "byid": byid,
            "serial": serial or "unknown", "model": model or "unknown",
            "slug": slug, "stable": stable,
        })
    return infos


def current_dev(info):
    if info["byid"] and os.path.exists(info["byid"]):
        try:
            real = os.path.basename(os.path.realpath(info["byid"]))
            if any(re.fullmatch(p, real) for p in PHYSICAL_PATTERNS):
                return "/dev/" + real
        except OSError:
            pass
    return info["dev"]


def smart_target(info):
    if info["byid"] and os.path.exists(info["byid"]):
        return info["byid"]
    return current_dev(info)


def _standby_text_state(out):
    text = (out or "").lower()
    if ("is in standby state" in text or "in sleep mode" in text
            or "is in sleep state" in text or "spun down" in text):
        return "standby"
    if ("active or idle" in text or "is in active state" in text
            or "is in idle state" in text):
        return "active"
    return None


def read_power_state(info):
    dev = current_dev(info)
    name = os.path.basename(dev)
    for path in ("/sys/block/%s/device/power_state" % name,
                 "/sys/class/block/%s/device/power_state" % name):
        try:
            with open(path, "r", encoding="ascii") as fh:
                value = fh.read().strip().lower()
            if value:
                return value if value in STATE_ACTIVE or value in STATE_SLEEP else value
        except (OSError, IOError):
            continue
    target = smart_target(info)
    if os.path.exists(target):
        variants = [
            ["smartctl", "-n", "standby", target],
            ["smartctl", "-n", "standby", "-d", "sat", target],
            ["smartctl", "-n", "standby", "-d", "ata", target],
        ]
        saw_active = False
        last_out = ""
        for cmd in variants:
            try:
                result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, timeout=12)
            except (OSError, subprocess.SubprocessError):
                continue
            out = (getattr(result, "stdout", b"") or b"").decode("utf-8", "ignore")
            last_out = out
            verdict = _standby_text_state(out)
            if verdict == "standby":
                return "standby"
            if verdict == "active":
                saw_active = True
            if getattr(result, "returncode", -1) == 2 and "standby" in out.lower():
                return "standby"
        if saw_active:
            return "active"
        warn_once("state_" + info["slug"],
                  "[%s] 未能明确判定电源状态，按 unknown 处理: %s" %
                  (info["slug"], last_out[:120].replace("\n", " ")))
    return "unknown"


def is_sleeping(state):
    return state in STATE_SLEEP


def read_temp_hwmon(info):
    disk = os.path.basename(current_dev(info))
    patterns = [
        "/sys/block/%s/device/hwmon/hwmon*/temp*_input" % disk,
        "/sys/class/hwmon/hwmon*/device/block/%s/hwmon/*/temp*_input" % disk,
        "/sys/block/%s/device/temp*_input" % disk,
        "/sys/class/nvme/%s/temp*_input" % re.sub(r"n\d+$", "", disk),
    ]
    values = []
    for pat in patterns:
        for path in glob.glob(pat):
            try:
                with open(path, "r", encoding="ascii") as fh:
                    milli = int(fh.read().strip())
                if 0 < milli < 200000:
                    values.append(milli / 1000.0)
            except (OSError, IOError, ValueError):
                continue
        if values:
            break
    return round(sum(values) / len(values), 1) if values else None


def read_temp_smartctl(info):
    target = smart_target(info)
    if not os.path.exists(target):
        return None
    def has_smart(result):
        out = getattr(result, "stdout", b"") or b""
        return getattr(result, "returncode", -1) == 0 and b"temperature" in out.lower()
    result = run_smartctl(target, ["-A"], has_smart)
    out = (getattr(result, "stdout", b"") or b"").decode("utf-8", "ignore")
    for line in out.splitlines():
        if "Temperature_Celsius" not in line and "Temperature_Internal" not in line:
            continue
        parts = line.split()
        for idx, tok in enumerate(parts):
            if tok.startswith("Temperature_"):
                for candidate in reversed(parts[idx + 1:]):
                    match = re.match(r"^(\d+(?:\.\d+)?)$", candidate.strip("()"))
                    if match:
                        return float(match.group(1))
                return None
    return None


def read_temperature(info, force_cmd=False):
    if not force_cmd:
        value = read_temp_hwmon(info)
        if value is not None:
            return value
    return read_temp_smartctl(info)


# ---------------------------------------------------------------- 系统信息采集

def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read().strip()
    except (OSError, IOError):
        return ""


def read_os_version():
    """系统版本号：优先 fnOS 版本文件，再 os-release。"""
    for rel in ("etc/fnos-release", "etc/fnos_version", "etc/version"):
        txt = _read_text(os.path.join(HOST_ROOT, rel))
        if txt:
            # 取第一行、去掉 VERSION= 之类前缀
            first = txt.splitlines()[0].strip()
            first = re.sub(r"^(VERSION|version|VERSION_ID)\s*=\s*", "", first).strip('"\'')
            return first[:80]
    txt = _read_text(os.path.join(HOST_ROOT, "etc/os-release"))
    m = re.search(r'^PRETTY_NAME\s*=\s*"([^"]+)"', txt, re.MULTILINE)
    if m:
        return m.group(1)[:80]
    return "unknown"


def read_update_version(cfg):
    """待升级版本号：本地无可靠接口（飞牛走官方 OTA 服务器）。
    先试几个可能的本地缓存文件，再允许环境变量 UPDATE_VERSION 覆盖，否则 unknown。"""
    if cfg.update_version:
        return cfg.update_version
    for rel in ("var/lib/fnos/upgrade_version", "etc/fnos-upgrade-version",
                "tmp/fnos_update_version"):
        txt = _read_text(os.path.join(HOST_ROOT, rel))
        if txt:
            return txt.splitlines()[0].strip()[:80]
    return "unknown"


class CPUSampler:
    """两次采样 /proc/stat 计算 CPU 占用率。"""

    def __init__(self):
        self.prev = None

    @staticmethod
    def _snapshot():
        txt = _read_text(os.path.join(HOST_ROOT, "proc/stat"))
        for line in txt.splitlines():
            if line.startswith("cpu "):
                vals = [float(x) for x in line.split()[1:]]
                total = sum(vals)
                idle = (vals[3] + vals[4]) if len(vals) > 4 else vals[3]
                return total, idle
        return None

    def usage(self):
        cur = self._snapshot()
        if cur is None:
            return None
        if self.prev is None:
            self.prev = cur
            return None
        d_total = cur[0] - self.prev[0]
        d_idle = cur[1] - self.prev[1]
        self.prev = cur
        if d_total <= 0:
            return None
        return round(max(0.0, min(100.0, (1 - d_idle / d_total) * 100)), 1)


def read_mem_usage():
    txt = _read_text(os.path.join(HOST_ROOT, "proc/meminfo"))
    info = {}
    for line in txt.splitlines():
        m = re.match(r"^(\w+):\s+(\d+)", line)
        if m:
            info[m.group(1)] = int(m.group(2))
    total = info.get("MemTotal", 0)
    if not total:
        return None
    avail = info.get("MemAvailable")
    if avail is None:
        avail = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
    used = max(0, total - avail)
    return round(used / total * 100, 1)


def read_gpu_usage():
    """GPU 占用率：AMD drm gpu_busy_percent；NVIDIA/无独显读不到返回 None。"""
    vals = []
    for path in glob.glob("/sys/class/drm/card*/device/gpu_busy_percent"):
        try:
            with open(path, "r", encoding="ascii") as fh:
                v = int(fh.read().strip())
            if 0 <= v <= 100:
                vals.append(v)
        except (OSError, IOError, ValueError):
            continue
    return round(sum(vals) / len(vals), 1) if vals else None


def read_uptime_hours():
    txt = _read_text(os.path.join(HOST_ROOT, "proc/uptime"))
    try:
        return round(float(txt.split()[0]) / 3600, 2)
    except (ValueError, IndexError):
        return None


def read_loadavg():
    txt = _read_text(os.path.join(HOST_ROOT, "proc/loadavg"))
    parts = txt.split()
    return " ".join(parts[:3]) if len(parts) >= 3 else "unknown"


def read_volumes():
    """存储池大小与占用率：遍历 /vol* 及从 mounts 解析 btrfs/zfs 池。"""
    results = {}
    # 1) 常见飞牛存储池挂载点 /vol1 /vol2 ...
    for path in sorted(glob.glob(os.path.join(HOST_ROOT, "vol[0-9]*"))):
        if not os.path.isdir(path):
            continue
        try:
            st = os.statvfs(path)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0:
                continue
            name = os.path.basename(path)
            results[name] = {
                "name": name,
                "total_gb": round(total / (1024 ** 3), 1),
                "used_pct": round((total - free) / total * 100, 1),
            }
        except OSError:
            continue
    # 2) 从 mounts 补充（有些系统存储池不在 /vol*）
    if not results:
        mounts = _read_text(os.path.join(HOST_ROOT, "proc/mounts"))
        for line in mounts.splitlines():
            parts = line.split()
            if len(parts) < 2 or parts[1] == "/":
                continue
            if not (parts[2].startswith("btrfs") or parts[2].startswith("zfs")):
                continue
            path = parts[1]
            try:
                st = os.statvfs(os.path.join(HOST_ROOT, path.lstrip("/")))
            except OSError:
                continue
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0:
                continue
            name = slugify(os.path.basename(path)) or "storage"
            results.setdefault(name, {
                "name": name,
                "total_gb": round(total / (1024 ** 3), 1),
                "used_pct": round((total - free) / total * 100, 1),
            })
    return list(results.values())


def classify_status(cpu, mem, load1):
    """系统运行状态文本：正常 / 繁忙 / 高负载。"""
    vals = [v for v in (cpu, mem) if isinstance(v, (int, float))]
    try:
        l1 = float(load1)
    except (TypeError, ValueError):
        l1 = 0.0
    peak = max(vals) if vals else 0
    if peak >= 90 or l1 >= 8:
        return "高负载"
    if peak >= 70 or l1 >= 4:
        return "繁忙"
    return "正常"


class SystemSampler:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cpu = CPUSampler()

    def sample(self):
        cpu = self.cpu.usage()
        mem = read_mem_usage()
        gpu = read_gpu_usage()
        uptime = read_uptime_hours()
        load = read_loadavg()
        load1 = load.split()[0] if load and load != "unknown" else "0"
        version = read_os_version()
        update = read_update_version(self.cfg)
        system = {
            "version": version,
            "update_version": update,
            "status": classify_status(cpu, mem, load1),
            "cpu_usage": cpu,
            "mem_usage": mem,
            "gpu_usage": gpu,
            "uptime_hours": uptime,
            "load_avg": load,
        }
        volumes = read_volumes()
        return system, volumes


# ---------------------------------------------------------------- Webhook 客户端

class HAWebhookClient:
    """把逐实体数据 + 系统信息累积成快照，flush() 一次性 POST 到 HA webhook。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.node = cfg.node
        self.url = cfg.ha_url + "/api/webhook/" + cfg.webhook_id
        self.disks = {}
        self.summary = {}
        self.system = {}
        self.volumes = []
        self._dirty = False
        self.timeout = 5
        self._disk_prefix = "sensor.%s_disk_" % cfg.node
        self._sum_prefix = "sensor.%s_disks_" % cfg.node

    def publish(self, entity_id, value, attributes=None):
        attrs = attributes or {}
        if entity_id.startswith(self._disk_prefix):
            core = entity_id[len(self._disk_prefix):]
            slug, sep, kind = core.rpartition("_")
            if not sep or not slug:
                return True
            disk = self.disks.setdefault(slug, {
                "slug": slug, "serial": "", "model": "", "dev": "",
                "state": "unknown", "temp": None,
            })
            if kind == "state":
                disk["state"] = value
            elif kind == "temp":
                disk["temp"] = value
            disk["serial"] = attrs.get("serial_number", disk["serial"])
            disk["model"] = attrs.get("device_model", disk["model"])
            disk["dev"] = attrs.get("disk_dev", disk["dev"])
            self._dirty = True
        elif entity_id.startswith(self._sum_prefix):
            key = entity_id[len(self._sum_prefix):]
            if key in ("active_count", "max_temp"):
                self.summary[key] = value
                self._dirty = True
        return True

    def set_system(self, system, volumes):
        self.system = dict(system)
        self.volumes = list(volumes)
        self._dirty = True

    def flush(self):
        if not self._dirty:
            return True
        payload = {
            "node": self.node,
            "disks": list(self.disks.values()),
            "summary": dict(self.summary),
            "system": dict(self.system),
            "volumes": list(self.volumes),
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
            self._dirty = False
            return True
        except urllib.error.HTTPError as exc:
            exc.read()
            if exc.code == 404:
                warn_once("wh_404", "HA webhook 未找到(404)：请确认集成里的 Webhook ID 与容器的一致")
            else:
                LOG.warning("HA webhook 失败: HTTP %s", exc.code)
        except (urllib.error.URLError, OSError) as exc:
            warn_once("wh_unreach", "HA 不可达(webhook): %s" % exc)
        return False

    def check(self):
        req = urllib.request.Request(self.cfg.ha_url + "/", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
            return True
        except Exception as exc:
            LOG.error("HA 连接校验失败（检查 HA_URL）: %s", exc)
            return False


# ---------------------------------------------------------------- 采集主逻辑

class Collector:
    def __init__(self, cfg, client, infos):
        self.cfg = cfg
        self.client = client
        self.infos = infos
        self.last_state = {}
        self.last_temp = {}
        self.last_forced = 0.0
        self.last_summary = {}
        if cfg.summary_slugs:
            self.summary_infos = [i for i in infos if i["slug"] in cfg.summary_slugs]
            if not self.summary_infos:
                LOG.warning("SUMMARY_DISKS 未匹配任何盘，汇总回退为全部盘")
                self.summary_infos = infos
        else:
            self.summary_infos = infos

    def _fmt(self, info):
        return "%s(%s)" % (info["slug"], os.path.basename(info["dev"]))

    def _attrs(self, info, kind):
        model = info["model"]
        model_ok = model and model.lower() != "unknown"
        ident = ("%s / %s" % (model[:24], info["serial"])) if model_ok else info["serial"]
        label = "%s [%s]" % (ident, os.path.basename(current_dev(info)))
        return {
            "friendly_name": "硬盘 %s %s" % (label, "状态" if kind == "state" else "温度"),
            "serial_number": info["serial"],
            "device_model": model if model_ok else "",
            "disk_dev": os.path.basename(current_dev(info)),
            "by_id": info["byid"] or "无",
            "id_binding": "serial" if info["stable"] else "device(unstable)",
        }

    def _publish_disk(self, info, kind, value):
        return self.client.publish(
            self.cfg.disk_entity(info["slug"], kind), value, self._attrs(info, kind))

    def _publish_summary(self, force=False):
        states = [self.last_state.get(i["slug"], "unknown") for i in self.summary_infos]
        active = sum(1 for s in states if s in ACTIVE_WORDS)
        temps = []
        for i in self.summary_infos:
            slug = i["slug"]
            if self.last_state.get(slug) in ACTIVE_WORDS and isinstance(self.last_temp.get(slug), (int, float)):
                temps.append(self.last_temp[slug])
        max_temp = max(temps) if temps else "unknown"
        for name, value in (("active_count", active), ("max_temp", max_temp)):
            if force or self.last_summary.get(name) != value:
                self.client.publish(self.cfg.summary_entity(name), value, {})
                self.last_summary[name] = value

    def announce(self):
        for info in self.infos:
            slug = info["slug"]
            self._publish_disk(info, "temp", self.last_temp.get(slug, "unknown"))
            self._publish_disk(info, "state", self.last_state.get(slug, "unknown"))
        self._publish_summary(force=True)

    def poll_states(self):
        now = time.time()
        force = now - self.last_forced >= 30
        for info in self.infos:
            slug = info["slug"]
            state = read_power_state(info)
            prev = self.last_state.get(slug)
            if state != prev or force:
                self._publish_disk(info, "state", state)
                self.last_state[slug] = state
                LOG.info("[%s] 状态 %s -> %s", self._fmt(info), prev, state)
            if is_sleeping(state) and self.last_temp.get(slug) != "unknown":
                self._publish_disk(info, "temp", "unknown")
                self.last_temp[slug] = "unknown"
                LOG.info("[%s] 已休眠，温度置 unknown（不唤醒硬盘）", self._fmt(info))
        if force:
            self.last_forced = now
        self._publish_summary(force)

    def poll_temps(self):
        for info in self.infos:
            slug = info["slug"]
            state = self.last_state.get(slug)
            if state is None:
                state = read_power_state(info)
                self.last_state[slug] = state
            if is_sleeping(state) or state == "unknown":
                continue
            value = read_temperature(info, self.cfg.force_temp_cmd)
            payload = "unknown" if value is None else str(value)
            if payload != self.last_temp.get(slug):
                self._publish_disk(info, "temp", payload)
                self.last_temp[slug] = payload
                LOG.info("[%s] 温度 -> %s°C", self._fmt(info), payload)
        self._publish_summary()


# ---------------------------------------------------------------- main

def main(argv=None):
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    LOG.info("===== fnos_collector v0.2.1 系统信息版 启动（看到这行才是新镜像）=====")
    cfg = Config()

    # 醒目打印 Webhook ID —— 用户复制到 HA 集成的就是它
    src_desc = {
        "configured": "（环境变量指定）",
        "persisted": "（读取已保存）",
        "generated": "（自动生成，已保存到 /data/webhook_id）",
        "generated_volatile": "（自动生成，未持久化）",
    }.get(cfg.webhook_src, "")
    LOG.info("")
    LOG.info("★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★")
    LOG.info("★  你的 Webhook ID：%s  %s", cfg.webhook_id, src_desc)
    LOG.info("★  请复制到 HA：设置→设备与服务→添加集成→fnOS 监控→填这个 ID")
    LOG.info("★  Webhook 地址：%s/api/webhook/%s", cfg.ha_url, cfg.webhook_id)
    LOG.info("★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★★")
    LOG.info("")

    infos = build_disk_infos(cfg)
    if not infos:
        LOG.error("未发现任何物理硬盘（检查 /sys 挂载是否为 /sys:/sys:ro）")
        return 4
    LOG.info("自动发现 %d 块物理硬盘；实体 ID 按序列号生成，盘符漂移不会改变指向：", len(infos))
    for i, info in enumerate(infos, 1):
        tag = "序列号绑定" if info["stable"] else "盘符回退(不稳定)"
        LOG.info("  [%d] %s -> sensor.%s_disk_%s_* (型号 %s, %s)",
                 i, os.path.basename(info["dev"]), cfg.node, info["slug"], info["model"], tag)
    LOG.info("系统信息将从 %s 读取（需挂载 /:/host:ro）", HOST_ROOT)
    LOG.info("HA=%s 节点=%s 状态周期=%.1fs 温度周期=%.1fs 系统周期=%.1fs 推送=webhook",
             cfg.ha_url, cfg.node, cfg.interval_state, cfg.interval_temp, cfg.interval_sys)

    client = HAWebhookClient(cfg)
    if not client.check():
        LOG.error("HA 连接校验失败，退出（检查 HA_URL=%s）", cfg.ha_url)
        return 3

    collector = Collector(cfg, client, infos)
    sampler = SystemSampler(cfg)
    collector.announce()
    system, volumes = sampler.sample()
    client.set_system(system, volumes)
    client.flush()
    LOG.info("已推送 %d 个硬盘传感器 + 系统信息(版本 %s / CPU %s%% / 内存 %s%% / %d 个存储池)",
             len(infos) * 2 + 2, system.get("version"),
             system.get("cpu_usage"), system.get("mem_usage"), len(volumes))
    LOG.info("注意：只有 HA 安装了 fnos_collector 集成且 ID 一致时，实体才会出现。")

    stop = {"flag": False}

    def handle_signal(signum, frame):
        LOG.info("收到信号 %s，退出", signum)
        stop["flag"] = True

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    next_state = time.time()
    next_temp = time.time()
    next_sys = time.time()
    try:
        while not stop["flag"]:
            now = time.time()
            dirty = False
            if now >= next_state:
                collector.poll_states()
                next_state = now + cfg.interval_state
                dirty = True
            if now >= next_temp:
                collector.poll_temps()
                next_temp = now + cfg.interval_temp
                dirty = True
            if now >= next_sys:
                system, volumes = sampler.sample()
                client.set_system(system, volumes)
                LOG.info("系统：版本 %s / 待升级 %s / 状态 %s / CPU %s%% / 内存 %s%% / GPU %s%% / 存储池 %d",
                         system.get("version"), system.get("update_version"), system.get("status"),
                         system.get("cpu_usage"), system.get("mem_usage"),
                         system.get("gpu_usage"), len(volumes))
                next_sys = now + cfg.interval_sys
                dirty = True
            if dirty:
                client.flush()
            time.sleep(0.1)
    finally:
        LOG.info("采集器已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
