# 个人出行助手

输入地点，按天排出行程，随时调整出发时间、停留时长和游览顺序。**基础规划无需注册或密钥，下载后就能用。**

## 选择适合你的版本

| 设备 | 直接下载 | 打开方式 |
| --- | --- | --- |
| 电脑浏览器 | [TripAssistant.html](../../releases/latest/download/TripAssistant.html) | 双击文件即可使用，免安装 |
| Windows 64 位 | [TripAssistant.exe](../../releases/latest/download/TripAssistant.exe) | 双击后选「规划自己的行程」，也可启用千问和高德 |
| Android 8 及以上 | [TripAssistant.apk](../../releases/latest/download/TripAssistant.apk) | 下载后按系统提示安装 |

三个版本都能离线排程。Windows 程序尚未做商业代码签名，可在[发布页](../../releases/latest)下载校验值。

## 第一次规划

**浏览器版**可以直接输入「周六想去杭州玩两天」，点「生成行程」。想改需求时点「修改原话」。

也可以点「体验两日游」，或按天列出地点，每天一行，首站为出发点。

> 09:00 从车站出发，博物馆，午餐，公园，酒店<br>
> 10:00 酒店，老街，车站

调整每站的停留时长，核对时间后点「确认当天」，再用「分享当天」发给同行人。

- **交通时间**由你在「转场预留」中设置。基础规划不查询实时路况，点「高德查地点」可在高德查看该地点。
- **行程保存在本机**，设备间不会自动同步。基础规划只保留当前行程，新建行程、清理浏览器数据或卸载前，请先分享留存。

## 用千问对话规划，自动核验路线

Windows 版可先选「体验完整流程」，用固定示例体验对话调整、天气提醒、随身清单和 Word 导出。示例在停止服务后清空。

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

<details>
<summary>从源码运行（Windows、macOS、Linux）</summary>

Windows 双击 `start.cmd`，macOS 或 Linux 在项目目录执行 `sh start.command`。首次需联网准备 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和虚拟环境。回车进入示例，输入 `1` 配置真实服务。已配置时自动使用真实模式，按 `Ctrl+C` 停止。

已有 uv 时，运行 `uv run --locked --python 3.13 trip-assistant`。加 `--live` 使用真实接口。只需本机排程可直接打开 [local.html](trip_assistant/local.html)。

</details>

[查看各版本更新说明](../../releases)
