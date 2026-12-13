# 个人出行助手

用自然语言规划多日跨城行程，随时从当前位置重新安排。千问和 LangGraph 理解需求，高德提供地点和路线，排程器校验时间与预约。你可以逐日确认，也可以一次确认整份行程。

## 快速开始

1. [下载当前版本 ZIP](https://github.com/yanhualengluo/personal-trip-assistant/archive/refs/tags/v3.0.0.zip)，解压到可写目录。
2. Windows 双击 `start.cmd`。macOS 或 Linux 在解压目录打开终端，运行 `sh start.command`。
3. 首次运行需要联网下载工具和依赖。直接回车可以体验示例，输入 `1` 则按提示配置千问和高德。配置完成后再次打开会直接进入正式模式。

浏览器打开后，体验示例可发送下面这句话，再点「确认全部日程」。

> 按演示行程创建：12月12日中午从中心站出发，去博物馆、咖啡馆和剧场。

示例使用固定对话、地图和天气，退出后清空，不消耗 API 额度。保留终端窗口，用 `Ctrl+C` 同时停止前后端。如果浏览器没有打开，复制终端打印的页面地址。

启动脚本优先使用已有的 [uv](https://docs.astral.sh/uv/getting-started/installation/)，缺少时会校验安装脚本并将 uv 放在项目的 `.tools`。依赖安装在项目自己的 `.venv`。已有 uv 时也可以直接运行示例。

```bash
uv run --locked --python 3.13 trip-assistant
```

### 规划真实行程

使用启动脚本时选 `1`，或运行下面的命令。首次按终端提示粘贴**百炼通用 API Key** 和**高德 Web 服务 Key**。输入时隐藏，向导会把缺失的配置写到本地 `.env`，以后直接运行同一条命令。已有配置会被沿用。 [申请百炼 API Key](https://help.aliyun.com/zh/model-studio/get-api-key) · [申请高德 Web 服务 Key](https://lbs.amap.com/api/webservice/guide/create-project/get-key)

```bash
uv run --locked --python 3.13 trip-assistant --live
```

正式模式默认使用百炼华北2（北京）和 `qwen-plus`。其他地域需在本地 `.env` 设置 `TRIP_QWEN_BASE_URL`。向导启动时检查本地配置，发送真实规划请求时才使用对应服务的额度。 [百炼各地域地址](https://help.aliyun.com/zh/model-studio/base-url)

## 版本选择

| 下载 | 主要功能 |
| --- | --- |
| [v1.0.0](https://github.com/yanhualengluo/personal-trip-assistant/releases/tag/v1.0.0) | 对话规划、路线与时间校验、天气与景点推荐、逐日确认和动态重排 |
| [v2.0.0](https://github.com/yanhualengluo/personal-trip-assistant/releases/tag/v2.0.0) | 增加预约、费用、待办、Word 行程单和日历导出 |
| [v3.0.0](https://github.com/yanhualengluo/personal-trip-assistant/releases/tag/v3.0.0) | 整合所有功能，根据行程、季节与天气生成随身物品清单 |

## 使用与数据

- 正式模式下可以说「周六从车站出发，下午三点前到博物馆，安排两天」。先查看草稿，再按天或整份确认。需要变化时在「对话调整」中说明。
- 高德路线提供导航入口。铁路耗时为估算，班次和预约情况请以官方渠道为准。
- 行程、对话和服务日志保存在本机。真实规划会发送必要的行程信息给模型和地图服务。请妥善保管本地配置及行程数据。
- 更新前先停止服务，备份 `.env` 和 `trip_assistant.db`。解压新版本后，把这两个文件放入新目录，再启动。
