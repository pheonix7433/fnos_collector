#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞牛 NAS 状态采集器  ->  Home Assistant webhook（无需 MQTT，无需令牌）

核心特性（v0.2.7）：
  v0.2.6 实时性/温度修正：
         · CPU 去掉 3 秒滑动平均，直接返回每秒瞬时值（飞牛面板波动不再被抹平），
           数据仍是 /proc/stat 真实 jiffies 差值；CPU_MODE=all 可切含 iowait 口径；
         · 新增 CPU 温度实体（thermal_zone + hwmon，取合理最大值）；
         · 默认排除 vol00/vol01/vol02 系统卷（VOLUME_INCLUDE 可覆盖）；
         · 内存占用率附带另一口径值供 HA 端属性对比；
  v0.2.5 CPU/网络/空间修正：
         · CPU 占用率改为真正「不含 iowait」口径 1-(idle+iowait)/total
           （飞牛官方明确 CPU 使用率不含 io 等待），并改为每秒采样 + 3 秒滑动平均，
           贴近资源监控页的实时值；
         · 网络流量首帧返回 0 而非 unknown，并随状态轮询每秒刷新速率；
         · 存储池按文件系统设备号(st_dev)去重，vol00/vol01/vol02 指向同一池时
           只保留一个实体；
         · 新增「内存大小」实体（从 MemTotal 读取）；
         · 实体改由多个设备分组（系统/网络/存储/硬盘），去掉数字前缀。
  v0.2.4 安全/可靠性加固：
         · 每个 webhook 请求带 HMAC-SHA256 签名 + 时间戳 + 一次性 nonce，
           HA 集成端校验时间窗与 nonce 去重（防伪造、防重放）；
           签名密钥默认就是 Webhook ID，可用 WEBHOOK_SECRET 单独指定；
         · 推送失败改为指数退避重试（1s→2s→4s…→上限 30s），退避期间不阻塞采集循环；
         · 休眠盘电源状态判定加固：sysfs 只认明确值 + smartctl 多措辞/多 -d 变体 +
           hdparm -C 兜底，判定不出时日志打印原始输出便于排查；
         · 启动读序列号/型号优先走 sysfs（vpd_pg80 / NVMe serial），不再一启动
           就用 smartctl -i 把休眠盘唤醒。
  v0.2.4 系统信息口径：
         · 系统版本只读 fnOS 自身版本文件（多候选路径 + FNOS_VERSION 兜底），
           不再 fallback 到 os-release 的 Debian 底层版本；
         · CPU 占用率口径（v0.2.5 修正为 1-(idle+iowait)/total，见上）；
         · 内存占用率改为「应用占用」口径（total-free-buffers-cached，贴近飞牛面板）；
         · 去掉负载 load_avg；GPU 读不到就不上报（HA 端不建实体）；
         · 新增系统总上下行 + 各物理网口上下行流量。
  1. 只走 webhook：容器内**不再**向 HA 强制推送实体。数据 POST 到 HA 集成
     注册的 /api/webhook/<ID>，只有装了 fnos_collector 集成才会出现实体。
  2. Webhook ID 自动生成：WEBHOOK_ID 留空时自动生成随机 ID 并持久化到
     /data/webhook_id（需把 ./config 挂到 /data），日志醒目打印，直接复制到 HA 集成。
  3. 自动发现所有物理硬盘，实体 ID 绑定硬盘序列号（物理唯一），盘符漂移不错位；
     休眠盘只上报 standby、绝不读温度（读温度会唤醒盘）。
  4. 系统信息采集（从只读挂载的宿主机根 /host 读取）：
       fnOS 版本 / 待升级版本 / 运行状态 / CPU 占用率 / 内存占用率 /
       GPU 占用率（读不到则无） / 运行时长 / 各存储池大小与占用率 /
       系统总上下行流量 / 各网口上下行流量。
  5. 汇总实体：<node>_disks_active_count 供自动化直接使用。

依赖：仅 Python 标准库；smartctl 兜底读序列号/温度（镜像已装 smartmontools）。

环境变量（飞牛 Docker 的"环境变量"栏）：
  WEBHOOK_ID       HA 集成里配置的 Webhook ID；**留空=自动生成**（推荐，日志里看）
  WEBHOOK_SECRET   签名密钥（可选）；留空则用 Webhook ID 当密钥。
                   填了的话 HA 集成「签名密钥」一栏要填同一个值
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
  FNOS_VERSION     fnOS 版本号手动兜底（可选）；自动探测不到版本文件时在此指定，
                   如 0.9.18；指定后覆盖自动探测
  MEM_MODE         内存口径：app=应用占用(对齐飞牛面板,默认) / available=MemAvailable
  LOG_LEVEL        日志级别（默认 INFO）

挂载要求（compose 已配好）：
  /sys:/sys:ro          硬盘 smartctl / hwmon 温度
  /:/host:ro            系统信息（CPU/内存/版本/存储池）
  ./config:/data        持久化随机 Webhook ID

本文件可被 import 做单元测试：读取/决策逻辑均为纯函数，main() 仅直接运行时执行。
"""

import glob
import hashlib
import hmac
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
        self.fnos_version = os.getenv("FNOS_VERSION", "").strip()
        self.mem_mode = os.getenv("MEM_MODE", "app").strip().lower()
        # 签名密钥：留空则用 Webhook ID（两边天然一致，零配置）
        self.secret = os.getenv("WEBHOOK_SECRET", "").strip() or self.webhook_id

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


def sysfs_identity(name, sys_block=None):
    """不唤醒硬盘、纯读 sysfs 拿序列号/型号。

    - NVMe：/sys/block/nvmeXn1/device/{serial,model}
    - SCSI/SATA（AHCI 直连）：/sys/block/sdX/device/vpd_pg80 是 VPD page 0x80，
      内容就是硬盘自己的序列号（libata 从 ATA IDENTIFY 生成，和 smartctl 读的一致）
    - USB-SATA 桥接盘跳过（VPD 可能返回桥接芯片的序列号，和 smartctl 读到的盘体序列号
      不同，贸然采用会导致实体 ID 变化），仍走 smartctl。
    """
    base = os.path.join(sys_block or "/sys/block", name)
    serial = ""
    model = ""

    def _txt(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                return fh.read().strip()
        except (OSError, IOError):
            return ""

    if name.startswith("nvme"):
        serial = _txt(base + "/device/serial") or _txt(base + "/serial")
        model = _txt(base + "/device/model") or _txt(base + "/model")
    else:
        try:
            real = os.path.realpath(base)
        except OSError:
            real = ""
        if "/usb" not in real:
            try:
                with open(base + "/device/vpd_pg80", "rb") as fh:
                    raw = fh.read()
                # 前 4 字节是 page 头，后面是空格填充的 ASCII 序列号
                text = raw[4:].split(b"\x00")[0].decode("ascii", "ignore")
                tokens = text.split()
                cand = tokens[0] if tokens else ""  # 与 smartctl 解析一致：只取第一个词
                if len(cand) >= 4 and all(32 < ord(c) < 127 for c in cand):
                    serial = cand
            except (OSError, IOError):
                serial = ""
    if not model:
        model = _txt(base + "/device/model")
    return serial, model


def smart_identity(dev, name=""):
    """硬盘序列号/型号：优先 sysfs（不唤醒休眠盘），拿不到再用 smartctl -i。"""
    if name:
        serial, model = sysfs_identity(name)
        if serial:
            return serial, model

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
            serial, model = smart_identity(dev, name)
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


# smartctl -n standby 的休眠措辞（各版本略有差异）
_STANDBY_PHRASES = (
    "standby mode", "standby state", "is in standby", "standby (os)",
    "sleep mode", "sleep state", "is in sleep", "spun down",
)
# 明确表示盘在转的措辞
_ACTIVE_PHRASES = ("active or idle", "active/idle", "is in active", "is in idle")
# smartctl 成功拿到盘信息的标志（能正常应答命令 => 盘一定没睡）
_INFO_MARKERS = (
    "=== start of information section", "=== start of smart data section",
    "smart overall-health", "device model", "serial number",
)


def _parse_smartctl_power(out, returncode):
    """解析 smartctl -n standby 输出，返回 active / standby / None（判不出）。"""
    text = (out or "").lower()
    if any(p in text for p in _STANDBY_PHRASES):
        return "standby"
    # 退出码 bit1(=2)：设备处于 standby/sleep 被 -n 提前退出；也包含打开失败，所以必须带休眠措辞
    if returncode == 2 and ("standby" in text or "sleep" in text):
        return "standby"
    if any(p in text for p in _ACTIVE_PHRASES):
        return "active"
    # 退出码 0 且已打印磁盘信息段：盘正常应答了命令，说明在转
    if returncode == 0 and any(p in text for p in _INFO_MARKERS) and "standby" not in text:
        return "active"
    return None


def _hdparm_state(dev):
    """hdparm -C 兜底（ATA/SATA 盘；镜像已装 hdparm，失败静默返回 None）。"""
    if not dev or not os.path.exists(dev):
        return None
    try:
        result = subprocess.run(["hdparm", "-C", dev], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (getattr(result, "stdout", b"") or b"").decode("utf-8", "ignore").lower()
    m = re.search(r"drive state is:\s*([a-z/ ]+)", out)
    if not m:
        return None
    val = m.group(1).strip()
    if val.startswith("standby") or val.startswith("sleeping"):
        return "standby"
    if val.startswith("active"):
        return "active"
    return None


def read_power_state(info):
    """判断硬盘是 active 还是 standby——全程只用不会唤醒盘的手段。"""
    dev = current_dev(info)
    name = os.path.basename(dev)
    # 1) sysfs power_state：只认明确的 active/idle/standby/sleep，其它值（unsupported 等）
    #    一律忽略继续问 smartctl，避免把非状态字符串当成状态上报
    for path in ("/sys/block/%s/device/power_state" % name,
                 "/sys/class/block/%s/device/power_state" % name):
        try:
            with open(path, "r", encoding="ascii") as fh:
                value = fh.read().strip().lower()
        except (OSError, IOError):
            continue
        if value in STATE_ACTIVE:
            return "active"
        if value in STATE_SLEEP:
            return "standby"
    # 2) smartctl -n standby（不唤醒盘）：不带 -d / -d sat / -d ata 都试一遍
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
            verdict = _parse_smartctl_power(out, getattr(result, "returncode", -1))
            if verdict == "standby":
                return "standby"
            if verdict == "active":
                saw_active = True
        if saw_active:
            return "active"
        # 3) hdparm -C 兜底
        hd = _hdparm_state(dev)
        if hd:
            return hd
        warn_once("state_" + info["slug"],
                  "[%s] 未能明确判定电源状态，按 unknown 处理（smartctl 原始输出: %s）" %
                  (info["slug"], last_out[:200].replace("\n", " | ")))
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


def read_fnos_version(cfg=None):
    """fnOS 版本号：只读飞牛自身版本文件，绝不 fallback 到 os-release(Debian)。

    飞牛各版本版本文件位置不统一，做多候选探测；找到形如 x.y / x.y.z 的版本串
    即返回。都读不到时：用 FNOS_VERSION 环境变量兜底，否则 unknown（宁可显示
    unknown，也不显示底层 Debian 版本误导用户）。
    """
    override = (getattr(cfg, "fnos_version", "") if cfg else "") or os.getenv("FNOS_VERSION", "").strip()
    if override:
        return override[:80]

    # 候选路径：飞牛版本文件 + 升级配置；刻意不包含 etc/os-release
    candidates = (
        "etc/fnos-release", "etc/fnos_version", "etc/fnos-version",
        "etc/version", "etc/fnos/version", "etc/trim/version",
        "usr/trim/etc/version", "usr/trim/version", "var/lib/fnos/version",
        "etc/fnos_release", "etc/fnos-ver",
    )
    version_re = re.compile(r"(\d+\.\d+(?:\.\d+)?(?:[-.]\d+)?)")
    for rel in candidates:
        txt = _read_text(os.path.join(HOST_ROOT, rel))
        if not txt:
            continue
        for line in txt.splitlines()[:6]:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # 去掉 KEY= 前缀与引号
            val = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*", "", line).strip('"\' ')
            m = version_re.search(val)
            if m:
                return m.group(1)[:40]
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
    """两次采样 /proc/stat 计算 CPU 占用率（瞬时值，贴近飞牛面板的真实波动）。

    数据是宿主机 /proc/stat 的真实 jiffies 差值，不是估算/假数据。
    飞牛面板 CPU 来自其后端 appcgi.resmon.cpu 的 busy.all 字段；飞牛未公开
    该字段公式，社区实测常见两种口径。本采集器提供 CPU_MODE 逐一对齐：
      noidle（默认）= 1 - (idle+iowait)/total  ← 与 fnmonitor「对齐飞牛面板」同款
      all           = 1 - idle/total           ← iowait 算 busy（top 口径）
      user          = user/total               ← 只算 user（论坛有人猜测飞牛面板口径）
    三者都用同一份真实 jiffies，只是 busy 的边界不同。LOG_LEVEL=DEBUG 会把
    三种口径的值同时打出来，可直接和飞牛资源监控页当前值对比，选最接近的 mode。

    v0.2.6 去掉 3 秒滑动平均（平均值抹平尖峰）；v0.2.7 增加 user 口径 + 三口径诊断日志。
    """

    def __init__(self, window=3):
        self.prev = None
        self.window = max(1, window)  # 保留参数供测试兼容，不再用于平滑
        self.mode = os.getenv("CPU_MODE", "noidle").strip().lower()
        self.history = []             # 保留供诊断，不参与返回值
        self._diag_count = 0          # 三口径诊断日志节流计数

    @staticmethod
    def _snapshot():
        txt = _read_text(os.path.join(HOST_ROOT, "proc/stat"))
        for line in txt.splitlines():
            if line.startswith("cpu "):
                vals = [float(x) for x in line.split()[1:]]
                total = sum(vals)                       # 含 iowait 的全部 jiffies
                user = vals[0] if len(vals) > 0 else 0.0
                idle = vals[3] if len(vals) > 3 else 0.0
                iowait = vals[4] if len(vals) > 4 else 0.0
                # 返回 (total, idle, iowait, user, 原始字段串)
                return total, idle, iowait, user, " ".join(line.split()[1:9])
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
        d_iowait = cur[2] - self.prev[2]
        d_user = cur[3] - self.prev[3]
        self.prev = cur
        if d_total <= 0:
            return None

        def pct(busy_jiffies):
            return max(0.0, min(100.0, busy_jiffies / d_total * 100))

        # 三种口径：busy = 除 idle+iowait 外 / 除 idle 外 / 只有 user
        v_noidle = pct(d_total - d_idle - d_iowait)
        v_all = pct(d_total - d_idle)
        v_user = pct(d_user)
        chosen = {"noidle": v_noidle, "all": v_all, "user": v_user}.get(self.mode, v_noidle)

        # 每 30 次（约 30 秒）打一条三口径诊断，避免刷屏；DEBUG 级别才输出
        self._diag_count += 1
        if self._diag_count == 1 or self._diag_count % 30 == 0:
            LOG.debug("CPU 三口径诊断：Δtotal=%.0f Δuser=%.0f Δidle=%.0f Δiowait=%.0f | "
                      "noidle=%.1f%% all=%.1f%% user=%.1f%% | 当前 mode=%s → %.1f%%",
                      d_total, d_user, d_idle, d_iowait, v_noidle, v_all, v_user,
                      self.mode, chosen)
        self.history.append(chosen)
        if len(self.history) > self.window:
            self.history.pop(0)
        return round(chosen, 1)


def read_mem_usage(mem_mode="app"):
    """内存占用率。

    app(默认，对齐飞牛面板)：used = total - free - buffers - cached，
      即「应用实际占用」，页缓存不计入——与飞牛系统管理页显示一致。
    available：used = total - MemAvailable（内核视角，把可回收缓存算可用）。
    """
    txt = _read_text(os.path.join(HOST_ROOT, "proc/meminfo"))
    info = {}
    for line in txt.splitlines():
        m = re.match(r"^(\w+):\s+(\d+)", line)
        if m:
            info[m.group(1)] = int(m.group(2))
    total = info.get("MemTotal", 0)
    if not total:
        return None
    if mem_mode == "available":
        avail = info.get("MemAvailable")
        if avail is None:
            avail = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
        used = max(0, total - avail)
    else:  # app —— 对齐飞牛面板
        used = total - info.get("MemFree", 0) - info.get("Buffers", 0) - info.get("Cached", 0)
        used = max(0, used)
    return round(used / total * 100, 1)


def read_mem_total_gb():
    """物理内存总大小(GB)：从 MemTotal 读取，用于「内存大小」实体。"""
    txt = _read_text(os.path.join(HOST_ROOT, "proc/meminfo"))
    m = re.search(r"^MemTotal:\s+(\d+)\s+kB", txt, re.MULTILINE)
    if not m:
        return None
    gb = int(m.group(1)) / (1024 * 1024)   # kB -> GiB
    return round(gb, 1) if gb > 0 else None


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


def read_cpu_temp():
    """CPU 温度（°C）：多源兜底，取所有合理读数里的最大值。

    数据源优先级：
      1) /sys/class/thermal/thermal_zone*/temp（毫摄氏度）+ type 过滤 CPU/SoC；
      2) /sys/class/hwmon/hwmon*/temp*_input（毫摄氏度）+ name 过滤 CPU 传感器；
      3) coretemp/k10temp 驱动常见，AMD/Intel 都覆盖。
    读不到返回 None（HA 端不建实体）。温度须在 0~120°C 之间才算有效，
    排除电池/硬盘等被误纳入的传感器。
    """
    vals = []
    # 1) thermal_zone：type 里含 cpu/soc/package/x86_pkg 的才算 CPU
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            zone = os.path.dirname(path)
            type_path = os.path.join(zone, "type")
            ztype = ""
            if os.path.isfile(type_path):
                with open(type_path, "r", encoding="ascii", errors="ignore") as fh:
                    ztype = fh.read().strip().lower()
            if not any(k in ztype for k in ("cpu", "soc", "package", "pkg", "x86_pkg")):
                continue
            with open(path, "r", encoding="ascii") as fh:
                milli = int(fh.read().strip())
            c = milli / 1000.0
            if 0 < c <= 120:
                vals.append(c)
        except (OSError, IOError, ValueError):
            continue
    # 2) hwmon：name 含 coretemp/k10temp/cpu 的芯片
    for path in glob.glob("/sys/class/hwmon/hwmon*/temp*_input"):
        try:
            chip = os.path.dirname(path)
            name_path = os.path.join(chip, "name")
            cname = ""
            if os.path.isfile(name_path):
                with open(name_path, "r", encoding="ascii", errors="ignore") as fh:
                    cname = fh.read().strip().lower()
            if not any(k in cname for k in ("coretemp", "k10temp", "cpu", "zen")):
                continue
            with open(path, "r", encoding="ascii") as fh:
                milli = int(fh.read().strip())
            c = milli / 1000.0
            if 0 < c <= 120:
                vals.append(c)
        except (OSError, IOError, ValueError):
            continue
    return round(max(vals), 1) if vals else None


def read_uptime_hours():
    txt = _read_text(os.path.join(HOST_ROOT, "proc/uptime"))
    try:
        return round(float(txt.split()[0]) / 3600, 2)
    except (ValueError, IndexError):
        return None


# 不计入统计的虚拟/容器网口（只统计物理网口 +  bond）
NET_IGNORE_PREFIX = ("lo", "docker", "br-", "veth", "virbr", "vmnet", "tun", "tap",
                     "sit", "wg", "ppp", "ifb", "dummy", "nflog", "nfqueue")


class NetworkSampler:
    """读 /proc/net/dev 计算系统总上下行 + 各物理网口上下行速率（v0.2.7 校准版）。

    v0.2.7 关键修正（解决「总流量卡住不动 / 与飞牛面板反向」）：
      v0.2.6 的 total 用「当前所有网卡累计字节之和 - 上一帧之和」，只要两帧
      之间虚拟网卡增减（docker/veth 等），Σ相减就会被污染：新网卡让差值虚高、
      消失的网卡让差值变负被 max(0,…) 截断 → 数值卡死或反向。
      v0.2.7 改为「逐网卡差分、只对两帧都存在的网卡累加速率」，与飞牛面板
      （appcgi.resmon.gen.netSpeed，飞牛后端同款逐口差分合计）口径一致。

    另外：
      - 排除 bond 从属口（slave），避免 bond0 + 物理口双算；
      - 速率单位 bytes/s，HA 端按 1000 进制换算 KB/s（对齐飞牛面板；v0.2.6 用 1024）；
      - 每个网卡的 Δrx/Δtx 打到 DEBUG 日志，LOG_LEVEL=DEBUG 可逐口核对真数据。
    """

    def __init__(self):
        self.prev = None        # {iface: (rx_bytes, tx_bytes)}
        self.prev_ts = None
        self._bond_slaves: set[str] = set()
        self._bond_checked = False

    @staticmethod
    def _read_bond_slaves() -> set[str]:
        """读 /proc/net/bonding/* 找 bond 从属口，统计时排除，避免和 bond0 双算。"""
        slaves: set[str] = set()
        try:
            for path in glob.glob(os.path.join(HOST_ROOT, "proc/net/bonding/*")):
                txt = _read_text(path)
                for line in txt.splitlines():
                    if line.startswith("Slave Interface:"):
                        slaves.add(line.split(":", 1)[1].strip())
        except OSError:
            pass
        return slaves

    @staticmethod
    def _counters(skip: set[str]):
        txt = _read_text(os.path.join(HOST_ROOT, "proc/net/dev"))
        result = {}
        for line in txt.splitlines():
            if ":" not in line:
                continue
            name, _, rest = line.partition(":")
            name = name.strip()
            if not name or name.startswith(NET_IGNORE_PREFIX) or name in skip:
                continue
            parts = rest.split()
            # 格式: rx_bytes rx_packets ... tx_bytes tx_packets ...
            if len(parts) < 16:
                continue
            try:
                rx = int(parts[0])
                tx = int(parts[8])
            except (ValueError, IndexError):
                continue
            result[name] = (rx, tx)
        return result

    def sample(self):
        if not self._bond_checked:
            self._bond_slaves = self._read_bond_slaves()
            self._bond_checked = True
            if self._bond_slaves:
                LOG.info("网络统计排除 bond 从属口（避免双算）：%s", ", ".join(sorted(self._bond_slaves)))
        cur = self._counters(self._bond_slaves)
        now = time.monotonic()
        have_rate = self.prev is not None and self.prev_ts is not None
        dt = (now - self.prev_ts) if have_rate else 0.0

        ifaces = {}
        total_rx = total_tx = 0.0
        # v0.2.7：逐网卡差分累加，只统计「两帧都在」的网卡（新口/消失口本帧速率记 0，不污染合计）
        for name, (rx, tx) in cur.items():
            rx_rate = tx_rate = 0.0
            if have_rate and dt > 0 and name in self.prev:
                prx, ptx = self.prev[name]
                # 计数器回退（网卡重置/重启）不产生负速率，记 0
                if rx >= prx:
                    rx_rate = (rx - prx) / dt
                if tx >= ptx:
                    tx_rate = (tx - ptx) / dt
                LOG.debug("网卡 %s Δrx=%d Δtx=%d dt=%.2fs → ↓%.1f ↑%.1f B/s",
                          name, rx - prx, tx - ptx, dt, rx_rate, tx_rate)
            ifaces[name] = {
                "rx_bytes": rx, "tx_bytes": tx,
                "rx_bps": round(rx_rate, 1),
                "tx_bps": round(tx_rate, 1),
            }
            total_rx += rx_rate
            total_tx += tx_rate
        total = {"rx_bps": round(total_rx, 1), "tx_bps": round(total_tx, 1)}
        LOG.debug("网络合计 %d 个物理口 dt=%.2fs ↓%.1f ↑%.1f B/s", len(cur), dt, total_rx, total_tx)

        self.prev = cur
        self.prev_ts = now
        return {"total": total, "ifaces": ifaces}


# 飞牛系统保留卷（系统自身占用，不是用户存储空间），v0.2.6 起默认不建实体。
# 用户若想强制显示某个卷，可用 VOLUME_INCLUDE 覆盖（逗号分隔名字，如 vol01,vol02）。
VOLUME_SYSTEM_NAMES = {"vol00", "vol01", "vol02"}


def read_volumes():
    """存储池大小与占用率：按文件系统设备号(st_dev)去重。

    飞牛 btrfs 存储池会把同一个池挂到 /vol00 /vol01 /vol02 等多个路径
    （或 /vol1 + /vol1/共享文件夹），statvfs 返回完全相同的数据。v0.2.5
    用 st_dev 去重：指向同一文件系统只保留第一个，避免重复实体。
    v0.2.6：vol00/vol01/vol02 是飞牛系统保留卷，不该作为用户存储显示，
      默认排除（VOLUME_INCLUDE 可覆盖）。
    """
    include = set(x.strip() for x in os.getenv("VOLUME_INCLUDE", "").split(",") if x.strip())
    results = {}
    seen_dev = set()
    # 1) 常见飞牛存储池挂载点 /vol00 /vol1 /vol2 ...
    for path in sorted(glob.glob(os.path.join(HOST_ROOT, "vol[0-9]*"))):
        if not os.path.isdir(path):
            continue
        name = os.path.basename(path)
        if name in VOLUME_SYSTEM_NAMES and name not in include:
            continue
        try:
            st = os.statvfs(path)
            dev = os.stat(path).st_dev
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0:
                continue
            if dev in seen_dev:      # 同一文件系统（如 vol00=vol01），跳过重复挂载点
                continue
            seen_dev.add(dev)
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
                host_path = os.path.join(HOST_ROOT, path.lstrip("/"))
                st = os.statvfs(host_path)
                dev = os.stat(host_path).st_dev
            except OSError:
                continue
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0 or dev in seen_dev:
                continue
            seen_dev.add(dev)
            name = slugify(os.path.basename(path)) or "storage"
            results[name] = {
                "name": name,
                "total_gb": round(total / (1024 ** 3), 1),
                "used_pct": round((total - free) / total * 100, 1),
            }
    return list(results.values())


def classify_status(cpu, mem):
    """系统运行状态文本：正常 / 繁忙 / 高负载（仅按 CPU/内存，不再看负载）。"""
    vals = [v for v in (cpu, mem) if isinstance(v, (int, float))]
    peak = max(vals) if vals else 0
    if peak >= 90:
        return "高负载"
    if peak >= 70:
        return "繁忙"
    return "正常"


class SystemSampler:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cpu = CPUSampler()
        self.net = NetworkSampler()
        self._cpu_latest = None       # 高频采样缓存的 CPU 值
        self._net_latest = None       # 高频采样缓存的网络值
        self._mem_total = read_mem_total_gb()  # 物理内存大小，启动时读一次即可

    def fast_sample(self):
        """随状态轮询（每秒）调用：刷新 CPU 与网络速率，贴近面板实时值。"""
        self._cpu_latest = self.cpu.usage()
        net = self.net.sample()
        if self._net_latest is None:
            self._net_latest = net
        else:
            # 用最新速率覆盖，但保留首帧结构；速率为 0 也照常显示
            self._net_latest = net

    def sample(self):
        cpu = self._cpu_latest if self._cpu_latest is not None else self.cpu.usage()
        mem = read_mem_usage(self.cfg.mem_mode)
        mem_alt = read_mem_usage("available" if self.cfg.mem_mode == "app" else "app")
        gpu = read_gpu_usage()
        cpu_temp = read_cpu_temp()
        uptime = read_uptime_hours()
        version = read_fnos_version(self.cfg)
        update = read_update_version(self.cfg)
        network = self._net_latest if self._net_latest is not None else self.net.sample()
        system = {
            "version": version,
            "update_version": update,
            "status": classify_status(cpu, mem),
            "cpu_usage": cpu,
            "mem_usage": mem,
            "mem_usage_alt": mem_alt,     # 另一种口径，供 HA 端属性对比
            "mem_total_gb": self._mem_total,
            "gpu_usage": gpu,
            "cpu_temp": cpu_temp,         # v0.2.6：CPU 温度
            "uptime_hours": uptime,
            "network": network,
        }
        volumes = read_volumes()
        return system, volumes


# ---------------------------------------------------------------- Webhook 客户端

# 推送失败后的指数退避：1s → 2s → 4s → 8s → 16s → 封顶 30s
RETRY_BASE = 1.0
RETRY_MAX = 30.0


class HAWebhookClient:
    """把逐实体数据 + 系统信息累积成快照，flush() 一次性 POST 到 HA webhook。

    每个请求都带签名头（HMAC-SHA256 + 时间戳 + 一次性 nonce），HA 端据此做
    防伪造与防重放校验。推送失败进入指数退避，退避期间 flush() 直接返回，
    不阻塞采集主循环；任一次成功后退避清零。
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.node = cfg.node
        self.url = cfg.ha_url + "/api/webhook/" + cfg.webhook_id
        self.secret = cfg.secret
        self.disks = {}
        self.summary = {}
        self.system = {}
        self.volumes = []
        self._dirty = False
        self.timeout = 3
        self._fail_count = 0
        self._next_retry = 0.0
        self._disk_prefix = "sensor.%s_disk_" % cfg.node
        self._sum_prefix = "sensor.%s_disks_" % cfg.node

    @staticmethod
    def sign(key, timestamp, nonce, body):
        """与 HA 集成 auth.py 的 sign_payload 保持一致。"""
        msg = timestamp.encode("utf-8") + b"\n" + nonce.encode("utf-8") + b"\n" + body
        return hmac.new(key.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def _signed_headers(self, data):
        ts = str(int(time.time()))
        nonce = secrets.token_hex(12)
        return {
            "Content-Type": "application/json",
            "X-FNOS-Timestamp": ts,
            "X-FNOS-Nonce": nonce,
            "X-FNOS-Signature": self.sign(self.secret, ts, nonce, data),
        }

    def _schedule_retry(self, now):
        self._fail_count += 1
        delay = min(RETRY_MAX, RETRY_BASE * (2 ** (self._fail_count - 1)))
        self._next_retry = now + delay
        LOG.debug("webhook 推送失败（连续第 %d 次），%.0f 秒后重试", self._fail_count, delay)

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
            if key == "active_count":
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
        now = time.monotonic()
        if now < self._next_retry:
            return False  # 退避中：不阻塞主循环，等下一次机会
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
            headers=self._signed_headers(data), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
            if self._fail_count:
                LOG.info("HA webhook 已恢复接收（此前连续失败 %d 次）", self._fail_count)
            self._dirty = False
            self._fail_count = 0
            self._next_retry = 0.0
            return True
        except urllib.error.HTTPError as exc:
            try:
                exc.read()
            except Exception:
                pass
            if exc.code == 404:
                warn_once("wh_404", "HA webhook 未找到(404)：请确认集成里的 Webhook ID 与容器的一致")
            elif exc.code == 401:
                warn_once("wh_401", "HA 拒收(401)：签名/时间校验失败。请确认 HA 集成与采集器都是 v0.2.4、"
                                    "两边 Webhook ID 与 WEBHOOK_SECRET 一致、两台设备时间相差 <120 秒")
            else:
                LOG.warning("HA webhook 失败: HTTP %s", exc.code)
            self._schedule_retry(now)
        except (urllib.error.URLError, OSError) as exc:
            warn_once("wh_unreach", "HA 不可达(webhook): %s（将按指数退避自动重试，最长 30 秒一次）" % exc)
            self._schedule_retry(now)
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
        if force or self.last_summary.get("active_count") != active:
            self.client.publish(self.cfg.summary_entity("active_count"), active, {})
            self.last_summary["active_count"] = active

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
    LOG.info("===== fnos_collector v0.2.7 网络校准版 启动（看到这行才是新镜像）=====")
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
    LOG.info("HA=%s 节点=%s 状态周期=%.1fs 温度周期=%.1fs 系统周期=%.1fs 推送=webhook(HMAC签名+防重放, 失败指数退避)",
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
    LOG.info("已推送 %d 个硬盘传感器 + 系统信息(版本 %s / CPU %s%% / 内存 %s%%(共 %s GB) / %d 个存储池 / %d 个网口)",
             len(infos) * 2 + 2, system.get("version"),
             system.get("cpu_usage"), system.get("mem_usage"), system.get("mem_total_gb"),
             len(volumes), len((system.get("network") or {}).get("ifaces") or {}))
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
                sampler.fast_sample()   # v0.2.5：CPU/网络每秒采样，贴近飞牛面板实时值
                # 高频采到 CPU/网络后立刻并入 system 快照推送，避免等 10 秒系统周期
                fast_system, fast_volumes = sampler.sample()
                client.set_system(fast_system, fast_volumes)
                next_state = now + cfg.interval_state
                dirty = True
            if now >= next_temp:
                collector.poll_temps()
                next_temp = now + cfg.interval_temp
                dirty = True
            if now >= next_sys:
                system, volumes = sampler.sample()
                client.set_system(system, volumes)
                net_total = (system.get("network") or {}).get("total") or {}
                LOG.info("系统：版本 %s / 状态 %s / CPU %s%% / 内存 %s%% / GPU %s%% / 存储池 %d / 流量 ↓%s ↑%s B/s",
                         system.get("version"), system.get("status"),
                         system.get("cpu_usage"), system.get("mem_usage"),
                         system.get("gpu_usage"), len(volumes),
                         net_total.get("rx_bps"), net_total.get("tx_bps"))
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
