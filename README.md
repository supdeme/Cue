# Cue · 想看电影？Cue 一下就好

在豆瓣点一下「想看」，或按一下 iPhone 侧键，自动收 4K / 1080P 高清片。

- **有 115 网盘 + 飞牛影视**：打开手机 115 App 扫一下码，指定网盘目录，后面豆瓣点想看、手机侧键识屏或站内搜片全部自动离线入库，飞牛影视自动刮削海报墙，电视 / 投影仪 / 手机直接秒播 4K。无需安装 CloudDrive2。
- **没有 NAS / 没有 115**：切换为「纯复制磁力」模式，界面零网盘噪点，搜片和豆瓣追更都直接出高清磁力链，一键复制或唤起本机下载器。

## 两分钟零门槛启动

### 方式一：Mac / Linux 一行启动（免装 Docker、免装 Python）

打开「终端（Terminal）」粘贴回车，自动配齐独立运行环境并弹出浏览器：

```bash
# 国内高速直连（免代理，推荐）
curl -fsSL https://cue.mukicheung.com/install.sh | bash

# GitHub 官方源
curl -fsSL https://raw.githubusercontent.com/Mukicheung/Cue/main/scripts/install.sh | bash
```

如果已下载本仓库压缩包，在 Mac 上也可直接双击 [`scripts/Cue-Mac.command`](scripts/Cue-Mac.command)（或从 Releases 下载 `Cue-Mac.zip` 解压双击）。

### 方式二：Windows 一行启动（免装 Docker、免装 Python）

打开「PowerShell」粘贴回车，自动准备绿色运行环境并弹出浏览器：

```powershell
irm https://cue.mukicheung.com/install.ps1 | iex
```

如果已下载本仓库压缩包，解压后直接双击 [`scripts/Cue-Windows.bat`](scripts/Cue-Windows.bat)（也可从 Releases 单独下载 `Cue-Windows.bat` 双击自动安装）。

### 方式三：飞牛 NAS（fnOS，推荐 24 小时挂机）

无需下载代码仓库，直接打开飞牛「**Docker → Compose → 新增项目**」，把下面配置（或 [`docker-compose.fnos.yml`](docker-compose.fnos.yml)）粘贴进去点启动即可（国内家庭宽带免代理直拉）：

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

启动后浏览器打开 `http://你的设备IP:8766`（本机打开 `http://127.0.0.1:8766`）。

## 首次打开只需配两步

1. **监测豆瓣**：粘贴你的豆瓣个人主页链接（支持网页链接、手机豆瓣 App 分享整段文案或数字 ID），也可先跳过随时在设置里填。
2. **选影片去向**：
   - 有 115：点「扫码绑定 115」，用 115 App 扫一扫，选好保存目录（默认 `/Cue影音`），点完成。
   - 没 115：切到「纯复制磁力」，点进入即可。

## iPhone 侧键（Action Button）识屏自动入库

在同一个局域网下用 iPhone Safari 打开 `http://你的设备局域网IP:8766`，进入右上角「**设置 → iPhone 侧键识屏入库**」点击下载官方已签名快捷指令（或直接从 Releases 下载 `Cue.shortcut`），按提示填入你的 Cue 局域网地址并绑定到 iPhone 操作按钮或轻点背面。刷到任何电影画面按一下即可自动识别片名并入库 115。

## 遇到问题怎么办

点击「**设置 → 高级设置与 AI 排障 → 复制诊断给 AI**」，Cue 会自动生成一份不含密码、Cookie 和令牌的脱敏诊断 JSON，直接发给任意 AI 助手即可快速定位解决。

## 隐私与安全

- 所有 115 登录态、片源令牌与历史记录全部保存在你自己的设备数据目录中，并通过本地密钥加密落盘。
- 不上传任何个人数据，不内置第三方付费源，完全免费开源。

## 免责声明

- **技术中立工具定位**：Cue 是一款运行于用户自有设备上的开源本地媒体库自动化管理工具，不提供任何在线播放或公共搜索网站，亦不托管、不存储、不制作、不分发任何音视频文件或种子文件。
- **第三方索引与用户责任**：检索功能仅作为客户端网络协议转换接口，所有检索结果均源自第三方公开网络索引，项目开发者不对任何第三方内容的来源、完整性或合法性背书。
- **合法合规使用**：本软件仅供个人技术学习与研究，以及管理用户本人合法享有著作权或属于公有领域（Public Domain / Creative Commons）的媒体内容。严禁将本软件用于任何商业用途或侵犯他人知识产权的行为，因不当使用产生的一切法律责任均由使用者自行承担。请尊重知识产权，支持正版影视作品。
