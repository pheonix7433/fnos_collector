"""fnOS Collector 集成常量。"""

DOMAIN = "fnos_collector"

CONF_WEBHOOK_ID = "webhook_id"
CONF_NODE = "node"

DEFAULT_NODE = "nas"
DEFAULT_WEBHOOK_ID = "fnos_collector"

# 集成/采集器版本：与 manifest.json、镜像 tag、采集器日志横幅保持一致
VERSION = "0.2.3"

# config_flow 后台验证等待采集器数据的最长秒数
VERIFY_TIMEOUT = 25

# 采集器 system 字段中，固定建实体的键。
# 注意：update_version（待升级版本）本地读不到，已取消独立实体；
#       改为在「系统版本」实体上以「升级提示」属性 + 动态图标呈现。
SYSTEM_KEYS = (
    "version",           # 系统版本（带升级提示）
    "status",            # 系统运行状态
    "cpu_usage",         # CPU 占用率 %
    "mem_usage",         # 内存占用率 %
    "gpu_usage",         # GPU 占用率 %
    "uptime_hours",      # 运行时长 小时
    "load_avg",          # 负载
)

# 集成自身版本号实体（值取 VERSION 常量，不是采集器 system 字段）
INTEGRATION_VERSION_KEY = "collector_version"

PLATFORMS = ["sensor"]
