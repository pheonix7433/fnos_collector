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
ghcr.io/pheonix7433/fnos_collector:0.2.7
```

> **v0.2.7 本次修正（网络校准）**：
> - **网络流量校准（重点）**：修复「总流量卡住不动 / 与飞牛面板反向」——旧版用「所有网卡累计字节之和相减」，虚拟网卡增减会污染合计；改为**逐网卡差分、只对两帧都存在的网卡累加速率**，并排除 bond 从属口避免双算。单位由 1024(KiB) 改为 **1000(KB)** 对齐飞牛面板；总流量实体属性新增 `per_interface` 可逐口核对。
> - **CPU 口径可核对**：新增 `CPU_MODE=user`（只算 user 态），配合 `noidle`(默认)/`all` 三种口径；`LOG_LEVEL=DEBUG` 每 30 秒打印一次三口径 Δjiffies，可直接和飞牛资源监控页对比选最接近的口径。公式仍是 `/proc/stat` 真实差值，非估算。
> - **vol00/01/02 彻底删除**：HA 集成端主动从实体注册表移除这三个系统卷的残留实体（重启也不会再出现），即使旧采集器推送也会被拦截。
>
> **v0.2.6 修正**：CPU 去掉 3 秒滑动平均改每秒瞬时值；新增 CPU 温度实体；默认排除 vol00/01/02；网络总流量固定创建；fnOS 前缀改到版本值上；内存附另一口径属性。
>
> **v0.2.5 修正**：CPU 改为「不含 iowait」口径并每秒采样；网络首帧显示 0；存储池按设备号去重；新增「内存大小」实体；实体按 **fnOS NAS / 网络 / 存储 / 硬盘 四个设备** 分组。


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

把仓库里的 `docker-compose.ghcr.yml` 放到 NAS 任意目录，例如 `/docker/fnos_collector`，里面的 `image:` 地址已填好（`ghcr.io/pheonix7433/fnos_collector:0.2.5`），然后：

```bash
cd /docker/fnos_collector
docker compose -f docker-compose.ghcr.yml up -d
docker logs -f fnos_collector
```

> 这条命令直接**拉取现成镜像**，不用 Dockerfile、不用本地构建、不用装 QEMU，amd64 / arm64 飞牛都适用。
>
> 如果你想自己改脚本再构建（开发者用），仓库里还留了 `collector/Dockerfile` + `docker-compose.yml`，用 `docker compose up -d --build` 本地构建即可，见文末"自己构建"一节。

日志开头会看到本机的 Webhook ID（方式 A 自动生成时）、自动发现的硬盘数量，以及系统信息读取方式。**记下这个 Webhook ID，下一步配置集成要用。**

> v0.2.4 起请求带 HMAC 签名防伪造/防重放，签名密钥默认就是 Webhook ID（不用配）。想更强可以两边同时指定一个独立密钥：compose 里填 `WEBHOOK_SECRET`，HA 集成添加时「签名密钥」一栏填同一个值。**采集器镜像与 HA 集成必须都为 v0.2.7**，只升一边会被 401 拒收。

#### 第 2 步：在 HA 安装集成（填入 Docker 上拿到的 ID）

1. 把 `custom_components/fnos_collector/` 整个目录拷到 HA 配置目录的 `custom_components/` 下（没有就新建）。HA 配置目录通常是 `/config`（HAOS / 容器）或 `~/.homeassistant`。
2. 重启 HA。
3. HA → 设置 → 设备与服务 → 添加集成 → 搜索 `fnos_collector`。
4. 粘贴**第 1 步 Docker 日志里拿到的 Webhook ID**；节点前缀保持 `nas`（要和容器的 `NODE` 一致）→ 提交。这个 ID 要和容器里的完全一致（区分大小写、无多余空格）。
5. 集成会在**后台等待采集器数据（最多 25 秒）**：收到数据才添加成功；收不到会提示错误并让你重新填 ID，不会创建空集成。

> 容器已在第 1 步启动，正常这里会立即验证通过。若提示未收到数据，先回第 1 步确认容器日志无报错、两边 ID 完全一致。

#### 第 3 步：确认实体

HA → 设置 → 设备与服务 → 找到 `fnos_collector` 集成 → 点开。实体归到 4 个设备：`fnOS NAS`（系统）、`fnOS 网络`、`fnOS 存储`、`fnOS 硬盘`，点开各设备查看对应实体。也可以在 开发者工具 → 状态 里搜 `nas_disk` / `nas_sys` / `nas_vol` / `nas_net`。

> 采集器超过 90 秒没有任何数据推送时，所有实体会自动变成 `unavailable`（不再显示过期数据）；恢复推送后自动恢复。

### 挂载、安全与通信说明

compose 里挂了三个卷：

| 挂载 | 用途 | 说明 |
|---|---|---|
| `/sys:/sys:ro` | 硬盘 smartctl / hwmon 温度 | 只读 |
| `/:/host:ro` | 系统信息（CPU/内存/系统版本/存储池） | **只读**，容器无法修改宿主文件 |
| `./config:/data` | 持久化自动生成的 Webhook ID | 仅写入自己的配置目录 |

`privileged: true` 是为了让 smartctl 能访问所有块设备（`判断休眠/温度`）并读到 `/dev/disk/by-id` 稳定软链。如果介意特权模式，可以改成 devices 精确映射——但需按自己机器的盘符调整，并保留 `/dev/disk/by-id` 和 `/:/host:ro` 两个挂载。

#### 安全与通信隐患（webhook 主动推送，v0.2.4 已做的防护 + 你要知道的）

这套方案是采集器主动 POST 到 HA 的 webhook，不走 MQTT、不需要 HA 令牌。省事的代价是风险集中在“谁能往这个 webhook 地址发数据”上，下面把隐患、已有防护和对策一次说清：

**① 认证：知道 Webhook 地址就能伪造数据？**
- 隐患：HA 的 webhook 路由本身不鉴权，知道 `http://HA:8123/api/webhook/<ID>` 就能往里推数据（比如伪造硬盘高温去触发你的风扇自动化）。
- 已做（v0.2.4）：每个请求必须带签名头 `X-FNOS-Signature = HMAC-SHA256(密钥, 时间戳 + nonce + 请求体)`，密钥默认就是 Webhook ID（两边天然一致、零配置），也可以用 `WEBHOOK_SECRET` / 集成里的「签名密钥」单独指定。**没带签名或签名不对的请求直接 401 拒收**，没有“放行旧版”的后门。ID 本身是 `fnos_` + 12 位随机 hex（48 bit），猜不出来。
- 注意：**采集器镜像和 HA 集成必须同时是 v0.2.7**——旧版采集器不带签名会被拒（采集器日志提示 401，集成日志写明原因）；只升集成不升镜像，添加集成时会提示“签名校验未通过”。

**② 重放攻击：把抓到的请求原样再发一遍**
- 已做（v0.2.4）：每个请求带 `X-FNOS-Timestamp`（Unix 秒）和一次性随机 `X-FNOS-Nonce`。集成端要求：时间戳必须在 **±120 秒**内；签名必须匹配；同一个 nonce 在 **300 秒**内只能出现一次（内存去重，最多记 4096 条，防刷爆）。过期包、改过的包、同一份数据重放都会被拒。
- 你需要保证的：**飞牛和 HA 的时间同步**（默认开 NTP 就行）。两边时间差超过 2 分钟，合法请求也会被当成“过期”拒收（401），校时完成后自动恢复。

**③ 明文 HTTP**
- 隐患：分机部署（HA 不在 NAS 上）时，Webhook ID、签名头、数据都在局域网里明文传输；同一网段能抓包的人能拿到 ID/密钥，也就能签出合法请求。
- 建议：HA 和飞牛在同一台机器时用 `http://127.0.0.1:8123`，流量走回环不出网卡，没有这个问题；分机部署只在可信的 LAN / VLAN 内使用，**不要把 8123 的 `/api/webhook/` 映射到公网**；确实需要外网访问，就给 HA 套 HTTPS 反向代理（Nginx Proxy Manager / Caddy 等），并在反代上屏蔽 `/api/webhook/` 或只放行固定内网来源 IP。

**④ 无限流 / 无背压**
- 隐患：集成端不限制请求频率和请求体大小，恶意刷请求会消耗少量 CPU/内存（nonce 缓存有上限，不会无限涨）。
- 建议：如果暴露给了反代，在反代层加限流；正常只在内网用不需要额外处理。

**⑤ 容器权限偏高**
- `privileged: true` + `/:/host:ro`：能只读整个宿主机文件系统、访问全部块设备（为了 smartctl 判断休眠/温度）。只拉自己 GHCR 仓库**固定版本 tag** 的镜像（别用 `:latest` 漂移），不用来源不明的镜像。

**⑥ 离线 / 断网时的行为**
- **离线检测（v0.2.4）**：采集器超过 **90 秒**没有推送，集成把所有实体置为 `unavailable`，并在 HA 日志里记一条警告；采集器恢复推送后实体自动恢复。HA 刚启动还没收到首帧时实体同样是 `unavailable`（通常十几秒内就有数据）。
- **退避重试（v0.2.4）**：推送失败（HA 重启/宕机/网络断）时，采集器按 **1s → 2s → 4s → 8s → 16s → 封顶 30s** 指数退避重试；退避期间不阻塞硬盘/系统轮询，恢复后立刻补推最新快照并记一条“已恢复接收”日志。
- **历史缺口**：采集器不缓存历史数据，HA 离线那段时间的曲线不会有，恢复后从最新快照继续（对监控/自动化够用）。
- **采集器挂了**：实体在 90 秒后统一 `unavailable`，不会一直挂着最后一个旧值误导自动化。

**⑦ 怀疑 Webhook ID 泄露**
- 停容器 → 删除 `config/webhook_id`（或改 `WEBHOOK_ID` / `WEBHOOK_SECRET`）→ 重启容器拿新 ID → HA 里删掉集成按新 ID 重新添加。旧地址随旧 ID 一起失效。

### 常见问题

- **添加集成时提示"未收到数据"**：后台验证没通过。确认：①容器已启动且日志无报错；②两边 Webhook ID 完全一致；③ `HA_URL` 正确（同机 `127.0.0.1`、分机填 HA 的 IP）。改好后重新添加集成。
- **HA 里看不到实体/设备**：九成是 Webhook ID 两边不一致（webhook 找不到匹配集成时会静默成功）。在采集器日志核对 webhook 地址，在 HA 集成配置核对 ID；其次检查 `NODE` 两边是否一致。
- **休眠盘状态错误或还有温度**：贴出该盘 `smartctl -n standby` 的输出检查；确认容器是 privileged 模式或有该盘 devices 映射。
- **某盘状态一直不可用**：确认容器能访问该块设备，`docker logs` 搜该盘查看 smartctl 报错。
- **GPU 占用率**：读得到才建实体（AMD 等暴露 `gpu_busy_percent` 的核显/独显）；读不到**不会出现该实体**，也不会有 unavailable 占位。
- **容器开不了自启动 / 飞牛 Docker 界面保存自启动报 unknown error**：这是飞牛 Docker UI 对 compose 托管容器（尤其 host 网络 + 特权模式）改自启动的已知毛病，不是配置错。compose 里已写 `restart: always`，容器本身就会开机自启，UI 那个开关不用管。若一定要用命令确认，SSH 到飞牛执行 `docker update --restart=always fnos_collector` 即可（立刻生效、重启保留）。
- **系统版本显示 unknown / 想手动指定**：采集器自动探测不到 fnOS 版本文件时，`docker-compose.ghcr.yml` 里填 `FNOS_VERSION`（如 `0.9.18`）重启即可。
- **CPU 占用率和飞牛面板有出入 / 波动对不上**：数据来自宿主机 `/proc/stat` 的真实 jiffies 差值（v0.2.6 起已去掉滑动平均，返回每秒瞬时值），不是估算。飞牛面板的 CPU 来自其后端 `busy.all` 字段、公式未公开，社区实测有几种口径；本采集器提供三种，选和飞牛面板最接近的即可：compose 里 `CPU_MODE` 填 `noidle`（默认，`1-(idle+iowait)/total`，与 fnmonitor 对齐飞牛同款）/ `all`（含 iowait，top 口径）/ `user`（只算 user 态）。**校准方法**：把 `LOG_LEVEL` 设为 `DEBUG`，容器日志每 30 秒打印一次三种口径的值和 Δjiffies，和飞牛资源监控页当前值对比，把最接近的那个填进 `CPU_MODE` 重启即可。
- **网络上下行流量和飞牛对不上 / 总流量卡住不动**：v0.2.7 已修。旧版用「所有网卡累计字节之和相减」，虚拟网卡增减会污染合计导致卡住或反向；新版改为逐网卡差分、只对两帧都存在的口累加速率，并排除 bond 从属口。单位从 1024(KiB) 改为 1000(KB) 对齐飞牛面板。若仍对不上，把 `LOG_LEVEL` 设为 `DEBUG` 看每个物理网卡的 Δrx/Δtx，或在 HA「总上行/下行流量」实体属性里看 `per_interface` 逐口核对。飞牛「网络」卡片是脉冲式瞬时图，瞬时值本就会跳，逐口速率对得上即可。
- **内存占用和内存大小略有出入**：内存大小按 MemTotal 换算 GiB（1 GiB=1024 MiB），飞牛面板可能按 GB（1 GB=1000 MB）显示，所以数字会差几个百分点，属正常。占用率默认「应用占用」`total-free-buffers-cached`（对齐飞牛面板）；「内存占用率」实体的属性里有「另一口径占用率」（MemAvailable 口径）可直接对比，也可用 `MEM_MODE: "available"` 切换主口径。
- **改了 Webhook ID**：HA 集成不支持直接改 ID，删掉重新添加；采集器同步改 `WEBHOOK_ID` 并重启。用自动生成的 ID 则不用管（存 `/data/webhook_id`，重启不变）。
- **实体全部变成 `unavailable`**：采集器超过 90 秒没推送。依次查：①`docker ps` 看 `fnos_collector` 容器是否在跑；②`docker logs --tail 50 fnos_collector` 看是否有 401/连接失败；③HA 日志搜「fnOS 采集器」。恢复推送后会自动变回正常。
- **采集器日志报 401 / 添加集成提示“签名校验未通过”**：签名没对上。确认三点：①采集器镜像和 HA 集成都已升级到 v0.2.7（旧镜像不带签名头必被拒）；②两边 Webhook ID 完全一致；③如果配了 `WEBHOOK_SECRET`，集成里的「签名密钥」要填同一个值（没配则都留空，自动用 Webhook ID 当密钥）。另外检查飞牛和 HA 的时间是否相差超过 2 分钟（开启 NTP）。
- **休眠盘状态一直显示 `unknown`**：看采集器日志 `docker logs fnos_collector | grep 未能明确判定` 会打印该盘 smartctl 的原始输出；再对照 `docker exec fnos_collector smartctl -n standby /dev/sdX` 的输出排查（盘符可在采集器启动日志的发现列表里看到）。

### 自己构建 / 修改脚本

Dockerfile 用 `COPY` 把 `nas_fan_collector.py` 放进镜像，主进程直接 `python /app/nas_fan_collector.py`。改脚本后不用再动 Dockerfile，直接重新 build：

```bash
cd collector
docker compose build --no-cache
```

> 旧版曾把脚本 base64 内嵌到 Dockerfile 的 CMD 里。v0.2.5 脚本增大后，那一行超过 buildx 的 65535 字节上限，构建阶段直接失败（`dockerfile line greater than max allowed size of 65535`），因此改为 COPY。顺带免去了每次改脚本都要重生成 base64、还容易和脚本失配的麻烦。

改了 HA 集成的 Python 文件后，在 HA 里重载集成（设置 → 设备与服务 → 该集成 → 重新加载）或重启 HA 生效。

镜像基于 `python:3.12-alpine`（Docker Hub 官方源），由 GitHub Actions 构建后推到 GHCR。普通用户直接拉 GHCR 现成镜像即可，不经过 Docker Hub。只有你在飞牛本地自行构建时，才可能需要把 Dockerfile 里的 `FROM` 临时改成 `docker.m.daocloud.io/library/python:3.12-alpine` 这类国内源。

### 维护者：发布镜像到 GHCR（给用户拉的那份）

仓库里已带 `.github/workflows/build-image.yml`，会自动构建 amd64 + arm64 多架构镜像并推送到 GHCR。维护者只需：

1. 仓库 Settings → Actions → General → Workflow permissions 选 **Read and write**。
2. 打 tag 推送（Dockerfile 不用动）：
   ```bash
   git tag v0.2.7 && git push origin v0.2.7
   ```
   Actions 自动跑完即产出 `ghcr.io/pheonix7433/fnos_collector:0.2.7` 和 `:latest`。
   若该 tag 已推送过、之后又改了代码，不必强推 tag——在 Actions 页面点「Run workflow」，分支选 `main`，`version` 填 `0.2.7` 手动跑一次即可覆盖同版本镜像。
3. 到仓库 Packages 页把该 package 可见性设为 **Public**，别人才能免登录 `docker pull`。
4. 把 `docker-compose.ghcr.yml` 里的 `image:` 地址改成你的实际 GHCR 地址，随仓库一起发布。

---

## 主要功能与原理

### 主要功能

采集器向 HA 推送四类数据，全部由集成创建、带 `unique_id`、进实体注册表（UI 可改名/归类/禁用）：

- **硬盘状态与温度**：自动发现 NAS 上所有物理盘，逐块上报状态（`active`/`idle`/`standby`/`sleep`）和温度。实体 ID 绑定硬盘序列号，盘符漂移不错位。休眠盘只报状态、不读温度（避免唤醒）。
  - `sensor.nas_disk_<序列号>_state`
  - `sensor.nas_disk_<序列号>_temp`
- **`fnOS NAS` 设备 · 系统运行信息**：系统版本（状态值形如 `fnOS 0.9.18`，带升级提示）、运行状态、CPU / 内存 / GPU 占用率、CPU 温度、内存大小、运行时长。
  - `sensor.nas_sys_version`、`sensor.nas_sys_status`、`sensor.nas_sys_cpu_usage`、`sensor.nas_sys_mem_usage`、`sensor.nas_sys_uptime_hours`、`sensor.nas_sys_mem_total_gb`（内存大小 GB）
  - `sensor.nas_sys_cpu_temp`（**CPU 温度 °C**，读不到时显示 unknown；从 thermal_zone / hwmon 读取）
  - `sensor.nas_sys_gpu_usage`（**仅当采集器读得到 GPU 占用时才创建**，读不到就不显示）
- **`fnOS 网络` 设备 · 网络流量**：系统总上下行 + 各物理网口上下行（单位 kB/s，属性里带 bytes/s 和 Mbps；自动过滤 lo / docker / veth / br- 等虚拟网口）。
  - `sensor.nas_net_total_rx` / `sensor.nas_net_total_tx`、`sensor.nas_net_<网口>_rx` / `..._tx`
- **`fnOS 存储` 设备 · 存储池信息**：每个池的大小与占用率（池名取挂载点）。
  - `sensor.nas_vol_<池名>_total_gb`
  - `sensor.nas_vol_<池名>_used_pct`
- **`fnOS 硬盘` 设备 · 硬盘状态与温度 + 汇总**：每块物理盘的状态与温度；参与汇总的硬盘里正在转的盘数量。
  - `sensor.nas_disk_<序列号>_state`、`sensor.nas_disk_<序列号>_temp`
  - `sensor.nas_disks_active_count`

### 工作原理

```
飞牛全部物理盘 -- smartctl -n standby（判休眠、不唤醒）/ hwmon 温度
宿主机 /host  -- /proc/stat /proc/meminfo /etc/fnos-release /vol*（系统信息）
       │ 状态 1s / 温度 10s / 系统 10s
       ▼
采集器 HTTP POST → HA /api/webhook/<Webhook ID>（带 HMAC 签名 + 时间戳 + nonce）
       │ payload: {node, disks:[...], summary, system, volumes}
       ▼
HA 集成 fnos_collector：
   安装时先在后台验证收到数据 → 再用 SensorEntity + unique_id 建正规实体（进注册表）
       ▼
HA 里的 系统 / 网络 / 空间 / 硬盘 四类实体 → 供你自己的卡片或自动化取用
       （采集器 90 秒无数据 → 全部实体 unavailable，恢复后自动恢复）
```

几个关键点：

- **纯读、单向推送**：采集器只读 NAS 的 sysfs / procfs 和 smartctl，通过一次带签名的 HTTP POST 把快照推给 HA webhook；不需要 HA 反向访问 NAS，也不需要令牌。每次请求带 HMAC-SHA256 签名、时间戳、一次性 nonce，HA 端做时间窗（±120s）+ nonce 去重（300s）校验，防伪造、防重放；推送失败按指数退避重试（封顶 30s）；90 秒无数据由集成把实体置为 `unavailable`。
- **稳定实体绑定**：硬盘统一从 `/dev/disk/by-id` 取物理序列号（WWN/型号）生成实体 ID，不依赖 `sda`/`sdb` 这类会漂移的盘符。
- **休眠保护的判定（v0.2.4 加固）**：飞牛的盘在 SAT 转换层后，`smartctl -n standby` 不带 `-d` 参数时会输出 `Probable ATA device behind a SAT layer` 且退出码为 0——那只是"命令跑完了"，并非"盘在转"。现在依次尝试：sysfs（只认明确的 active/idle/standby/sleep 值）→ `smartctl -n standby` 三种变体（不带 `-d` / `-d sat` / `-d ata`，兼容各版本措辞 `STANDBY mode`、`STANDBY (OS) mode`、`SLEEP mode`、`ACTIVE or IDLE mode`，退出码 0 且输出磁盘信息段也视为在转）→ `hdparm -C` 兜底。三种都判不出时才会是 `unknown`，并把原始输出写进采集器日志（`docker logs fnos_collector | grep 未能明确判定`）方便排查。休眠盘绝不会被读温度唤醒；启动时读序列号/型号也改为优先读 sysfs（`vpd_pg80` / NVMe `serial`），不再一启动就用 `smartctl -i` 把休眠盘唤醒。
- **系统信息采集**：CPU 占用率默认 `1-(idle+iowait)/total`（**不含 iowait**，与 fnmonitor 对齐飞牛同款），返回每秒瞬时值（`CPU_MODE` 可切 `all` 含 iowait / `user` 只算 user 三口径，DEBUG 日志可逐口径核对飞牛面板）；CPU 温度从 thermal_zone / hwmon 读合理最大值；内存占用率默认按「应用占用」口径 `total-free-buffers-cached`（对齐飞牛系统管理页，可用 `MEM_MODE=available` 切回 MemAvailable，属性里附另一口径对比）；**系统版本只读 fnOS 自身版本文件**（多候选路径探测，读不到用 `FNOS_VERSION` 兜底，绝不回退显示底层 Debian 版本）；存储池大小/占用率扫 `/vol*`，默认排除 vol00/vol01/vol02 系统卷；流量读 `/proc/net/dev`，**v0.2.7 逐网卡差分累加、排除 bond 从属口，按 1000 进制 KB/s 对齐飞牛面板**（v0.2.6 用总量相减 + 1024 进制，虚拟口增减时合计会卡住/反向）。
- **后台验证安装**：添加集成时，集成会临时注册该 webhook 并等待采集器数据，收到才创建配置条目，收不到就报错重填——避免出现一个没有数据的空集成。
