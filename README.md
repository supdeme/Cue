# Cue

**想看电影？Cue 一下就好 —— 在豆瓣点一下「想看」，或按一下 iPhone 侧键，自动把 4K / 杜比视界原盘收进你的私人海报墙。**

[两分钟启动](#两分钟零门槛启动) · [工作流与双模式](#工作流与双模式架构) · [iPhone 侧键识屏](#iphone-侧键识屏自动入库) · [用你自己的 AI 自由改造](#用你自己的-ai-自由改造) · [常见问题](#常见问题)

![Cue — 3D 弧形海报流主舞台与移动端同步界面](./docs/assets/hero-cue-live.webp)

---

## 为什么做 Cue

很多传统 NAS 家庭影院教程，最后都会把只想下班安安静静看部高码率 4K 电影的普通人逼成网络运维：到处求 PT 站邀请码、月底凑上传量考核保号、维护隔三差五报错失效的 Jackett / Prowlarr 索引器、配置三天掉一次 Cookie 的自动化容器，再装一层 CloudDrive2 挂载网盘。

**Cue 把中间所有反人类的运维环节一次性砍掉：**

- **开箱即搜，免邀请码免配索引器**：打开只留 120Hz 物理弹簧 3D 弧形海报舞台与一条搜索栏。内置公开检索网关直出 `4K UHD`、`REMUX 无损`、`杜比视界`、`全景声` 结构化去重片源；进阶老玩家也可在高级设置里随时切换为自己的私有 AList / JSON 源。
- **豆瓣「想看」零心智追更**：粘贴你的豆瓣主页（首次同步仅建立历史基线，绝不误下老片），之后手机刷豆瓣随手点一下「想看」，后台自动捕获新增条目并推送最高画质版本入库。
- **115 原生扫码直连（免装 CloudDrive2）**：手机 115 App 扫一下码即可自动创建离线下载任务，配合飞牛影视（fnOS）、Infuse、Jellyfin 或 Plex 自动刮削出中文海报墙、演职员简介与字幕，客厅电视、投影仪、iPad 点开秒播。
- **无 NAS / 无网盘同样能用**：一键切换为「纯复制磁力」模式，界面零网盘噪点，直接输出去重后的高清磁力链喂给本地 qBittorrent、Aria2 或迅雷。

---

## 工作流与双模式架构

```mermaid
flowchart LR
    subgraph INPUT["日常零门槛触发入口"]
        I1["豆瓣点一下「想看」"]
        I2["iPhone 侧键 / 敲击背面识屏"]
        I3["Cue 3D 海报舞台直搜"]
    end

    subgraph CORE["Cue 本地引擎 (:8766 · 本机加密存储)"]
        C1["内置检索接口 / 自定义私有源"]
        C2["4K / 杜比视界 / 原盘优选与 InfoHash 去重"]
    end

    subgraph OUT_A["路线 A：全自动海报墙秒播（推荐）"]
        A1["115 网盘原生扫码离线入库（免 CD2）"]
        A2["飞牛影视 fnOS / Infuse / Emby / Jellyfin 自动刮削"]
        A3["电视 / 投影 / 平板 / 手机 4K 秒播"]
    end

    subgraph OUT_B["路线 B：无 NAS / 本地硬盘直下"]
        B1["纯复制磁力模式 / 一键拉起 qBittorrent"]
    end

    INPUT --> CORE
    CORE --> OUT_A
    CORE --> OUT_B
```

---

## 两分钟零门槛启动

### 1. macOS / Linux 一行启动（免装 Docker、免配 Python）

打开系统「**终端（Terminal）**」，粘贴回车即可自动配齐独立运行环境并弹出交互网页：

```bash
# 国内高速直连（免代理，推荐）
curl -fsSL https://cue.mukicheung.com/install.sh | bash

# GitHub 官方源
curl -fsSL https://raw.githubusercontent.com/Mukicheung/Cue/main/scripts/install.sh | bash
```

> 也可直接从右侧 [Releases](https://github.com/Mukicheung/Cue/releases/latest) 下载 `Cue-Mac.zip` 解压双击 `Cue-Mac.command` 启动。

### 2. Windows 一行启动（免装 Docker、免配 Python）

打开「**PowerShell**」，粘贴回车即可自动准备绿色环境并唤起浏览器：

```powershell
irm https://cue.mukicheung.com/install.ps1 | iex
```

> 也可从右侧 [Releases](https://github.com/Mukicheung/Cue/releases/latest) 下载纯英文脚本 `Cue-Windows.bat` 双击运行。

### 3. 飞牛 NAS（fnOS · 推荐 24 小时常驻）

无需克隆代码，打开飞牛桌面「**Docker → Compose → 新增项目**」，粘贴以下配置（或 [`docker-compose.fnos.yml`](./docker-compose.fnos.yml)）点启动即可（国内家庭宽带免代理直拉双架构镜像）：

```yaml
services:
  cue:
    image: cue.mukicheung.com/mukicheung/cue:latest
    container_name: cue
    restart: unless-stopped
    ports:
      - "8766:8766"
    environment:
      - TZ=Asia/Shanghai
    volumes:
      - cue-data:/data

volumes:
  cue-data:
```

### 4. 群晖 DSM / 极空间 / Unraid / 通用 Docker（x86_64 & ARM64）

任何装有 Docker 的 NAS、软路由、N100 小主机或 Linux 云服务器均可直接运行：

```bash
docker run -d \
  --name cue \
  --restart unless-stopped \
  -p 8766:8766 \
  -e TZ=Asia/Shanghai \
  -v cue-data:/data \
  cue.mukicheung.com/mukicheung/cue:latest
```

> 海外网络也可将镜像地址替换为 GitHub 官方容器源 `ghcr.io/mukicheung/cue:latest`。启动后浏览器访问 `http://你的设备IP:8766`（本机访问 `http://127.0.0.1:8766`）。

---

## 核心界面与首次两步配置

### 高清去重检索与画质标签解析

输入片名或点击中心海报，自动解析 `4K UHD`、`REMUX 无损`、`杜比视界`、`全景声`、`中文字幕` 标签与文件体积，支持按 `4K` / `1080P` 一键筛选：

![Cue 4K 高清片源结构化检索界面](./docs/assets/preview-search-4k.webp)

### 首次打开只需配两步

1. **绑定豆瓣「想看」**：粘贴你的豆瓣个人主页链接（支持网页 URL、手机豆瓣 App 分享整段文本或纯数字 ID），也可先跳过随时在设置里开启。
2. **选择影片去向**：
   - **有 115 网盘**：点击「扫码绑定 115」，打开手机 115 App 扫一扫并选定存放文件夹（默认 `/Cue影音`），再将该目录挂载到飞牛影视或 Infuse 即可全自动刮削播放。
   - **无网盘 / 纯本地**：切换为「纯复制磁力」模式，零网盘配置直接开用。

![Cue 本地设置与双模式引导](./docs/assets/preview-settings-setup.webp)

---

## iPhone 侧键识屏自动入库

刷短视频、看影评文章或朋友聊天截图看到感兴趣的电影画面时，无需切出去打字搜片：

1. 在同一局域网下用 iPhone Safari 打开 `http://你的设备局域网IP:8766`；
2. 点击右上角「**设置 → iPhone 侧键识屏入库**」安装已签名的官方快捷指令（或从 [Releases](https://github.com/Mukicheung/Cue/releases/latest) 获取 `Cue.shortcut`）；
3. 将该快捷指令绑定到 **iPhone 操作按钮（Action Button）** 或「辅助功能 → 触控 → **轻点背面两下**」。

此后在任意画面按一下侧键，自动完成截屏识片并推送回你的 Cue 队列收好 4K 资源。

---

## 用你自己的 AI 自由改造

Cue 采用极简纯 Python（FastAPI + SQLite + 原生无构建前端）架构，仓库根目录已附带完整模块契约 [`AGENTS.md`](./AGENTS.md)。你可以直接把整个仓库拖进 **Antigravity / Cursor / Claude Code / Codex**，粘贴下面任意一段提示词，几分钟改造成完全贴合你习惯的私人影院：

- **改造方向 1：历史豆瓣高分片归档 + AI 口味反推扩充影库**
  > `请阅读 AGENTS.md 与 cinebridge/connectors.py 中的 DoubanSource，帮我扩展一个豆瓣「看过」片单同步模式：自动抓取我打过 3 星及以上的历史电影归档入库，并调用大模型 API 根据我的五星片单风格每周反推 5 部冷门高分电影加入待审队列。`

- **改造方向 2：一键 Follow 常看豆瓣影评大 V**
  > `请阅读 AGENTS.md 与 cinebridge/engine.py，帮我在设置页增加一个「Follow 豆瓣博主」列表：支持填入多个豆瓣大 V 的主页 ID，后台定时监测他们新标记 4 星及以上的电影并自动同步进我的 4K 入库队列。`

- **改造方向 3：直连本地 qBittorrent / Aria2 或飞书、Telegram 通知**
  > `请阅读 AGENTS.md 中 downloader_factory 的扩展约定，帮我新增一个 qBittorrent WebUI 下载器连接器（替代纯复制磁力手动粘贴），并在每次 4K 影片自动入库完成时通过 Webhook 推送一条海报通知到我的飞书 / Telegram 机器人。`

---

## 常见问题

- **家里宽带没有公网 IP，能自动监测豆瓣「想看」吗？**
  完全可以。Cue 采用本地主动出站轮询机制，纯内网运行无需公网 IP、无需内网穿透或路由器端口映射。
- **首次填入豆瓣主页，会把几年前点的几百部「想看」一口气全下载爆盘吗？**
  不会。首次绑定只会静默建立当前历史片单基线（支持 1,500+ 条超长片单分页对齐），只有绑定**之后**你新点「想看」的电影才会触发自动入库；历史旧片可在「我的片单」里按需手动点选。
- **电脑合盖休眠后还会后台自动追更吗？**
  电脑休眠期间后台轮询会暂停，唤醒后自动补齐期间新增的豆瓣「想看」。如需 24 小时全天候无感入库，推荐跑在常开的 Mac mini、N100 小主机或飞牛 / 群晖 NAS 上。
- **Apple TV / Infuse / Jellyfin / Plex 可以接这套片库吗？**
  可以。Cue 负责「自动发现 + 选最优 4K 源 + 推入存储目录」，末端刮削与播放层完全解耦，飞牛影视、Infuse、Emby、Jellyfin、Plex 任选你最顺手的一套指向同一存放目录即可。
- **遇到网络或报错怎么排查最快？**
  点击右上角「**设置 → 高级设置与 AI 排障 → 复制诊断给 AI**」，会自动生成一份剔除所有 Cookie、密码与令牌的脱敏诊断 JSON，直接粘贴给任意 AI 即可秒定位。

---

## 隐私与安全

- 所有 115 登录态、私有源凭据与观影记录 `100%` 仅保存在你自己的设备本地数据目录（默认 `~/.local/share/cinebridge` 或容器 `/data`），并使用本机生成的随机密钥经 `Fernet (AES-128-CBC + HMAC-SHA256)` 加密落盘。
- 零遥测、零个人数据上传、不捆绑任何第三方付费服务。安全策略详见 [`SECURITY.md`](./SECURITY.md)。

## 免责声明

- **技术中立工具定位**：Cue 是一款运行于用户自有设备上的开源本地媒体库自动化管理工具，不提供任何在线播放或公共搜索网站，亦不托管、不存储、不制作、不分发任何音视频文件或种子文件。
- **第三方索引与用户责任**：检索功能仅作为客户端网络协议转换接口，所有检索结果均源自第三方公开网络索引，项目开发者不对任何第三方内容的来源、完整性或合法性背书。
- **合法合规使用**：本软件仅供个人技术学习与研究，以及管理用户本人合法享有著作权或属于公有领域（Public Domain / Creative Commons）的媒体内容。严禁将本软件用于任何商业用途或侵犯他人知识产权的行为，因不当使用产生的一切法律责任均由使用者自行承担。请尊重知识产权，支持正版影视作品。

## License

基于 [MIT License](./LICENSE) 开源。架构与网关协议文档详见 [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) 与 [`docs/CLOUD-GATEWAY.md`](./docs/CLOUD-GATEWAY.md)。
