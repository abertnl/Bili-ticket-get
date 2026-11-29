# B 站会员购抢票工具

Bilibili 会员购（show.bilibili.com）本地抢票工具。基于 FastAPI 的 Web 应用，支持定时开抢、自动重试、风控处理、回流票监控和抢中推送提醒。

> 仅供个人买票自用，请遵守 B 站用户协议。

## 功能特性

- **扫码 / Cookie 登录** — 支持 B 站 App 扫码登录或手动粘贴 Cookie
- **定时开抢** — 精确到秒的开抢时间设定，支持提前预热凭据
- **自动重试** — 可配置请求间隔、最大尝试次数、限流退避策略
- **自动平衡策略** — 首发短冲刺、回流低频监控、连续限流冷却，减少无效请求
- **风控处理** — 自动识别 `-352` 风控，支持人工极验回填和第三方打码（rrocr）
- **回流票监控** — 售罄后低频监控票档状态，发现回流自动下单冲刺
- **本地复盘** — 每次运行生成 JSONL 事件文件，便于复盘限流、拥堵和售罄节奏
- **实时日志** — WebSocket 推送抢票过程中的每一步日志
- **抢中推送** — 支持 Bark、Server 酱、macOS iMessage 通知
- **Web 界面** — 全中文操作界面，浏览器打开即用

## 快速开始

### 环境要求

- Python 3.13+
- [uv](https://docs.astral.sh/uv/)（Python 包管理器）

### 安装与启动

```bash
# 克隆项目
git clone https://github.com/abertnl/Bili-ticket-get.git
cd Bili-ticket-get

# 安装依赖
uv sync

# 启动服务
uv run main.py
```

启动后终端会打印本次临时管理 token。浏览器打开 `http://127.0.0.1:8000` 后输入 token 即可使用。

### 使用步骤

1. **登录** — 扫码登录或粘贴 Cookie
2. **配置** — 填入演出链接/ID，选择场次、票档、购票人，设置抢票参数
3. **开抢** — 点击「开始抢票」，观察实时日志，抢中后尽快前往 B 站支付

详细使用说明见 [docs/使用说明.md](docs/使用说明.md)。

## 配置说明

配置保存在项目根目录 `config.json`（已 gitignore），首次保存时自动生成。参考 `config.example.json`。

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `cookie` | 登录 Cookie（SESSDATA / bili_jct / DedeUserID） | — |
| `project_id` | 演出 ID | — |
| `screen_id` / `sku_id` | 场次 / 票档 ID | — |
| `return_monitor_sku_ids` | 回流票监控候选票档 ID 列表（同一场次内） | `[]` |
| `return_monitor_targets` | 额外回流目标，每项指定 `project_id`、`screen_id`、`sku_id`，最多 50 项 | `[]` |
| `return_monitor_continue_after_success` | 成功后只停止该目标，继续其余目标 | `false` |
| `buyer_ids` | 购票人 ID 列表 | `[]` |
| `contact_name` / `contact_tel` | 联系人姓名 / 手机号（部分项目必填，留空使用首位购票人） | `""` |
| `count` | 购买张数 | `1` |
| `start_time` | 开抢时间（ISO 格式，留空立即开始） | `""` |
| `interval_ms` | 请求间隔（毫秒） | `800` |
| `max_attempts` | 最大尝试次数 | `300` |
| `prewarm_seconds` | 开抢前预热提前量（秒） | `30` |
| `rate_limit_backoff_ms` | 限流退避（毫秒） | `2000` |
| `rate_limit_cooldown_ms` | 连续限流冷却（毫秒） | `8000` |
| `captcha_mode` | 验证码方式：`manual` / `rrocr` | `manual` |
| `return_monitor_enabled` | 启用回流票监控 | `false` |
| `monitor_interval_ms` | 回流票监控间隔（毫秒） | `5000` |
| `adaptive_monitor_enabled` | 自适应监控间隔：开售后 30 分钟内或最近 5 分钟见过回流时 2–3 秒，其余时段 15–30 秒（带 ±10% 抖动） | `false` |
| `notify.bark_url` | Bark 推送地址 | `""` |
| `notify.serverchan_key` | Server 酱 Key | `""` |

启用回流票监控时，默认策略会在开抢点先对主票档短冲刺；遇到连续限流或库存不足会回到低频监控，
并在同一场次内同时检查回流候选票档。发现多个疑似可售票档时，优先尝试库存数更多的候选；
候选为空时保持兼容，只监控主票档。

需要跨演出或跨场次时，在「跨演出与场次监控」中加载演出、选择场次和票档，再添加到列表。
这份列表会与首发票档、原有同场次候选合并去重。首次添加额外目标会启用回流监控和
「成功后继续监控其他目标」；也可以关闭继续选项，保持任意一单成功即停止的行为。
继续模式下，每个目标均独立购买当前配置的数量，共用账号、购票人和联系人。
每个已确认生成订单的目标在本次运行中不再下单；页面保留所有订单的付款入口和目标结果。
重新启动是新的一次运行，不继承上一轮的目标完成记录，请先移除已购目标。

同一演出的多个场次合并为一次详情查询；不同演出轮流检查，共享监控间隔和限流冷却。
监控、复检和冲刺后的退避按最晚允许请求的时刻合并；回流冲刺已消耗的监控间隔不会重复等待。
等待前会同步监控或冷却状态，恢复下单时切回冲刺；等待最长只到监控截止时间。
因此增加演出数量会延长每个演出的巡检周期。下单仍按顺序执行，总尝试上限由所有目标共享。
目标失效或特定票种不可购时会记录该目标失败并继续其他目标；登录失效仍会停止整个任务。
若接口提示存在待支付订单，多目标模式会等待后重试，不把该提示当作当前目标抢中；请及时付款。
达到截止时间后不再开始新的监控或下单请求，已经发出的下单请求会等待返回，以便保留订单结果。

每次运行会在 `runtime/grab-runs/` 下写入一份 JSONL 复盘文件，该目录已被 git 忽略。单个文件超过 20MB 后续写到 `<run_id>.2.jsonl`、`.3.jsonl`……失败响应会附带 HTTP 状态、`Retry-After`、trace id 和脱敏后的错误摘要，便于区分网关 429 与业务限流。

## 项目结构

```
├── main.py                 # 启动入口
├── app/
│   ├── server.py           # FastAPI 路由、应用运行态与 WebSocket 广播
│   ├── admin_auth.py       # 管理 token、来源校验与认证失败限流
│   ├── api_schemas.py      # API 请求模型与可更新字段白名单
│   ├── config_service.py   # 配置脱敏、敏感字段合并与启动校验
│   ├── grabber.py          # 抢票生命周期编排：预热、等待开抢、冲刺与监控轮转
│   ├── grab_context.py     # 单次运行的协作对象与共享状态写入
│   ├── grab_order.py       # 单次预下单 + 下单，结果分类与抢中后的支付推送
│   ├── grab_monitor.py     # 回流票低频轮询
│   ├── grab_pacing.py      # AIMD 自适应间隔、限流冷却与 prepare token 复用
│   ├── grab_clock.py       # 服务端时间偏移、预热等待与开抢倒计时
│   ├── grab_targets.py     # 票档解析与库存判断（纯函数）
│   ├── grab_models.py      # 抢票状态、票档及策略结果模型
│   ├── grab_strategy.py    # 首发及回流冲刺的阶段决策
│   ├── grab_reporting.py   # JSONL 运行记录与统一报告生成
│   ├── time_utils.py       # 共用的本地时间解析
│   ├── config.py           # 配置模型与持久化
│   ├── notify.py           # 推送通知（Bark / Server酱 / iMessage）
│   └── bili/
│       ├── client.py       # Bilibili HTTP 客户端（Headers、Cookie、bili_ticket）
│       ├── ticket.py       # 会员购 API（演出信息、购票人、下单）
│       ├── risk.py         # 风控处理（gaia-vgate 流程）
│       ├── captcha.py      # 验证码接口（Manual / Rrocr）
│       └── errors.py       # 错误码分类
├── web/                    # 前端静态文件
│   ├── index.html
│   ├── style.css
│   └── js/                 # ES modules，无需构建
│       ├── main.js         # 入口：先拉配置再连 WebSocket
│       ├── api.js          # fetch 封装与未授权跳转
│       ├── dom.js  log.js  tabs.js
│       ├── login.js  project.js  config.js  datetime.js
│       └── monitor.js  captcha.js  ws.js
├── config.example.json     # 配置示例
├── pyproject.toml          # 项目元数据与依赖
└── docs/
    └── 使用说明.md         # 详细使用文档
```

`Grabber` 只负责编排：重建每次运行的协作对象、预热、等待开抢，再驱动冲刺与回流监控的轮转。
限速、计时、票档解析、下单执行和监控各自独立成模块，可以脱离 Web 服务和 HTTP 客户端单独测试；
策略与报告组件同样不依赖 Web 服务，鉴权组件在每次请求时读取当前配置。
`app.grabber` 保留原有数据类型的导入入口，接口、配置格式及抢票策略保持兼容。

## 技术栈

- **后端** — FastAPI + Uvicorn + httpx
- **前端** — 原生 HTML/CSS/JS，WebSocket 实时通信
- **数据模型** — Pydantic v2
- **包管理** — uv

## 开发验证

后端与静态检查：

```bash
uv sync --locked
uv run --with flake8 flake8 .
uv run pytest
```

前端行为测试使用 Node.js 22+ 自带的测试工具，不需要安装 npm 依赖：

```bash
node --experimental-vm-modules --test tests/frontend/test_*.mjs
```

Node.js 仅用于开发测试，运行应用仍只需 Python 和 uv。

## 常见问题

| 现象 | 解决方法 |
|------|----------|
| 一直返回 `429` | 增大 `interval_ms`，并把 `rate_limit_cooldown_ms` 调到 8000ms 以上 |
| 触发 `-352` 风控 | 按页面提示完成人机验证，适当降低频率 |
| 加载购票人失败 | 重新登录，确认账号已添加实名购票人 |
| 售罄 (`100009`) | 启用回流票监控，等待退票释放库存 |

## 免责声明

本工具仅用于学习和个人合法购票。接口可能随 B 站更新而失效。使用过程中产生的账号风险、支付风险或其他损失由使用者自行承担。
