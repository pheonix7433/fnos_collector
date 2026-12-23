"""fnOS Collector 集成常量。"""

DOMAIN = "fnos_collector"

CONF_WEBHOOK_ID = "webhook_id"
CONF_NODE = "node"
CONF_SECRET = "secret"  # 可选：webhook 签名密钥，留空则用 Webhook ID 当密钥

DEFAULT_NODE = "nas"
DEFAULT_WEBHOOK_ID = "fnos_collector"

# 集成/采集器版本：与 manifest.json、镜像 tag、采集器日志横幅保持一致
VERSION = "0.2.7"

# config_flow 后台验证等待采集器数据的最长秒数
VERIFY_TIMEOUT = 25

# 在线判定：超过该秒数没有收到采集器数据，全部实体置为 unavailable
OFFLINE_SECONDS = 90

# 防重放校验（v0.2.4 起采集器每个请求都带签名）
SIGNATURE_TOLERANCE = 120  # 请求时间戳允许的最大偏差（秒）
NONCE_TTL = 300            # 已用 nonce 保留时长（秒），需 >= 2 * SIGNATURE_TOLERANCE
HEADER_TIMESTAMP = "X-FNOS-Timestamp"
HEADER_NONCE = "X-FNOS-Nonce"
HEADER_SIGNATURE = "X-FNOS-Signature"

# 采集器 system 字段中，固定建实体的键（GPU 单独按是否读到动态建；网络单独成类动态建）。
# update_version 不建独立实体，在「系统版本」实体上以属性/图标呈现升级提示。
SYSTEM_KEYS = (
    "version",           # 系统版本（值前带 fnOS 前缀，带升级提示）
    "status",            # 系统运行状态
    "cpu_usage",         # CPU 占用率 %
    "mem_usage",         # 内存占用率 %
    "mem_total_gb",      # 内存大小 GB（v0.2.5 新增）
    "cpu_temp",          # CPU 温度 °C（v0.2.6 新增，读不到时显示 unknown）
    "uptime_hours",      # 运行时长 小时
)

# v0.2.5：实体按类别归入多个「设备」，HA 设备页按设备分组展示（不再用数字名前缀排序）。
# 每个分组是一个独立 Device，子设备通过 via_device 挂到主设备下。
DEVICE_GROUPS = {
    "system":  ("系统", "mdi:server"),
    "network": ("网络", "mdi:network"),
    "storage": ("存储", "mdi:database"),
    "disk":    ("硬盘", "mdi:harddisk"),
}

# GPU 占用率：仅当采集器读得到值时动态建实体（读不到就不显示）
GPU_KEY = "gpu_usage"

# 已移除的旧实体 unique_id 后缀（v0.2.3 及以前），升级时从实体注册表清理
LEGACY_UNIQUE_IDS = (
    "sys_collector_version",   # 采集器版本实体
    "disks_max_temp",          # 活跃硬盘最高温
    "sys_load_avg",            # 系统负载
)

PLATFORMS = ["sensor"]
