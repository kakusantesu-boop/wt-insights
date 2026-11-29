"""Docker 构建上下文：Dockerfile 里 COPY 的每个文件都必须没被 .dockerignore 排除。

.dockerignore 用的是「先 * 全排除、再逐条放行」的白名单写法。往 Dockerfile 里加
COPY 却忘了在这里放行，`docker compose up --build` 会在 COPY 那一步直接失败
（a2d160a 加 `COPY tools/` 时就踩过）。这里按 Docker 的匹配规则复刻一遍：
规则按顺序匹配、最后一条命中的生效，文件本身或任一上级目录命中都算命中。
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    out = ""
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            if pattern[i + 1 : i + 2] == "*":
                i += 1
                if pattern[i + 1 : i + 2] == "/":
                    i += 1
                    out += "(.*/)?"
                else:
                    out += ".*"
            else:
                out += "[^/]*"
        elif char == "?":
            out += "[^/]"
        else:
            out += re.escape(char)
        i += 1
    return re.compile(f"^{out}$")


def _rules() -> list[tuple[bool, re.Pattern[str]]]:
    rules = []
    for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        include = line.startswith("!")
        pattern = line[1:].strip() if include else line
        pattern = pattern.strip("/") or "."
        rules.append((include, _pattern_regex(pattern)))
    return rules


def _excluded(relative: str, rules) -> bool:
    parts = relative.split("/")
    candidates = [relative] + ["/".join(parts[:n]) for n in range(1, len(parts))]
    excluded = False
    for include, regex in rules:
        if any(regex.match(candidate) for candidate in candidates):
            excluded = not include
    return excluded


def _copy_sources() -> list[str]:
    sources: list[str] = []
    for line in (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8").splitlines():
        words = shlex.split(line, comments=True)
        if not words or words[0].upper() not in {"COPY", "ADD"}:
            continue
        args = words[1:]
        if any(arg.startswith("--from") for arg in args):
            continue           # 多阶段构建里的 COPY 不读构建上下文
        paths = [arg for arg in args if not arg.startswith("--")]
        sources.extend(paths[:-1])
    return sources


def _files_under(source: str) -> list[str]:
    path = ROOT / source
    if path.is_file():
        return [source.strip("/")]
    files = []
    for item in path.rglob("*"):
        if item.is_file() and "__pycache__" not in item.parts and item.suffix != ".pyc":
            files.append(item.relative_to(ROOT).as_posix())
    return files


def test_every_copied_path_is_in_the_build_context() -> None:
    rules = _rules()
    sources = _copy_sources()
    assert sources, "Dockerfile 里没有找到 COPY 指令"
    missing = []
    for source in sources:
        files = _files_under(source)
        assert files, f"COPY 源 {source} 在仓库里不存在"
        missing.extend(f for f in files if _excluded(f, rules))
    assert missing == [], f".dockerignore 排除了 Dockerfile 需要的文件：{missing[:10]}"


def test_secrets_stay_out_of_the_build_context() -> None:
    rules = _rules()
    for secret in ("accounts.yaml", "companion.yaml", "token.txt", ".env",
                   "data/wt.sqlite3", "backups/wt.sqlite3.gz"):
        assert _excluded(secret, rules), f"{secret} 不该进入 Docker 构建上下文"
