# TravelAgent · 个人出行助手

TravelAgent 支持同城和跨城行程规划。用户可以用自然语言描述目的地、出发时间和预约要求，在行程草稿中调整停留时长和游览顺序，按天确认安排。

- **对话规划**　LangGraph 编排地点搜索和路线查询。排程器根据交通耗时、预约时间和返程期限检查冲突。行程页按出行日期查询天气。
- **行程调整**　修改出发时间或单个活动后，系统重排受影响的日期。用户确认后保存版本。
- **离线排程**　浏览器、Windows 和 Android 均可按预留交通时间排程，无需 API 密钥。

[系统架构](ARCHITECTURE.md) · [源码启动](#从源码运行) · [版本记录](../../releases)

## 下载安装

| 设备 | 直接下载 | 打开方式 |
| --- | --- | --- |
| 电脑浏览器 | [TripAssistant.html](../../releases/latest/download/TripAssistant.html) | 双击文件即可使用，免安装 |
| Windows 64 位 | [TripAssistant.exe](../../releases/latest/download/TripAssistant.exe) | 双击后选「规划自己的行程」，也可启用千问和高德 |
| Android 8 及以上 | [TripAssistant.apk](../../releases/latest/download/TripAssistant.apk) | 下载后按系统提示安装 |

三个版本都能离线排程。Windows 程序尚未做商业代码签名，可在[发布页](../../releases/latest)下载校验值。

## 第一次规划

直接输入「周六想去杭州玩两天」，点「生成行程」。想改需求时点「修改原话」。

也可以点「体验两日游」，或按天列出地点，每天一行，首站为出发点。

> 09:00 从车站出发，博物馆，午餐，公园，酒店<br>
> 10:00 酒店，老街，车站

调整每站的停留时长，核对时间后点「确认当天」，再用「分享当天」发给同行人。

- **交通时间**由你在「转场预留」中设置。基础规划不查询实时路况，点「高德查地点」可在高德查看该地点。
- **行程保存在本机**，设备间不会自动同步。基础规划只保留当前行程，新建行程、清理浏览器数据或卸载前，请先分享留存。

## 对话规划与路线查询

Windows 版可在「体验完整流程」中使用内置行程，查看天气提醒、编辑随身清单并导出 Word。停止服务后会清空该模式下的行程。

完整对话版（Windows 或源码启动）默认由单智能体规划。在侧栏打开 **多智能体协作**，研究助手会先查资料，再交给规划助手。侧栏会显示调研结果和模型调用次数。每轮可能多调用一次模型，关闭开关即可回到单智能体。[查看协作流程与对照实验](ARCHITECTURE.md)

用自己的行程调用千问和高德时，首次需填写两项密钥。相关服务商会收到必要的行程信息，**可能产生费用**。

<details>
<summary>展开查看密钥申请和配置步骤</summary>

1. 按[百炼官方指南](https://help.aliyun.com/zh/model-studio/get-api-key)，在华北 2（北京）的业务空间创建并复制通用 API Key。
2. 按[高德官方教程](https://lbs.amap.com/api/webservice/create-project-and-key)，进入「应用管理 → 我的应用」，创建应用并添加 Key，服务平台选 **Web 服务**。
3. 在桌面窗口点「千问与高德 · 真实规划」，粘贴两项密钥，点「保存并打开」。下次会自动沿用。
4. 试着发送「周六从杭州东站出发，游览西湖和雷峰塔，下午六点前回车站，请安排行程」。核对草稿后确认，也可以继续说「晚出发半小时，保留返程时间」。

密钥报错时检查百炼地域和高德服务类型。遇到限流请稍后刷新失败路段。实际预约、支付和车次请在官方渠道确认。

Windows 完整版的配置、数据库和日志保存在 `%LOCALAPPDATA%\PersonalTripAssistant\data`，请勿分享该目录。

</details>

## 从源码运行

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，在项目根目录启动服务。首次运行会下载依赖。

```bash
uv run --locked --python 3.13 trip-assistant
```

默认使用内置数据，浏览器打开后可发送终端显示的示例请求。加 `--live` 可连接模型和高德地图。按 `Ctrl+C` 停止服务。仅使用离线排程时，直接打开 [local.html](trip_assistant/local.html)。

Windows 也可双击 `start.cmd`，macOS 或 Linux 可运行 `sh start.command`。脚本在密钥齐全时自动连接在线服务，否则回车使用示例模式，输入 `1` 配置密钥。

<details>
<summary>V2 API · 可恢复任务、检索与评测</summary>

原网页继续使用本地行程库。对话共用工具校验、预算和重规划。V2 的个人记忆、检查点与版本使用独立的令牌空间，通过 [API 文档](http://127.0.0.1:8000/docs) 体验。请只在本机运行。

**启动服务**　运行 `docker compose up --build`，打开 [网页](http://127.0.0.1:8501)。也可直接运行 `uv run --locked uvicorn trip_assistant.api:app --no-access-log` 启动 API。容器默认使用内置数据。要连接千问和高德，请在本机 `.env.docker` 设置 `TRIP_MAP_PROVIDER=amap`、`TRIP_AMAP_API_KEY`、`TRIP_QWEN_API_KEY`，重新启动容器。

以下命令在 Bash 中生成一次个人令牌并提交示例。请妥善保存令牌，换令牌会进入另一个空间。

```bash
TOKEN=$(openssl rand -hex 32)
API=http://127.0.0.1:8000/v2
curl -H "Authorization: Bearer $TOKEN" "$API/tasks/day1" \
  --json '{"create":{"request":"按演示行程创建：12月12日中午从中心站出发，去博物馆、咖啡馆和剧场。"},"compare_day":1}'
```

- 从 `result.draft` 核对草稿。候选的 `score` 依次比较跳过的活动数、时间偏移分钟数、交通分钟数，越小越优。按需比较相邻活动的换序，固定预约和终点保留。采用候选时，用新任务编号提交 `trip_id`、`draft_id` 和候选的 `changes`。
- 继续使用同一令牌。向 `POST /v2/tasks/day1/resume` 发送 `{"action":"confirm","draft_id":"草稿编号"}` 确认，或用 `discard` 放弃。冲突草稿须先调整。超时先用 `GET /v2/tasks/day1` 查看，处于 `interrupted` 时发送 `{"action":"retry"}`。从失败阶段重试，未完成的模型阶段可能重新计费。
- 每次更正使用新任务编号。追问沿用 `create.clarification_id` 和原城市。已确认行程可提交 `{"trip_id":"行程编号","adjust":{"day":2,"request":"第二天改成上午10点出发。"}}`。通过 `GET /v2/trips/{trip_id}/versions` 查看版本，将 `adjust` 换成 `"restore_version":1` 先恢复为草稿。
- 用 `PUT /v2/preferences/food` 保存 `{"value":"不吃辣"}`，修改和删除时带上当前 `version`。确认后记下计划摘要，`GET /v2/search?query=博物馆&history=true` 可找回。当前要求优先。任务传 `retrieve:false` 可关闭本轮检索。偏好更新不清除旧检查点。
- 用 `PUT /v2/knowledge/{key}` 添加含 `value`、`source` 和 `expires` 的资料，检索时用 `day` 或任务的 `travel_date` 指定出行日。内置预约资料只供参考，未实时核验余票。来源与降级信息见 `context.references`、`context.degraded`。

**执行与依赖**。LangGraph 按需检索、调用工具、校验排程、比较候选，等待确认后才写入正式版本。规划、调整、预算、预约按需装配。历史窗口保留首轮和近期对话，额外提取约束。默认每个 7 天规划批次分配 120000 Token 的估算预算，可用 `TRIP_TOKEN_BUDGET` 指定整轮上限。模型实际用量优先，缺失时标记估算。追踪见 `result.context.execution`。

| 可选能力 | 开启方式 |
| --- | --- |
| PostgreSQL 与检索 | 默认在 `.travel-agent/` 使用 SQLite 与 BM25。设置并保留随机十六进制环境变量 `TRAVEL_DB_PASSWORD`，运行 `docker compose -f compose.yaml -f compose.rag.yaml up --build`。首次下载 [BGE-M3](https://huggingface.co/BAAI/bge-m3) 和重排模型。向量与 BM25 经 RRF 融合，再用 [TEI](https://github.com/huggingface/text-embeddings-inference) 重排。模型不可用时保留关键词检索。 |
| 自备服务 | `uv sync --locked --all-extras` 后设置 `TRIP_POSTGRES_DSN`、`TRIP_EMBEDDING_URL`、`TRIP_RERANKER_URL`，后两项填 TEI 根地址。PostgreSQL 保存检查点、记忆和索引，行程仍在本机 SQLite。切换后端不会迁移历史。 |
| MCP | 在客户端配置命令 `uv run --locked --extra mcp python -m trip_assistant.mcp_server`，工作目录为项目根目录。通过 `TRIP_API_URL` 连接已启动的 API，提供只读地图、地点、天气和路线工具。 |
| Langfuse | 安装 `tracing` 可选依赖并同时设置 `TRIP_LANGFUSE_URL`、`TRIP_LANGFUSE_PUBLIC_KEY` 和 `TRIP_LANGFUSE_SECRET_KEY`。默认关闭，仅发送对话 Agent 的调用元数据。 |

**离线回归**　使用脚本模型和预设用例生成 JSONL 基线。修改代码后重跑最后一条命令，按内容哈希匹配用例并比较失败原因、调用数与耗时。加 `--multi-agent` 可启用多智能体协作。

```bash
uv run --locked python -m trip_assistant.evals --export cases.jsonl
uv run --locked python -m trip_assistant.evals --cases cases.jsonl --output baseline.jsonl
uv run --locked python -m trip_assistant.evals --cases cases.jsonl --baseline baseline.jsonl
```

</details>
