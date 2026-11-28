"""Prepare the portable Companion environment and start the client."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from companion.i18n import LANGUAGE_ENV, current_language, launcher_strings

LANG = current_language(use_system_locale=True)
STRINGS = launcher_strings(LANG)
MIN_PYTHON = (3, 11)
TOKEN_PATTERN = re.compile(r"^wtd_[A-Za-z0-9_-]{10,}$")
PYTHON_DOWNLOAD = "https://www.python.org/downloads/"

# 打包后 sys.frozen 为真，资源在 exe 同目录；源码运行时在仓库根
PACKAGE_ROOT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
VENV = PACKAGE_ROOT / ".venv"
TOKEN_FILE = PACKAGE_ROOT / "token.txt"
CONFIG = PACKAGE_ROOT / "companion.yaml"
MODELS_SEED = PACKAGE_ROOT / "models"


def msg(key: str, **values: object) -> str:
    return STRINGS[key].format(**values)


def say(message: str = "") -> None:
    print(message, flush=True)


def rule(title: str) -> None:
    say()
    say(f"── {title} " + "─" * max(0, 46 - len(title) * 2))


def die(message: str, *hints: str) -> NoReturn:
    say()
    say("!! " + message)
    for hint in hints:
        say("   " + hint)
    say()
    input(msg("close"))
    raise SystemExit(1)


def child_env(**extra: str) -> dict[str, str]:
    """子进程一律走 UTF-8。

    中文 Windows 的默认编码是 GBK，而这个包的解压路径、配置文件和 pip 要读的
    requirements 都可能含中文。曾经就因为 requirements 里一行中文注释，pip 在
    用户机上直接 UnicodeDecodeError 崩掉 —— 而构建机默认 UTF-8，测不出来。
    """

    return dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", **extra)


def venv_python() -> Path:
    return VENV / "Scripts" / "python.exe"


def find_system_python() -> str | None:
    """找一个够新的 Python。优先 py 启动器，它在 Windows 上最可靠。"""

    for probe in (["py", "-3", "-c"], ["python", "-c"], ["python3", "-c"]):
        try:
            done = subprocess.run(
                probe + ["import sys;print('%d.%d' % sys.version_info[:2])"],
                capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode != 0:
            continue
        try:
            major, minor = (int(x) for x in done.stdout.strip().split("."))
        except ValueError:
            continue
        if (major, minor) >= MIN_PYTHON:
            return " ".join(probe[:-1])
        say(msg("old_python", found=f"{major}.{minor}", minimum=".".join(map(str, MIN_PYTHON))))
    return None


def ensure_venv() -> None:
    if venv_python().exists():
        return
    rule(msg("setup"))
    say(msg("setup_help"))
    base = find_system_python()
    if base is None:
        die(
            msg("missing_python"),
            msg("install_python", minimum=".".join(map(str, MIN_PYTHON)), url=PYTHON_DOWNLOAD),
            msg("path_help"),
        )
    say(msg("creating_venv", python=base))
    if subprocess.run(base.split() + ["-m", "venv", str(VENV)],
                      env=child_env()).returncode != 0:
        die(msg("venv_failed"), msg("venv_hint"))


def pip_install() -> None:
    marker = VENV / ".deps-ok"
    if marker.exists():
        return
    rule(msg("install_dependencies"))
    say(msg("dependencies_help"))
    files = [PACKAGE_ROOT / "requirements-client.txt", PACKAGE_ROOT / "requirements-ocr.txt"]
    args = [str(venv_python()), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    for f in files:
        if f.exists():
            args += ["-r", str(f)]
    if subprocess.run(args, env=child_env()).returncode != 0:
        die(msg("dependencies_failed"), msg("dependencies_hint"))
    marker.write_text("ok", encoding="utf-8")


def seed_models() -> None:
    """把随包附带的语种模型放进 rapidocr，省掉首次识别时的联网下载。

    rapidocr 的 wheel 只带基础三件（检测/识别/方向），西里尔和拉丁这两个
    语种模型是运行时按需下载的。战雷昵称大量是这两种字母，所以这里预置：
    否则用户第一次按计分板键时会卡在下载上，离线机器直接失败。
    """

    if not MODELS_SEED.is_dir():
        return
    target = next(VENV.glob("Lib/site-packages/rapidocr/models"), None)
    if target is None:
        return
    copied = 0
    for src in MODELS_SEED.glob("*.onnx"):
        dst = target / src.name
        if not dst.exists():
            shutil.copy2(src, dst)
            copied += 1
    if copied:
        say(msg("models_copied", count=copied))


def account_url() -> str:
    # After installing dependencies, use the same YAML parser and URL validator as the client.
    script = (
        "import sys; "
        "from companion.api_client import CompanionApiClient; "
        "from companion.config import load_settings; "
        "settings = load_settings(sys.argv[1]); "
        "print(CompanionApiClient(settings.server_base_url, None).base_url + '/account')"
    )
    try:
        result = subprocess.run(
            [str(venv_python()), "-c", script, str(CONFIG)],
            cwd=PACKAGE_ROOT, env=child_env(), capture_output=True, encoding="utf-8",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        die(msg("config_error", filename=CONFIG.name))
    if result.returncode or not result.stdout.strip():
        die(msg("config_error", filename=CONFIG.name))
    return result.stdout.strip()


def read_token(account: str) -> str:
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if TOKEN_PATTERN.match(token):
            return token
        say(msg("wrong_saved_token"))
    rule(msg("device_token"))
    say(msg("token_help"))
    say()
    say(msg("open_account", url=account))
    say(msg("generate"))
    say(msg("copy_once"))
    say()
    while True:
        token = input(msg("paste_token")).strip()
        if TOKEN_PATTERN.match(token):
            TOKEN_FILE.write_text(token, encoding="utf-8")
            say(msg("saved_token", filename=TOKEN_FILE.name))
            return token
        say(msg("invalid_token"))


def run_companion(token: str) -> int:
    rule(msg("starting"))
    env = child_env(WT_COMPANION_TOKEN=token, **{LANGUAGE_ENV: LANG})
    say(msg("running"))
    say(msg("dashboard_hint"))
    say()
    return subprocess.run(
        [str(venv_python()), "-m", "companion", "run", "--config", str(CONFIG)],
        cwd=str(PACKAGE_ROOT), env=env,
    ).returncode


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    say("=" * 52)
    say(f"  {msg('title')}")
    say("=" * 52)
    try:
        if not CONFIG.is_file():
            die(msg("missing_config", filename=CONFIG.name), msg("extract_all"))
        ensure_venv()
        pip_install()
        seed_models()
        token = read_token(account_url())
        code = run_companion(token)
    except KeyboardInterrupt:
        say()
        say(msg("stopped"))
        return 0
    if code != 0:
        say()
        say("!! " + msg("exit_code", code=code))
        say(msg("exit_hint"))
        input(msg("close"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
