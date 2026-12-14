# TravelAgent V2 工程说明

## 如何演示多智能体协作

按 [README](README.md) 启动完整对话版，在侧栏开启「多智能体协作」，发送「想去西安玩一天，帮我推荐景点。」。侧栏显示是否找到资料和本轮模型调用数。关闭开关后，下一轮直接交给规划智能体。独立离线 HTML 和 Android 离线页面只提供基础排程。

```mermaid
flowchart LR
    A[对话] --> B{执行策略}
    B -->|single| P[Planning Agent]
    B -->|supervisor| S{Supervisor}
    S -->|允许检索且预算充足| R[Research Agent]
    R -->|资料与来源或失败状态| P
    S -->|跳过调研| P
    P --> G[工具校验与排程]
    G --> H[答复或待确认草稿]
    H -->|用户确认草稿| V[正式行程版本]
```

- [Supervisor](trip_assistant/team.py) 用 LangGraph 条件边分发任务、汇总结果。主管按规则决策，研究和规划共用模型服务，分别使用独立提示、工具权限和输入。调研最多发起一次模型请求，与规划共用本轮预算。
- 研究智能体只可提交 `research_trip`。普通对话查内置公开资料。V2 任务还可查本人资料。未命中、调研失败、禁用检索和预算不足会分别标记，规划可继续使用已有信息。
- [规划智能体](trip_assistant/agent.py) 将资料作为数据读入，按 ReAct 循环选择工具，解析参数，再根据观察结果规划或追问。只有用户主动确认才会写入正式版本。预约核验以资料和行程约束为依据，余票和支付请在官方渠道确认。

## 从请求追到执行结果

普通对话向 `POST /trips/plan` 提交 `request` 和可选的 `agent_strategy`。V2 按 README 准备 API 和 Bearer 令牌，可用以下命令查看协作过程。

```bash
curl -H "Authorization: Bearer $TOKEN" "$API/tasks/xian" \
  --json '{"create":{"request":"想去西安玩一天，帮我推荐景点。","agent_strategy":"supervisor"}}'
curl -H "Authorization: Bearer $TOKEN" "$API/tasks/xian/replay"
```

检查响应中的 `result.context.execution`，或回放中的 `execution`。按 `events` 的父子关系查找 `supervisor_agent`、`research_agent`、`research_trip`、`planning_agent` 和 `aggregate`。其中 `sources` 给出资料来源，`calls`、`tokens` 和 `prompt` 可用于核对开销和版本。回放读取本人请求与检查点时间线，不会重复调用模型或执行确认。可用 `trace_id` 关联可选的 Langfuse 分层记录，默认不上传对话正文。

| 入口 | 职责与边界 |
| --- | --- |
| [tasks.py](trip_assistant/tasks.py) | 外层 LangGraph 按需安排召回、执行、候选比较及人工确认。按令牌和任务编号隔离检查点。相同任务复用已保存的草稿，阶段内中断重试可能重新调用模型。 |
| [planning.py](trip_assistant/planning.py) 和 [skills.py](trip_assistant/skills.py) | 复用日程校验与版本写入。按需装配规划、调整、预算和预约技能。受影响日期重排，保留无关日期。候选只比较可换序的相邻活动，以遗漏、时间偏移和交通耗时评分。 |
| [harness.py](trip_assistant/harness.py) 和 [prompts.py](trip_assistant/prompts.py) | 保留近期对话，单独提取约束并裁剪观察结果。组合安全策略、任务模板与相关示例。用 JSON Schema 和 Pydantic 校验调用，限制修复次数和重复执行。对可疑外部指令做过滤，工具授权和写入校验仍在服务端执行。 |
| [retrieval.py](trip_assistant/retrieval.py) | 个人偏好按版本更新，已确认行程写入历史摘要。资料按用户、城市与有效期过滤，改写查询后用 BM25 和 BGE-M3 向量检索，RRF 融合，按需追查预约并重排。SQLite 默认仅用词法检索。 |
| [mcp_server.py](trip_assistant/mcp_server.py) | MCP stdio 复用 HTTP 接口，暴露地点搜索、地点详情、天气、路线和静态地图五个只读工具。 |

仅在受信任的本机使用。普通网页与 V2 令牌空间的行程互不可见。令牌是访问凭据，丢失后无法凭任务名找回。旧检查点可能包含历史请求和偏好，删除偏好不会擦除既有检查点。

## 切换策略与验证

请求的 `agent_strategy` 优先于后端默认值，网页显式传递开关状态。V2 顶层 `retrieve:false` 同时关闭该任务的资料召回和研究步骤。

| 环境变量 | 默认值 | 对照值 |
| --- | --- | --- |
| TRIP_AGENT_STRATEGY | single | supervisor |
| TRIP_REPLAN_STRATEGY | local | full |
| TRIP_CONTEXT_STRATEGY | dynamic | full |
| TRIP_RETRIEVAL_STRATEGY | hybrid | vector，需要向量服务 |
| TRIP_PROMPT_VERSION | v2，动态示例 | v1，保留安全策略 |
| TRIP_PARALLEL_TOOLS | true | false |

每批默认最多请求模型 5 次，可设 `TRIP_MODEL_CALLS`、`TRIP_TOKEN_BUDGET` 和 `TRIP_REPAIR_LIMIT`。用 `TRIP_ALLOWED_TOOLS` 指定 JSON 名称列表，与当前角色权限取交集。无依赖的地点查询由 asyncio 在线程中并发执行，共用 HTTPX 连接池。相同请求合并，成功结果仅在本轮缓存，`TRIP_CACHE_TTL` 默认 60 秒。

```bash
uv run --locked --all-extras python -m trip_assistant.evals --matrix --repeat 5 --output matrix.jsonl
```

[评测器](trip_assistant/evals.py) 交替运行每组策略，输出逐条结果、失败原因和汇总。检索组需单独配置评测库 `TRIP_EVAL_PG`、向量服务 `TRIP_EVAL_EMBED` 和重排服务 `TRIP_EVAL_RANK`，缺失时明确跳过。日常回归和基线比较见 README。

每组使用固定示例，检索组有两个问题。并发组对每次地点查询模拟 20 毫秒等待。成功率按断言计算，约束违反率、工具准确率与 Recall@3 只统计有对应标注的记录。P50/P95 取样本耗时的最近秩。脚本模型使用估算 Token，未取得费用的调用保留空值。小样本适合核对协作链路、预算和回归，无法据此判断线上模型质量。
