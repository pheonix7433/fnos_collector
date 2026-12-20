# fnOS Collector —— 把飞牛 NAS 运行状态实时推送到 Home Assistant

[![Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=pheonix7433&repository=fnos_collector&category=integration)

## 简介

做这个东西的初衷只有一个：**把飞牛 NAS 的运行状态实时、稳定地送到 Home Assistant（HA）**，让硬盘和系统状态在 HA 里一目了然，并能被卡片、自动化直接取用。

飞牛官方的 HA 集成刷新是分钟级延迟，而且实体按 `sda`/`sdb` 这类盘符命名——一旦重启或换盘，盘符错位，实体就指向了另一块硬盘。用 HA 的 REST API 直接推送又有个硬伤：推上去的状态进不了实体注册表，没有唯一标识符，UI 里没法改名、归类、禁用。

fnOS Collector 换了一条路：

- **在 NAS 本机直接读**硬盘状态/温度和系统运行信息；
- 通过 **HA webhook + 一个自定义集成**推送，生成带 `unique_id` 的正规传感器实体；
- 实体绑定**硬盘物理序列号**，盘符怎么变都永远指向同一块盘；
- **不需要 MQTT、不需要长期访问令牌**，只要一个 Webhook ID。

| | 飞牛官方集成 / REST 旧方案 | 本方案 |
|---|---|---|
| 发现硬盘 | 写死或按盘符 | 自动发现所有物理盘（sd\*/nvme\*/vd\*/mmcblk\*） |
| 实体命名 | `sensor.nas_sda_*`（按盘符） | `sensor.nas_disk_<序列号>_*`（按物理序列号） |
| 盘符漂移 | 重启/换盘后实体错位 | 实体绑序列号，永远指向同一块盘 |
| 刷新延迟 | 分钟级 | 状态 1 秒 / 温度 10 秒 / 系统 10 秒 |
| 休眠保护 | 读温度会唤醒休眠盘 | standby/sleep 只报不可用，绝不读温度 |
| 唯一标识符 | REST 推送无 unique_id，UI 无法管理 | 正规实体进注册表，可改名/归类/禁用 |
| 令牌 | REST 要长期令牌 | webhook 不要令牌，只要一个 Webhook ID |

> 这是一个**独立集成**（domain 为 `fnos_collector`），单独安装、单独配置，与任何其它项目都没有关系。

---

## 配置方式

整套方案由**两个互相独立的部分**组成，分别装到两台设备（也可以装在同一台）：

| 部署件 | 包含 | 装到哪 | 作用 |
|---|---|---|---|
| **① HA 集成** | `custom_components/fnos_collector/` | 跑 **Home Assistant** 的设备 | 接收 webhook 数据，创建实体 |
| **② 采集器** | 现成 Docker 镜像（GHCR） | **飞牛 NAS**（必须） | 读 NAS 的硬盘和系统信息并推送 |
| 工具 | `webhook-id-generator.html` | 你自己的电脑，双击打开 | 生成 / 复制 Webhook ID，不用上传 |

采集器必须跑在飞牛上——它要读飞牛的 `/sys` 硬盘信息和 `/host` 系统信息，换到别的设备就读不到了。HA 则可以在任意设备。

### 从 GitHub 获取

本仓库已适配 HACS，集成和采集器有两种获取方式：

**HA 集成（二选一）**
- **方式 A（推荐，HACS 一键安装 + 自动更新）**：
  1. HACS → 右上角三个点 → **自定义仓库** → 类别选 **Integration**，地址填 `https://github.com/pheonix7433/fnos_collector` → 添加。
  2. 在 HACS 集成列表里搜 `fnOS Collector` → 下载/安装 → 重启 HA。
  3. 以后作者在 GitHub 发新版，HACS 会提示更新，点一下即可。
- **方式 B（手动）**：把仓库里的 `custom_components/fnos_collector/` 目录整个拷到 HA 配置目录；或从 Releases 下载 `fnos-collector-HA集成-*.zip` 解压后取用。

**采集器**：不用下载源码、不用构建。直接用现成镜像（见第 1 步），架构自动匹配（amd64 / arm64 都支持）。

镜像托管在 **GHCR**（GitHub 的免费镜像仓库，跟着仓库走），地址形如：

```
ghcr.io/pheonix7433/fnos_collector:0.2.3
```


### HA 与飞牛分处两台设备（同一局域网）

**完全可行，且只改一个地方。** 本方案是采集器**单向** POST 到 HA 的 webhook，不需要双向通信、不需要令牌：

1. 采集器继续跑在**飞牛**上（原因见上）。
2. HA 装在局域网另一台设备时，把 `collector/docker-compose.yml` 里的 `HA_URL` 从 `http://127.0.0.1:8123` 改成 HA 那台设备的局域网 IP：

   ```yaml
   HA_URL: "http://192.168.1.50:8123"   # 换成你 HA 设备的实际 IP
   ```

   同机（HA 也在飞牛 Docker 上）时才用 `127.0.0.1`。
3. 前提：飞牛能 ping 通 HA 的 IP，且 HA 的 `8123` 端口对局域网开放（HA 默认监听 `0.0.0.0:8123`，一般不用改）。
4. 两边 Webhook ID 填同一个、节点前缀 `NODE` 一致即可，其余都不变。

### 配置步骤（先配置 Docker，拿到 Webhook ID，再配置集成，把 Docker 上的 ID 配置给集成）

#### 第 1 步：在飞牛 Docker 启动采集器（并拿到 Webhook ID）

先准备 Webhook ID（二选一）：

- **方式 A（推荐，最省事）**：不用事先准备——`WEBHOOK_ID` 留空即可，容器启动后会自动生成随机 ID 并醒目打印在日志第一行，直接复制它。
- **方式 B**：双击打开仓库根目录的 `webhook-id-generator.html` → 点「随机生成」→ 点「复制 ID」，把它填进 compose 的 `WEBHOOK_ID`。这是纯前端本地小工具，不联网、不占端口（飞牛 Docker 的环境变量框是纯文本，没法内嵌按钮，所以用这个工具代替）。

把仓库里的 `docker-compose.ghcr.yml` 放到 NAS 任意目录，例如 `/docker/fnos_collector`，里面的 `image:` 地址已填好（`ghcr.io/pheonix7433/fnos_collector:0.2.3`），然后：

```bash
cd /docker/fnos_collector
docker compose -f docker-compose.ghcr.yml up -d
docker logs -f fnos_collector
```

> 这条命令直接**拉取现成镜像**，不用 Dockerfile、不用本地构建、不用装 QEMU，amd64 / arm64 飞牛都适用。
>
> 如果你想自己改脚本再构建（开发者用），仓库里还留了 `collector/Dockerfile` + `docker-compose.yml`，用 `docker compose up -d --build` 本地构建即可，见文末"自己构建"一节。

日志开头会看到本机的 Webhook ID（方式 A 自动生成时）、自动发现的硬盘数量，以及系统信息读取方式。**记下这个 Webhook ID，下一步配置集成要用。**

#### 第 2 步：在 HA 安装集成（填入 Docker 上拿到的 ID）

1. 把 `custom_components/fnos_collector/` 整个目录拷到 HA 配置目录的 `custom_components/` 下（没有就新建）。HA 配置目录通常是 `/config`（HAOS / 容器）或 `~/.homeassistant`。
2. 重启 HA。
3. HA → 设置 → 设备与服务 → 添加集成 → 搜索 `fnos_collector`。
4. 粘贴**第 1 步 Docker 日志里拿到的 Webhook ID**；节点前缀保持 `nas`（要和容器的 `NODE` 一致）→ 提交。这个 ID 要和容器里的完全一致（区分大小写、无多余空格）。
5. 集成会在**后台等待采集器数据（最多 25 秒）**：收到数据才添加成功；收不到会提示错误并让你重新填 ID，不会创建空集成。

> 容器已在第 1 步启动，正常这里会立即验证通过。若提示未收到数据，先回第 1 步确认容器日志无报错、两边 ID 完全一致。

#### 第 3 步：确认实体

HA → 设置 → 设备与服务 → 找到 `fnos_collector` 集成 → 点开，能看到硬盘、系统和存储池实体即成功。也可以在 开发者工具 → 状态 里搜 `nas_disk` / `nas_sys` / `nas_vol`。

### 挂载与安全说明

compose 里挂了三个卷：

| 挂载 | 用途 | 说明 |
|---|---|---|
| `/sys:/sys:ro` | 硬盘 smartctl / hwmon 温度 | 只读 |
| `/:/host:ro` | 系统信息（CPU/内存/系统版本/存储池） | **只读**，容器无法修改宿主文件 |
| `./config:/data` | 持久化自动生成的 Webhook ID | 仅写入自己的配置目录 |

`privileged: true` 是为了让 smartctl 能访问所有块设备（`判断休眠/温度`）并读到 `/dev/disk/by-id` 稳定软链。如果介意特权模式，可以改成 devices 精确映射——但需按自己机器的盘符调整，并保留 `/dev/disk/by-id` 和 `/:/host:ro` 两个挂载。

### 常见问题

- **添加集成时提示"未收到数据"**：后台验证没通过。确认：①容器已启动且日志无报错；②两边 Webhook ID 完全一致；③ `HA_URL` 正确（同机 `127.0.0.1`、分机填 HA 的 IP）。改好后重新添加集成。
- **HA 里看不到实体/设备**：九成是 Webhook ID 两边不一致（webhook 找不到匹配集成时会静默成功）。在采集器日志核对 webhook 地址，在 HA 集成配置核对 ID；其次检查 `NODE` 两边是否一致。
- **休眠盘状态错误或还有温度**：贴出该盘 `smartctl -n standby` 的输出检查；确认容器是 privileged 模式或有该盘 devices 映射。
- **某盘状态一直不可用**：确认容器能访问该块设备，`docker logs` 搜该盘查看 smartctl 报错。
- **GPU 占用率不可用**：多数 NAS 没有独显；有核显且暴露 `gpu_busy_percent` 才能读到，读不到属正常。
- **改了 Webhook ID**：HA 集成不支持直接改 ID，删掉重新添加；采集器同步改 `WEBHOOK_ID` 并重启。用自动生成的 ID 则不用管（存 `/data/webhook_id`，重启不变）。

### 自己构建 / 修改脚本

Dockerfile 把脚本以 base64 内嵌、构建时经 stdin 执行（容器里不落盘，规避文件权限问题）。改了 `nas_fan_collector.py` 后需重新生成 Dockerfile 的 base64 段再 build：

```bash
cd collector
B64=$(base64 -w0 nas_fan_collector.py)
# 把 Dockerfile 末行 CMD 里的 base64 串替换为 $B64，然后：
docker compose build --no-cache
```

改了 HA 集成的 Python 文件后，在 HA 里重载集成（设置 → 设备与服务 → 该集成 → 重新加载）或重启 HA 生效。

镜像基于 `python:3.12-alpine`（Docker Hub 官方源），由 GitHub Actions 构建后推到 GHCR。普通用户直接拉 GHCR 现成镜像即可，不经过 Docker Hub。只有你在飞牛本地自行构建时，才可能需要把 Dockerfile 里的 `FROM` 临时改成 `docker.m.daocloud.io/library/python:3.12-alpine` 这类国内源。

### 维护者：发布镜像到 GHCR（给用户拉的那份）

仓库里已带 `.github/workflows/build-image.yml`，会自动构建 amd64 + arm64 多架构镜像并推送到 GHCR。维护者只需：

1. 仓库 Settings → Actions → General → Workflow permissions 选 **Read and write**。
2. 改脚本后重新生成 Dockerfile 的 base64（见上），然后打 tag 推送：
   ```bash
   git tag v0.2.3 && git push origin v0.2.3
   ```
   Actions 自动跑完即产出 `ghcr.io/pheonix7433/fnos_collector:0.2.3` 和 `:latest`。
3. 到仓库 Packages 页把该 package 可见性设为 **Public**，别人才能免登录 `docker pull`。
4. 把 `docker-compose.ghcr.yml` 里的 `image:` 地址改成你的实际 GHCR 地址，随仓库一起发布。

---

## 主要功能与原理

### 主要功能

采集器向 HA 推送四类数据，全部由集成创建、带 `unique_id`、进实体注册表（UI 可改名/归类/禁用）：

- **硬盘状态与温度**：自动发现 NAS 上所有物理盘，逐块上报状态（`active`/`idle`/`standby`/`sleep`）和温度。实体 ID 绑定硬盘序列号，盘符漂移不错位。休眠盘只报状态、不读温度（避免唤醒）。
  - `sensor.nas_disk_<序列号>_state`
  - `sensor.nas_disk_<序列号>_temp`
- **系统运行信息**：系统版本、运行状态、CPU / 内存 / GPU 占用率、运行时长、负载。
  - `sensor.nas_sys_version`、`sensor.nas_sys_status`、`sensor.nas_sys_cpu_usage`、`sensor.nas_sys_mem_usage`、`sensor.nas_sys_gpu_usage`、`sensor.nas_sys_uptime_hours`、`sensor.nas_sys_load_avg`
- **存储池信息**：每个池的大小与占用率（池名取挂载点）。
  - `sensor.nas_vol_<池名>_total_gb`
  - `sensor.nas_vol_<池名>_used_pct`
- **汇总实体**：参与汇总的硬盘里，正在转的盘数量与最高温度，方便卡片和自动化直接取用。
  - `sensor.nas_disks_active_count`
  - `sensor.nas_disks_max_temp`

### 工作原理

```
飞牛全部物理盘 -- smartctl -n standby（判休眠、不唤醒）/ hwmon 温度
宿主机 /host  -- /proc/stat /proc/meminfo /etc/fnos-release /vol*（系统信息）
       │ 状态 1s / 温度 10s / 系统 10s
       ▼
采集器 HTTP POST → HA /api/webhook/<Webhook ID>（无令牌）
       │ payload: {node, disks:[...], summary, system, volumes}
       ▼
HA 集成 fnos_collector：
   安装时先在后台验证收到数据 → 再用 SensorEntity + unique_id 建正规实体（进注册表）
       ▼
HA 里的硬盘 / 系统 / 存储池 / 汇总实体 → 供你自己的卡片或自动化取用
```

几个关键点：

- **纯读、单向推送**：采集器只读 NAS 的 sysfs / procfs 和 smartctl，通过一次 HTTP POST 把快照推给 HA webhook；不需要 HA 反向访问 NAS，也不需要令牌。
- **稳定实体绑定**：硬盘统一从 `/dev/disk/by-id` 取物理序列号（WWN/型号）生成实体 ID，不依赖 `sda`/`sdb` 这类会漂移的盘符。
- **休眠保护的判定**：飞牛的盘在 SAT 转换层后，`smartctl -n standby` 不带 `-d` 参数时会输出 `Probable ATA device behind a SAT layer` 且退出码为 0——那只是"命令跑完了"，并非"盘在转"。本方案**只解析输出文字**：只有出现 `Device is in STANDBY state` / `ACTIVE or IDLE state` 这类明确措辞才下结论，休眠盘不会被误判为 active，也不会被读温度唤醒。
- **系统信息采集**：CPU 占用率由 `/proc/stat` 两次采样差值算出；内存占用率取 `/proc/meminfo`；系统版本读 `/etc/fnos-release`；存储池大小/占用率扫 `/vol*` 挂载点。
- **后台验证安装**：添加集成时，集成会临时注册该 webhook 并等待采集器数据，收到才创建配置条目，收不到就报错重填——避免出现一个没有数据的空集成。
