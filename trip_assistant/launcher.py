"""Start the API and browser UI together from the project environment."""

import argparse
import os
import signal
import socket
import subprocess
import sys
import warnings
import webbrowser
from contextlib import ExitStack
from getpass import GetPassWarning, getpass
from pathlib import Path
from time import monotonic, sleep

import httpx
from dotenv import set_key
from pydantic import ValidationError

from .config import Settings
from .demo import CREATE_EXAMPLE

HOST = "127.0.0.1"
QWEN_KEYS = "https://help.aliyun.com/zh/model-studio/get-api-key"
AMAP_KEYS = "https://lbs.amap.com/api/webservice/create-project-and-key"

KEY_PROMPTS = {
    "TRIP_QWEN_API_KEY": ("百炼通用 API Key", QWEN_KEYS),
    "TRIP_AMAP_API_KEY": ("高德 Web 服务 Key", AMAP_KEYS),
}


class LaunchError(Exception):
    pass


def read_key(label: str, instructions: str) -> str:
    if not sys.stdin.isatty():
        raise LaunchError(f"缺少{label}，请在交互式终端运行，或先在 .env 中配置。")
    print(f"{label}申请说明 · {instructions}")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            key = getpass(f"粘贴{label}并回车（输入时隐藏） ").strip()
        except GetPassWarning as error:
            raise LaunchError("当前终端无法隐藏输入，请在 .env 中配置密钥。") from error
    if not key or any(char.isspace() for char in key):
        raise LaunchError(f"{label}为空或包含空格，请重新输入。")
    return key


def missing_keys(env_file: Path) -> dict[str, tuple[str, str]]:
    try:
        # Read partial configurations before asking for a missing map key.
        config = Settings(_env_file=env_file, map_provider="demo")
    except ValidationError as error:
        raise LaunchError("本地配置无法读取，请检查 .env 的模型、地址和数据库设置。") from error

    missing = {}
    model_key = getattr(config, f"{config.llm_provider}_api_key")
    if model_key is None:
        if config.llm_provider != "qwen":
            raise LaunchError("请在 .env 中补齐当前模型的密钥，或切换到千问运行向导。")
        missing["TRIP_QWEN_API_KEY"] = KEY_PROMPTS["TRIP_QWEN_API_KEY"]
    if config.amap_api_key is None:
        missing["TRIP_AMAP_API_KEY"] = KEY_PROMPTS["TRIP_AMAP_API_KEY"]
    return missing


def choose_live(env_file: Path) -> bool:
    if not missing_keys(env_file):
        return True
    print("个人出行助手 · 直接回车体验示例，或输入 1 配置真实行程（使用 API 额度）。")
    while True:
        choice = input("请选择 [回车 / 1] ").strip()
        if choice in ("", "1"):
            return choice == "1"


def configure_live(env_file: Path) -> None:
    updates = {name: read_key(*prompt) for name, prompt in missing_keys(env_file).items()}
    save_keys(env_file, updates)


def save_keys(env_file: Path, updates: dict[str, str]) -> None:
    if not updates:
        return

    new_file = not env_file.exists()
    try:
        env_file.touch(mode=0o600, exist_ok=True)
        if os.name == "posix":
            env_file.chmod(0o600)
        if new_file:
            updates = {**updates, "TRIP_MAP_PROVIDER": "amap"}
        for name, value in updates.items():
            set_key(env_file, name, value)
        if os.name == "posix":
            env_file.chmod(0o600)
    except OSError as error:
        raise LaunchError("无法写入本地 .env，请检查项目目录权限。") from error
    print("密钥已保存到本地 .env。")


def available_port(preferred: int) -> int:
    with socket.socket() as probe:
        try:
            probe.bind((HOST, preferred))
        except OSError:
            probe.bind((HOST, 0))
        return probe.getsockname()[1]


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def wait_for_service(client: httpx.Client, url: str, process: subprocess.Popen, name: str) -> None:
    deadline = monotonic() + 30
    while monotonic() < deadline and process.poll() is None:
        try:
            if client.get(url).is_success and process.poll() is None:
                return
        except httpx.RequestError:
            pass
        sleep(0.2)
    raise LaunchError(f"{name}未能启动，请查看终端中的启动信息。")


def serve(*, live: bool, open_browser: bool, ready=None, stop=None) -> None:
    if live:
        configure_live(Path(".env"))
        env = os.environ.copy()
        env.pop("TRIP_LAUNCH_DEMO", None)
        env["TRIP_MAP_PROVIDER"] = "amap"
    else:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("TRIP_") and key.upper() != "DASHSCOPE_API_KEY"
        }
        env["TRIP_LAUNCH_DEMO"] = "1"

    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" and ready else 0
    api_port = available_port(8000 if live else 8001)
    api_url = f"http://{HOST}:{api_port}"
    env["TRIP_API_URL"] = api_url
    backend = (
        ["trip_assistant.api:app"] if live else ["trip_assistant.api:create_demo_app", "--factory"]
    )
    ui_path = Path(__file__).with_name("ui.py")
    with ExitStack() as services, httpx.Client(timeout=1, trust_env=False) as client:
        api = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                *backend,
                "--host",
                HOST,
                "--port",
                str(api_port),
                "--log-level",
                "warning",
            ],
            env=env,
            creationflags=flags,
        )
        services.callback(stop_process, api)
        wait_for_service(client, f"{api_url}/health", api, "行程服务")
        ui_port = available_port(8501 if live else 8502)
        ui_url = f"http://{HOST}:{ui_port}"
        ui = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                str(ui_path),
                "--server.address",
                HOST,
                "--server.port",
                str(ui_port),
                "--server.headless",
                "true",
                "--browser.gatherUsageStats",
                "false",
            ],
            env=env,
            creationflags=flags,
        )
        services.callback(stop_process, ui)
        wait_for_service(client, f"{ui_url}/_stcore/health", ui, "页面")
        print(f"个人出行助手 · {'正式模式' if live else '零额度演示'} · {ui_url}", flush=True)
        print(f"API 文档 · {api_url}/docs", flush=True)
        if not live:
            print(f"首次体验可在页面发送：{CREATE_EXAMPLE}", flush=True)
        if ready:
            ready(ui_url)
        if open_browser:
            webbrowser.open_new_tab(ui_url)
        while api.poll() is None and ui.poll() is None:
            if stop is None:
                sleep(0.25)
            elif stop.wait(0.25):
                return
        raise LaunchError("行程服务或页面已经退出，请查看终端中的信息。")


def main() -> int:
    parser = argparse.ArgumentParser(description="启动个人出行助手，默认使用零额度演示。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="使用真实地图与已配置的模型")
    mode.add_argument("--start", action="store_true", help="首次启动时选择示例或真实行程")
    parser.add_argument("--no-browser", action="store_true", help="只显示地址")
    args = parser.parse_args()

    def shutdown(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    try:
        live = choose_live(Path(".env")) if args.start else args.live
        serve(live=live, open_browser=not args.no_browser)
    except KeyboardInterrupt:
        return 0
    except (LaunchError, OSError, EOFError) as error:
        print(f"启动失败 · {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
