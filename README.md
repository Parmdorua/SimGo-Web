# SimGo Web（Web 控制台增强版）

单容器把 **Quectel EC20 / EC25 等 LTE 模组**的语音和短信接入局域网：`Asterisk 20 + chan_quectel-lts + Web 控制台 + 网页 WebRTC 电话 + PWA / Web Push`。

基于 [myleo1/SimGo](https://github.com/myleo1/SimGo) 2.0（GPL-2.0）构建，在上游已编译好的 Asterisk + chan_quectel 基础镜像之上，增加了完整的 Web 控制台、浏览器接打电话、PWA 主屏应用与系统通知等能力。

## 主要功能

- **语音通话**：SIP 软电话（TLS/SRTP）与浏览器网页电话（WebRTC）；来电/去电、通话计时、振铃与回铃音、自动录音、网页播放/下载录音。
- **短信与联系人**：收发短信、会话查看、未读提示、单条/批量删除、联系人导入。
- **多模组与自动识别**：启动时自动扫描 `/dev/ttyUSB*` 与 UAC 声卡（UAC 走 ALSA 数字音频），生成 `quectel0..3`；无需手写设备号。支持多张 SIM 卡切换，模组启用/停用（飞行模式 + 停驱动）、信号/运营商/型号/固件显示、流量统计、主机网络诊断。
- **通知中心**：来电、未接、短信、模组状态等通知规则；支持 Telegram 机器人、Bark、通用 Webhook、企业微信，以及 **Web App 系统通知（Web Push，VAPID + AES-128-GCM）**。
- **Web 控制台**：底部 4 个标签（拨号 / 最近通话 / 消息 / 仪表盘）；页内登录（30 天签名 Cookie 会话，改密码后旧会话自动失效；API 同时兼容 HTTP Basic）；Web 控制台与核心仅用 Python 标准库，无额外 pip 依赖（`scripts/` 下的通知脚本使用基础镜像自带的 `python3-requests`）。
- **PWA**：可添加到 iPhone / Android 主屏幕独立窗口运行；HTTPS 自签证书首次启动自动生成，并提供 `/simgo-ca.cer` 方便 iPhone 安装信任。

## 目录结构

```
.
├── app/                     Web 控制台与网页电话后端 + 前端静态文件（含 render_config.py）
├── config/                  Asterisk 配置模板（拨号计划、PJSIP、Quectel 驱动、CDR、HTTP）
├── scripts/                 通知与维护脚本（Telegram/Bark/Webhook、录音归档、看门狗、vCard 导入）
├── tests/                   脱敏后的基础单元测试（python -m unittest discover -s tests）
├── .github/workflows/       GitHub Actions：ci.yml（语法检查+单元测试）、docker-publish.yml（构建并推送 GHCR 镜像）
├── docker-compose.yml       部署编排（host 网络，默认拉取 GHCR 镜像）
├── Dockerfile               参考构建文件（FROM ghcr.io/myleo1/simgo:2.0）
├── .env.example             环境变量模板
├── .simgo-archive.conf.example  宿主机录音归档配置示例
├── THIRD_PARTY_NOTICES.md   第三方组件（SIP.js）许可证
├── init-ec20.sh             容器入口初始化脚本（含本地 CA + 服务器证书生成）
└── start.sh                 配置渲染与启动脚本
```

## 环境要求

- Linux 宿主机（NAS / 软路由 / 小主机），Docker Engine + Docker Compose **20.10 及以上**（需要 `device_cgroup_rules`）
- 使用 `network_mode: host`，直接占用宿主机端口；不适合 Windows Docker Desktop 环境
- Quectel EC20 / EC25 等模组通过 USB 接入（含 UAC 声卡）；一张或多张 SIM 卡
- 手机/电脑可访问宿主机的局域网 IP

## 快速开始

### 1. 镜像（默认自动拉取，无需手动获取）

`docker-compose.yml` 默认使用 GHCR 镜像 `ghcr.io/parmdorua/simgo-ec20:latest`，`docker compose up -d` 会自动拉取。镜像由 GitHub Actions 在 `main` 分支更新时用本仓库 `Dockerfile` 分层构建并推送，同时打 `latest` 与版本号 tag（如 `4.4`），**以后升级不需要改 compose**。

离线环境可从本仓库 Releases 下载 `simgo-ec20-4.4.tar`，载入后在 `.env` 里设置 `SIMGO_IMAGE=simgo-ec20:latest` 与 `SIMGO_PULL_POLICY=never`：

```bash
docker load -i simgo-ec20-4.4.tar
```

也可以自行构建（基于上游镜像 `ghcr.io/myleo1/simgo:2.0`）：

```bash
docker build -t simgo-ec20:latest .   # 自行构建时同样需在 .env 设置 SIMGO_IMAGE / SIMGO_PULL_POLICY
```

### 2. 准备配置

```bash
cp .env.example .env
# 按需编辑 .env
```

`.env` 中**必填**的 5 项：

| 变量 | 说明 |
|---|---|
| `PJSIP_EXTEN` | SIP 软电话用户名（不要用中文/空格） |
| `PJSIP_SECRET` | SIP 软电话密码（建议 20 位以上随机串） |
| `LOCAL_NET` | 本机所在局域网段，如 `192.168.1.0/24` |
| `EXTERNAL_MEDIA_ADDRESS` | Asterisk 对外通告的地址，填 NAS 的局域网 IP（或公网 IP / 域名），必须是终端能访问到的地址，否则接通后无声 |
| `WEB_PASSWORD` | Web 控制台登录密码（建议强密码） |

其余变量（端口、录音、Telegram、Web Push 联系地址等）均为可选，详见 `.env.example` 注释与下方配置说明。

### 3. 启动

```bash
docker compose up -d        # 自动拉取最新镜像并启动（compose 已设 pull_policy: always）
docker logs -f simgo        # 查看启动日志（自动识别模组、渲染配置、启动服务）
```

### 4. 访问

- 网页控制台：`http://<NAS_IP>:8088`（页内登录）
- 网页控制台 + 网页电话：`https://<NAS_IP>:8443`（4 个标签：拨号 / 最近通话 / 消息 / 仪表盘）
- 浏览器只允许 HTTPS 使用麦克风。电脑首次打开自签 HTTPS 点「继续前往」；iPhone 需先安装证书：
  1. 手机访问 `http://<NAS_IP>:8088/simgo-ca.cer`（下载的是本地根证书 `ca.pem`）
  2. 设置里安装描述文件
  3. 设置 → 通用 → 关于本机 → 证书信任设置 → 打开完全信任

### TLS 证书说明

首次启动按 `EXTERNAL_MEDIA_ADDRESS` 自动生成两张证书，保存在挂载目录 `./certs/`：

| 文件 | 用途 |
|---|---|
| `ca.pem` / `ca.key` | 本地根 CA（10 年，`CA:TRUE`，只用于签发；`/simgo-ca.cer` 下载的就是它，安装到手机并完全信任） |
| `asterisk.pem` / `asterisk.key` | 服务器证书（`CA:FALSE`、`serverAuth`、SAN 含外部地址、825 天；Asterisk 的 HTTPS/DTLS 使用） |

- 从 4.1 升级：旧的自签证书会自动转为本地 CA（根证书不变，**iPhone 无需重新安装/信任**），再用它重签一张新的服务器证书；旧文件备份为 `*.bak-时间戳`。
- 服务器证书过期或 SAN 变化会自动用本地 CA 重签；支持挂载由正规 CA 签发的服务器证书（满足 `serverAuth`、SAN、未过期且与私钥匹配时原样使用，不会被覆盖）。

## iPhone 主屏幕与 Web App 系统通知

> 系统要求：iOS / iPadOS **16.4 及以上**；必须使用 **HTTPS** 地址，并且**从主屏幕图标启动**（普通 Safari 标签页不支持 Web Push）。

1. iPhone Safari 打开 `https://<NAS_IP>:8443`（先完成上面的证书信任）
2. 分享 → 「添加到主屏幕」
3. **从主屏幕图标启动** → 仪表盘 → 通知设置 → 打开「Web App 通知」→ 允许通知
4. 点「发送测试通知」验证

说明：

- 推送密钥（VAPID）与设备订阅保存在 `./data/settings.json`，重建容器后沿用，无需重新授权。
- 每次推送在 iOS 上只响一声（Web Push 无法自定义铃声或循环响铃）；静音模式/专注模式可能不出声。
- 如果之前添加过旧版主屏图标，请删除后重新「添加到主屏幕」。
- 遇到推送失败 `403 BadJwtToken`：请检查 NAS 系统时间是否准确，以及 `VAPID_SUBJECT` 不能包含 `localhost`（留空默认 `mailto:simgo@example.com`）。

## 配置说明（.env）

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `PJSIP_EXTEN` | 是 | — | SIP 软电话用户名 |
| `PJSIP_SECRET` | 是 | — | SIP 软电话密码 |
| `LOCAL_NET` | 是 | — | 局域网 CIDR，如 `192.168.1.0/24` |
| `EXTERNAL_MEDIA_ADDRESS` | 是 | — | 对外通告地址（NAS 局域网 IP / 公网 IP / 域名） |
| `WEB_PASSWORD` | 是 | — | Web 控制台登录密码 |
| `WEB_USER` | 否 | `admin` | Web 控制台登录用户名 |
| `WEB_PORT` | 否 | `8088` | 控制台 HTTP 端口 |
| `WEB_HTTPS_PORT` | 否 | `8443` | 控制台 HTTPS + 网页电话端口 |
| `AT_PORT` | 否 | 自动识别 | AT 串口回退路径，如 `/dev/ttyUSB2`；通常留空 |
| `ALSA_DEV` | 否 | 自动识别 | ALSA 声卡回退设备，如 `hw:CARD=EC20CEFALG,DEV=0`；通常留空 |
| `REC_FORMAT` | 否 | `wav` | 录音格式：`wav` 或 `wav49` |
| `RECORDING_ENABLED` | 否 | `yes` | 是否自动录音：`yes` / `no` |
| `TG_BOT_TOKEN` | 否 | 空 | Telegram 机器人 Token，留空不启用 |
| `TG_CHAT_ID` | 否 | 空 | Telegram 接收会话 ID |
| `TG_SOCKS5_PROXY` | 否 | 空 | Telegram 访问代理 |
| `WECHAT_WORK_API` / `WECHAT_WORK_TOKEN` / `WECHAT_WORK_TO` | 否 | 空 | 企业微信通知（三项都填才启用） |
| `WEB_SESSION_SECRET` | 否 | 自动生成 | 登录会话签名密钥；留空时保存到 `./data/session.key` |
| `VAPID_SUBJECT` | 否 | `mailto:simgo@example.com` | Web Push 联系地址；不能包含 `localhost` |
| `SIMGO_IMAGE` | 否 | `ghcr.io/parmdorua/simgo-ec20:latest` | 镜像地址；离线用本地 tar 或回滚版本时修改 |
| `SIMGO_PULL_POLICY` | 否 | `always` | 镜像拉取策略；离线部署设为 `never` |

## 端口占用（host 网络）

| 端口 | 协议 | 用途 |
|---|---|---|
| 8088 | TCP | Web 控制台 HTTP（`0.0.0.0`） |
| 8443 | TCP | Web 控制台 HTTPS + 网页电话（`0.0.0.0`） |
| 52060 | TCP | PJSIP over TLS（SIP 信令，`0.0.0.0`） |
| 42077–42126 | UDP | RTP 媒体（`0.0.0.0`） |
| 127.0.0.1:52061 | TCP | Asterisk 内置 HTTP/WebSocket（仅本机回环，网页电话 WS 反向代理） |

## 数据与持久化

| 宿主机目录 | 容器目录 | 内容 |
|---|---|---|
| `./logs` | `/var/log/asterisk` | Asterisk 日志与 CDR（`cdr-csv/Master.csv`，控制台通话记录来源） |
| `./spool` | `/var/spool/asterisk` | 通话录音（`monitor/`） |
| `./certs` | `/etc/asterisk/certs` | 自动生成的 TLS 证书（`ca.pem`/`ca.key` 本地 CA，`asterisk.pem`/`asterisk.key` 服务器证书；旧文件可能留有 `.bak-时间戳`） |
| `./data` | `/var/lib/simgo` | `simgo.db`、`settings.json`（VAPID 密钥/推送订阅/通知规则）、`session.key`、`discovery.log` 等 |

以上目录均在首次启动时自动创建；数据与证书在升级时保留。升级方式（不需要修改 compose）：

- **在线（默认）**：`docker compose pull && docker compose up -d --force-recreate`；群晖 Container Manager 等图形界面里直接点「重新部署」即可。compose 已设 `pull_policy: always`，会自动拉取最新 `latest`；需要回滚时在 `.env` 设 `SIMGO_IMAGE=ghcr.io/parmdorua/simgo-ec20:4.4` 再部署。
- **离线**：`docker load -i simgo-ec20-<版本>.tar` 后 `docker compose up -d --force-recreate`（`.env` 中需设 `SIMGO_IMAGE=simgo-ec20:latest`、`SIMGO_PULL_POLICY=never`）。

升级到 4.2 后已有登录会话会失效一次（会话签名绑定密码指纹），重新登录即可。

## 常见问题

- **网页电话没声音**：检查 `.env` 的 `EXTERNAL_MEDIA_ADDRESS` 是否是手机/电脑实际能访问到的地址；浏览器需通过 `https://` 打开并信任证书。
- **找不到模组**：确认 USB 已接入宿主机且容器挂载了 `/dev`；查看 `docker logs simgo` 的自动识别日志；必要时在 `.env` 填写回退的 `AT_PORT` / `ALSA_DEV`。
- **iPhone 打不开 https://IP:8443**：先按上文安装并信任 `simgo-ca.cer`。
- **iPhone 收不到 Web 通知**：确认已重新「添加到主屏幕」并从图标启动、系统通知权限已允许、非静音/专注模式；在仪表盘点「发送测试通知」查看具体报错。
- **端口冲突**：host 网络下直接占用宿主机端口，可在 `.env` 修改 `WEB_PORT` / `WEB_HTTPS_PORT` 后重建容器。
- **拉不动 GHCR 镜像**：确认 NAS 能访问 `ghcr.io`；必要时为 Docker 配置镜像加速。完全离线时改用 Release 的 `simgo-ec20-<版本>.tar`（`docker load` 后在 `.env` 设 `SIMGO_IMAGE=simgo-ec20:latest`、`SIMGO_PULL_POLICY=never`）。

## 宿主机辅助脚本（可选）

`scripts/` 下除了带进镜像的通知脚本，还有几个在宿主机上手动/定时运行的工具：

- **`vcard_to_csv.py`  通讯录导入**（宿主机需 `python3`）：
  ```bash
  python3 scripts/vcard_to_csv.py [--replace] 联系人.vcf
  # 默认写入 ./spool/contacts.csv；联系人名会自动清洗（逗号、路径分隔符、控制字符等）
  ```
- **`archive-recordings.sh`  录音归档/清理**：先 `cp .simgo-archive.conf.example .simgo-archive.conf` 并填写 `ARCHIVE_DIR` 与保留策略，再安排 cron：
  ```bash
  # 实时监听需宿主机安装 inotify-tools（提供 inotifywait）
  scripts/archive-recordings.sh --watch     # 可放 @reboot
  */5 * * * * /路径/scripts/archive-recordings.sh --scan
  ```
- **`watchdog-quectel.sh`  模组状态看门狗**：通过 `docker exec simgo asterisk -rx ...` 巡检并尝试恢复，告警走 `notify_alarm.py`（需要容器内 `TG_*` 或 `WECHAT_WORK_*`）：
  ```bash
  */2 * * * * /路径/scripts/watchdog-quectel.sh
  ```
  日志在 `logs/watchdog-quectel.log`，状态在 `scripts/.watchdog-state/`（已加入 `.gitignore`）。

## 安全建议

- 修改 `.env` 中的默认密码（`WEB_PASSWORD`、`PJSIP_SECRET` 等），使用强随机值。
- `.env` 含密码与 Token，**不要提交到 Git**；本仓库 `.gitignore` 已排除。
- 默认面向局域网使用，不建议直接暴露到公网；如需远程访问，请在前面加带 HTTPS 的反向代理并配置访问控制。
- 网页接口仍兼容 HTTP Basic 认证，方便脚本/自动化调用；未登录的 API 请求返回 401 JSON；`/ws` 语音信令代理同样要求已登录会话。
- 登录接口连续失败 5 次会按来源 IP 临时锁定（30 秒起指数退避，最长 5 分钟）；修改 `WEB_PASSWORD` 后所有已签发的会话立即失效。
- 拨号计划送进 `System()`/`SHELL()` 的入参做白名单过滤：短信发送方先 `BASE64_ENCODE` 再经 `FILTER`（发往 `sms_hook.py`/`sms_notify.py` 时带 `b64:` 前缀由 Python 解码，保留中文/字母发送方 ID 且原始内容不进入 shell）；短信内容、设备名、来电号码同样白名单过滤；录音文件名做路径穿越清洗。

## 许可证与致谢

- 本项目基于 [myleo1/SimGo](https://github.com/myleo1/SimGo) 2.0 修改，遵循 **GNU General Public License v2.0**（见 `LICENSE`）。
- 基础镜像 `ghcr.io/myleo1/simgo:2.0` 提供 Asterisk 20 与 `chan_quectel-lts`；本项目源码即本仓库内容，随镜像再分发时请保留本声明与许可证。
- 第三方组件（`app/static/sip.min.js`，SIP.js 0.21.1，MIT）的版权与许可证见 `THIRD_PARTY_NOTICES.md`。
- 感谢上游作者及 Asterisk、chan_quectel 等开源项目。

## 免责声明

本项目仅用于自有合法 SIM 卡与设备的语音/短信接入。使用前请确认符合当地法律法规及运营商服务条款，因使用不当造成的后果由使用者自行承担。
