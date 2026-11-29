# X2QQ

**把 X（Twitter）的新推文自动转发到 QQ 群 / 私聊。**

纯本地运行，不需要 Docker、不需要服务器。抓取走浏览器登录态（cookie），**不产生 X API 费用**。

[English](README.en.md) · [MIT License](LICENSE)

---

## 功能

- 轮询指定博主的 X 时间线，只推**新帖**，不刷历史
- 推送内容：博主 + 北京时间 + 正文 + 译文（可选）+ 原文链接 + 配图
- **分组订阅**：每个接收者（私聊/群）单独配置订阅哪些博主，同一位博主可以只发给某些人
- 视频推文下载最高画质并单独发一条；超过上限自动降档，仍不行就改发链接
- 引用推文在正文后渲染 `> 引用 @作者：…`，并附上引用原帖的配图（最多 3 张）
- 断点续传（`state.db`）：重启、断网、休眠恢复都不重复推、不补推旧帖
- 开机静默自启；cookie 失效、gallery-dl 过期、限流等故障只告警到「测试账号」，不打扰群
- 翻译可随时开关（热生效，不用重启）

> **翻译模型需要你自己配置**：本地 Ollama、任意 OpenAI 兼容接口、或 LibreTranslate 均可。本包不附带模型，也不含任何 API Key。
>
> **本包不含 QQ 协议端**。协议端指遵循 **OneBot 11** 协议的 QQ 机器人软件（例如 SnowLuma、NapCat、LLBot），属于第三方软件，请按它自己的说明部署。

---

## 前置条件

| # | 需要 | 说明 |
|---|---|---|
| 1 | Windows 10/11 + Python 3.10+ | 安装时勾选 `Add python.exe to PATH` |
| 2 | OneBot 11 协议端 | SnowLuma / NapCat / LLBot 任选；登录一个小号，开启 HTTP 服务（默认 `http://127.0.0.1:3000`） |
| 3 | 已登录 X 的浏览器 | 用来复制 `auth_token` 与 `ct0` |
| 4 | 两个 QQ 号 | 一个当机器人（登录协议端），一个接收推送（也可以推到群） |

### 拿 X 的 cookie

1. 浏览器登录 [x.com](https://x.com)
2. 按 `F12` → **Application** → **Cookies** → `https://x.com`
3. 复制 **`auth_token`** 和 **`ct0`** 两个值

> cookie 等于账号登录态：换密码、退出登录、清浏览器数据都会失效。建议用小号当抓取号。

---

## 快速开始

### 方式一：手动（三步）

把整个文件夹放到**英文路径**（如 `D:\X2QQBot`），依次双击：

```text
① 1_安装依赖.bat    装 httpx + gallery-dl
② 2_配置向导.bat    交互式生成 config.json
③ 3_试运行.bat      前台跑一次，确认能抓到推文
```

确认可用后双击 `4_设置开机自启.bat`。停止用 `停止监控.bat`，取消自启用 `5_取消开机自启.bat`。

> 仓库里不带 `config.json`（含 cookie，已被 `.gitignore` 忽略）。首次请 `copy config.example.json config.json`，或直接双击配置向导生成。

### 方式二：交给 AI（推荐给不想敲命令的人）

把下面整段复制给有终端权限的 AI Agent（Claude Code / Codex / Cursor / DeepSeek Harness 等）：

```text
请帮我在本机部署 X2QQ —— 一个 Python 写的「X 推文转发到 QQ 群/私聊」自托管服务。

代码位置：<换成你解压后的目录，例如 D:\X2QQBot>
运行要求：Windows 10/11 + Python 3.10+；需要能访问 x.com（国内需代理）

按顺序执行，每步完成后简要汇报，报错先诊断再继续：

1. python -m pip install -r requirements.txt
2. copy config.example.json config.json
3. 向我索取以下信息，只写入本地 config.json（不要打印到对话里）：
   - X 的 auth_token 与 ct0（浏览器登录 x.com → F12 → Application → Cookies → https://x.com）
   - 协议端（OneBot 11，例如 SnowLuma / NapCat）的 HTTP 地址与 Token
   - 接收推送的 QQ 号 / 群号
   - 本机代理地址（访问 X 需要的话）
4. python healthcheck.py --check-x，按提示修复（cookie 401 / 协议端 401 / 代理不通）
5. 体检全绿后：wscript start_boot.vbs
6. 最后告诉我：怎么看是否在跑（monitor.log 末行）、怎么停（停止监控.bat）、
   怎么加博主（改 config.json 的 targets 后重启）

约束：不提交 config.json / state.db / monitor.log；改 config 前备份到 _backup/；不改 .py 代码。
```

---

## 分组订阅：一个博主发给谁

`config.json` 的 `targets` 是数组，每个元素 = **一个接收者 + 它订阅的博主**：

| 字段 | 说明 |
|---|---|
| `type` | `private`（私聊）或 `group`（群） |
| `id` | QQ 号或群号 |
| `usernames` | 订阅的博主（英文 ID，不含 `@`） |
| `exclude_retweets` / `exclude_replies` | 可选，单独覆盖默认过滤 |
| `note` / `test_only` | 可选，备注与「测试账号」标记 |

示例（4 个接收者、3 位博主）：

```json
"targets": [
  {
    "type": "private",
    "id": 123456789,
    "note": "我自己的主力号（测试账号）",
    "test_only": true,
    "usernames": ["OpenAI"]
  },
  {
    "type": "private",
    "id": 987654321,
    "usernames": ["OpenAI", "elonmusk"]
  },
  {
    "type": "group",
    "id": 100000001,
    "usernames": ["OpenAI"]
  },
  {
    "type": "group",
    "id": 100000002,
    "note": "ACG 群：全部博主",
    "usernames": ["OpenAI", "elonmusk", "NASA"]
  }
]
```

- `OpenAI` 发给 4 个接收者，`elonmusk` 发给 2 个，`NASA` 只发给最后一个群
- 抓取**按博主去重**：加接收者不增加请求，只增加投递次数
- 改 `targets` 需要重启；新接收者要先加机器人好友 / 拉进群

---

## 目录

| 文件 | 作用 |
|---|---|
| `1_安装依赖.bat` … `5_取消开机自启.bat`、`停止监控.bat` | 一键脚本（安装 / 向导 / 试跑 / 自启） |
| `x_to_qq_monitor.py` | 主程序：抓取、过滤、翻译、去重、投递 |
| `x_cookie_source.py` | cookie 抓取层（调用 gallery-dl，转成统一字段） |
| `translator.py` | 机翻适配器（Ollama / OpenAI 兼容 / LibreTranslate） |
| `healthcheck.py` | 部署体检（`--check-x` 会真抓一条验证 cookie） |
| `x_cookie_check.py` | 单独验证 cookie |
| `test_push.py` | 只发测试账号的测试推送（`--dry-run` 只打印不发送） |
| `translate_toggle.py` | 翻译热开关（`on` / `off` / `status`） |
| `config.example.json` | 配置模板（`config.json` 由向导生成或手动复制） |
| `start_boot.vbs` / `start_hidden.vbs` | 开机启动器 / 静默启动 |
| `create_autostart.ps1` | 被 4/5 号脚本调用，增删启动项 |

运行时生成：`monitor.log`（5 MB 轮转）、`state.db`（基线与投递台账）、`boot.log`。

---

## 工作原理

```
浏览器 cookie（auth_token + ct0）
        ↓
gallery-dl —— 维护 X 网页端的 queryId 与 x-client-transaction-id
        ↓  只取原创时间线（天然不含转推/回复）
x_cookie_source.py —— 转成与 X API v2 一致的字段
        ↓
x_to_qq_monitor.py —— 过滤 / 翻译 / 去重 / 投递
        ↓  OneBot 11 HTTP
协议端（例如 SnowLuma）→ QQ
```

- **为什么用 gallery-dl**：X 网页接口需要动态 `transaction-id`，queryId 也会随前端发版变化；gallery-dl 长期跟进，`pip install -U gallery-dl` 就能续命，比自己逆向稳。
- **请求量**：每位博主每轮 2 个请求（定位数字 id + 抓时间线）。实测时间线配额约 **250 次 / 15 分钟**，5 位博主 × 90 秒只占约 20%。
- **限流与自愈**：429 会自动指数退避；gallery-dl 真过期（404）时会先探测代理是否可达，再自动升级并在版本真的变化时重启一次。

---

## 测试与运维

```powershell
python healthcheck.py --check-x      # 体检（含真抓一条验证 cookie）
python x_cookie_check.py --dump 2     # 单独验证 cookie 并打印最新推文
python test_push.py --dry-run         # 构建消息但只打印（调格式用）
python test_push.py                   # 只发「测试账号」，其他人收不到
python translate_toggle.py off        # 关闭翻译（下一轮热生效）
python translate_toggle.py status     # 查看翻译开关
```

`test_push.py` 的「测试账号」是 `targets` 里标了 `"test_only": true` 的接收者，**通常就填 bot 主自己的主力 QQ**——测试消息和故障告警都只发它。

---

## 常见问题

**cookie 失效 / 抓取 403？** 重新登录 x.com 复制 `auth_token`、`ct0`；确认代理能打开 x.com。

**日志出现 404 / gallery-dl 报错？** 先分辨：`无法连接 X（代理或网络问题）` 说明代理没起；真的 `404: Not Found` 才是 gallery-dl 过期，程序会自动升级并在版本变化时重启一次。

**协议端 3000 端口连不上？** 协议端没启动，或它的 OneBot HTTP 服务没开启。

**某条推文没有译文？** 先看 `python translate_toggle.py status`。开着的话看日志：`翻译请求失败`（模型/服务问题）、`译文年份被改错`（重试后仍不对就只发原文）、`译文疑似重复/残缺`（质量校验拦下）。

**为什么视频推文会收到两条消息？** 协议端普遍要求 `video` 段独占一条消息，所以永远是「先文字、再视频」。

**开机后没自动跑？** 看 `boot.log`；没有记录说明自启项没建好，重新双击 `4_设置开机自启.bat`。

---

## 安全与合规

- `config.json` 里有 X cookie（等于账号登录态）和协议端 Token，**不要发给别人、不要提交到仓库**
- `state.db`、`monitor.log` 含使用记录，分享前建议清掉
- 机器人建议用**小号**；协议端 HTTP 不要暴露到 `0.0.0.0` 且不设 Token
- 抓取 X 内容须遵守 X 服务条款，仅供个人通知用途，请勿用于大规模抓取或商业分发

---

## License

[MIT](LICENSE) © 2026 Sactions
