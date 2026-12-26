# B站动态固定推送（AstrBot 插件）

参考 [Akokk0/bilibili-notify](https://github.com/Akokk0/bilibili-notify)（MIT）裁剪重写的**纯 Python** AstrBot 插件：**只定时轮询指定 UP 主的 B 站日常动态，渲染成卡片图片，主动推送到固定群聊 / 私聊**。

不包含参考项目的直播监控、Superchat/上舰、AI 总结/女仆聊天、数据统计、Web Dashboard、Node sidecar 或第三方平台拓展。

## 功能与特点

- **纯 Python 零 Node 依赖**：无需安装 Node.js ≥24、无需启动 sidecar、无需 Chromium / Puppeteer。
- **动态卡片渲染成图**：使用 Pillow 本地绘制卡片图片（昵称 / 大会员标识、头像、相对发布时间文案、富文本高亮与表情图、话题、图集九宫格 + 动图角标、视频封面卡 + 时长 + 播放弹幕数据、专栏标题摘要、转发内嵌卡片、预约/商品等附加块、充电专属与已删提示、互动数与原动态链接）。
- **固定会话主动推送**：支持配置固定 `unified_msg_origin` 列表，也支持在目标群/私聊里发一条 `/bili_dynamic bind` 自动绑定。
- **基线与去重**：每个 UP 独立记录已见动态 ID（持久化在 AstrBot 插件数据目录），首次默认只建基线不刷历史；后续新动态按发布时间正序推送；内置单轮条数上限防刷屏。
- **风控友好**：使用浏览器 TLS/HTTP 指纹（`curl_cffi`）+ WBI 签名 + 反风控参数请求空间动态接口；遇到 `-352` / HTTP 412 / 限流空列表自动有限重试、轮换会话指纹，外层轮询带指数退避；支持填写 Cookie 提升稳定性。

## 安装

插件仓库：https://github.com/umeabc/astrbot-plugin-bili-dynamic

1. 在 AstrBot WebUI「插件 → 安装插件」中填入仓库地址 `https://github.com/umeabc/astrbot-plugin-bili-dynamic` 在线安装，或把本仓库克隆/打包成 zip 上传到 `data/plugins/astrbot_plugin_bili_dynamic`（解压后确保目录根下有 `main.py` 与 `metadata.yaml`）。
2. AstrBot 会自动安装 `requirements.txt` 中的依赖（`curl_cffi`、`Pillow`）。如未自动安装，在 AstrBot 运行环境执行：
   ```bash
   pip install -r requirements.txt
   ```
3. 重载/启用插件。插件会起一个后台轮询任务，卸载或重载时会自动取消任务并释放网络会话。

> 字体：Windows 自动使用微软雅黑；Linux 会依次查找系统 CJK 字体与 AstrBot 的 `data/font.ttf`。如果都没有（例如默认 Docker 镜像无中文字体），插件会**自动下载开源思源黑体 / Noto Sans SC**（常规+粗体）并缓存在插件数据目录 `fonts/` 下（首次下载约 30MB，优先走国内清华 TUNA 镜像，备用 Cloudflare 节点 `testingcf.jsdelivr.net` 与 jsDelivr 其他节点，后续不再下载）。若仍不通，可在 WebUI `font_path` 指定任意 ttf/ttc/otf 中文字体文件，或执行 `apt install fonts-noto-cjk`。

## 快速配置（3 步）

1. **填订阅 UID**：在 AstrBot WebUI 打开本插件配置，在 `uids` 列表里填入要订阅的 UP 主 UID（如 `2`、`546195`，也支持直接粘贴空间链接）。
2. **设推送目标**（二选一，可混用）：
   - **推荐**：进入想接收推送的 QQ 群 / 私聊，发送：
     ```
     /bili_dynamic bind
     ```
     会自动把当前会话的 `unified_msg_origin` 写入插件持久化状态，无需手动查群号。
   - 或在 WebUI 配置 `push_targets` 列表手动填，格式如：
     `aiocqhttp:GroupMessage:123456789`（`平台ID:消息类型:会话ID`）。
3. **测试出图与推送**：在聊天里发送（建议先发 `/bili_dynamic bind` 绑定当前会话再测试）：
   ```
   /bili_dynamic test 2
   ```
   机器人会拉取 UID `2` 最新一条动态，渲染成卡片图发到当前会话。

> **首次轮询行为**：默认首次只建立基线（把当前已有动态标记为已读），之后 UP 发新动态才会推送。如果想装好后立刻收到最新几条，把 `push_existing_on_start` 打开（会按 `max_push_per_round` 上限补推）。

## 指令一览

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/bili_dynamic` 或 `/bili_dynamic status` | 所有人 | 查看订阅 UID、推送目标、轮询间隔与最近一轮状态 |
| `/bili_dynamic help` | 所有人 | 查看帮助 |
| `/bili_dynamic bind` | 管理员* | 绑定当前群聊/私聊为固定推送目标 |
| `/bili_dynamic unbind` | 管理员* | 取消当前会话的指令绑定（配置 `push_targets` 里的目标不受影响） |
| `/bili_dynamic test [UID]` | 管理员* | 立即拉取指定 UID（默认第一个订阅 UID）最新动态渲染成图回复到当前会话 |
| `/bili_dynamic check` | 管理员* | 立即执行一轮订阅检查（按去重规则推新，不会重复推已见动态） |

\* 受插件配置 `admin_only`（默认 `true`）控制。

## 配置项说明

- `uids`：UP 主 UID 列表。
- `push_targets`：额外固定推送目标（完整 UMO 字符串）。与 `bind` 绑定的目标自动合并去重。
- `poll_interval_seconds`：轮询间隔秒数，默认 `120`，代码下限 `30`。订阅较多建议 `120~300`。
- `cookie`：可选但**强烈建议填写**。填浏览器登录 B 站后的 Cookie 字符串（包含 `SESSDATA`、`bili_jct` 等），WebUI 中以密码框显示。填写后能显著减少游客限流。
- `include_forward`：是否推送转发动态（默认开启）。
- `push_existing_on_start`：首次运行是否补推最新动态（默认关闭）。
- `max_push_per_round`：单轮每个 UP 最多推送条数，默认 `5`。
- `card_width` / `max_text_lines`：卡片宽度与正文最大行数。
- `font_path`：自定义中文字体路径。
- `admin_only`：管理指令是否仅管理员可用。
- `append_link_text`：在卡片图片后附带一行可点击的原动态链接文本。

## 常见问题

- **为什么提示 `-352` 或“连续返回空动态列表”？**
  B 站对未登录的游客请求和单 IP 高频请求有较强风控，部分共享机房/家庭宽带 IP 匿名额度尤其紧。插件遇到限流会自动退避（下一轮间隔按 2x、4x 增长，最高 6 倍），恢复后自动降回正常间隔。
  建议：① 在 `cookie` 里填入一个登录账号的 Cookie；② 把 `poll_interval_seconds` 调大到 120~300 秒；③ 不要在短时间内频繁手动 `check`。
- **QQ 官方机器人主动推送说明**
  新版 AstrBot（v4.30+）的 `qq_official` 适配器支持 `send_by_session`：私聊（C2C）可直接主动推送，群聊主动推送需要机器人所在群已开启主动消息权限（或会话缓存过 `msg_id`）。图片对群/私聊走 base64 上传 QQ 媒体接口；对 QQ 频道子频道插件会自动改用本地文件路径（`file_image`）发送以兼容频道路径。
- **隔离对话（`platform_settings.unique_session`）影响推送目标吗？**
  用 `/bili_dynamic bind` 绑定的 `unified_msg_origin` 保存的是绑定那一刻的会话格式。如果之后切换了 AstrBot 的“隔离对话”开关，请在新群会话里重新执行一次 `/bili_dynamic bind`（或改用 WebUI `push_targets` 里稳定的群格式）。
- **支持推送给多个群吗？**
  支持。分别在每个群里发 `/bili_dynamic bind`，或在 `push_targets` 里配置多个会话标识。每个会话依次发送并做了间隔限速。
- **插件改了配置后多久生效？**
  轮询间隔、UID 列表、推送目标、卡片宽度等每轮都会重新读取配置对象；若 AstrBot WebUI 保存配置后自动重载了插件，插件也会立即按新配置重建客户端。

## 参考与许可

- 上游项目：[Akokk0/bilibili-notify](https://github.com/Akokk0/bilibili-notify)（MIT License，Copyright (c) 2026 Akokko）。
- 本插件参考了上游的动态接口端点与浏览器请求头构造（`feed/space`、WBI 签名、默认请求头），以及 `post-from-dynamic.ts` 的动态类型/富文本/附加块翻译规则，卡片视觉参考了其作品卡的信息层次；渲染部分使用 Python Pillow 独立实现，非 Puppeteer/Vue 代码移植。详见 `LICENSE`。

## 本地测试

```bash
python -m pytest tests -q
```

测试不依赖本机安装 AstrBot，也不访问外网（使用本地真实抓包结构夹具与模拟客户端）。
