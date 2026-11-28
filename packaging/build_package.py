"""组装水表鸡 Companion 的一键启动包。

    .venv/Scripts/python.exe packaging/build_package.py

产物：packaging/dist/水表鸡V<版本>.zip（版本取自 companion.__version__）

写成脚本而不是手工拷贝，是因为漏一个文件的表现是"用户那边报一个看不懂的
ImportError"，而不是构建时报错 —— 那种漏法只有下一个用户帮你发现。
"""

from __future__ import annotations

import shutil
from importlib.util import find_spec
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from companion import __version__ as COMPANION_VERSION  # noqa: E402

#: 包名里的版本。取自 companion.__version__ —— 同一个数字也会随
#: create_session 上报，出问题时才能对上"用户跑的是哪一版"。
RELEASE = f"水表鸡V{COMPANION_VERSION.rsplit('.', 1)[0]}"
PACKAGING = ROOT / "packaging"
DIST = PACKAGING / "dist"
STAGE = DIST / RELEASE

# 客户端真正需要的东西。app/ 不在其中：companion 只依赖 nickname_text。
FILES = [
    "nickname_text.py",
    "requirements-client.txt",
    "requirements-ocr.txt",
]
DIRS = ["companion", "calibrations"]

# 随包预置的 OCR 语种模型。rapidocr 的 wheel 只带基础三件，这两个是运行时
# 按需下载的；战雷昵称大量是西里尔和拉丁字母，不预置的话用户第一次按计分板
# 键就会卡在下载上，离线机器直接失败。
SEED_MODELS = ("cyrillic_PP-OCRv5_rec_mobile.onnx", "latin_PP-OCRv5_rec_mobile.onnx")


def build_exe() -> Path:
    exe = DIST / "启动水表鸡.exe"
    print("── 构建启动器 ──")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--onefile", "--console",
         "--name", "启动水表鸡", "--icon", str(PACKAGING / "app.ico"),
         "--paths", str(ROOT), "--distpath", str(DIST),
         "--workpath", str(PACKAGING / "build"),
         "--specpath", str(PACKAGING), "--noconfirm",
         str(PACKAGING / "launcher.py")],
        check=True, cwd=str(ROOT),
    )
    if not exe.exists():
        raise SystemExit("启动器没构建出来")
    return exe


def make_config() -> str:
    """分发用的配置：基于 example，但默认开 OCR —— 用户装它就是为了这个。"""

    text = (ROOT / "companion.yaml.example").read_text(encoding="utf-8")
    marker = "  # 默认安全模式：只读取手工准备的 JSON，不访问屏幕。\n  provider: file"
    if marker not in text:
        raise SystemExit("companion.yaml.example 的 provider 段变了，改这里")
    return text.replace(
        marker,
        "  # 分发包默认走屏幕 OCR —— 装客户端就是为了自动识别计分板。\n"
        "  # 想退回只读 JSON 的安全模式，把下面改成 file。\n"
        "  provider: ocr",
    )


def stage(exe: Path) -> None:
    print("── 组装 ──")
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)

    shutil.copy2(exe, STAGE / exe.name)
    for guide in ("使用教程.txt", "Guide.en.txt", "Guide.ru.txt"):
        shutil.copy2(PACKAGING / guide, STAGE / guide)
    (STAGE / "companion.yaml").write_text(make_config(), encoding="utf-8")

    for name in FILES:
        shutil.copy2(ROOT / name, STAGE / name)
    for name in DIRS:
        shutil.copytree(
            ROOT / name, STAGE / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

    models = STAGE / "models"
    models.mkdir()
    rapidocr = find_spec("rapidocr")
    if rapidocr is None or not rapidocr.origin:
        raise SystemExit("Install requirements-ocr.txt in the Python environment used for this build.")
    source = Path(rapidocr.origin).parent / "models"
    missing = [m for m in SEED_MODELS if not (source / m).exists()]
    if missing:
        raise SystemExit(
            f"缺少要预置的语种模型：{missing}\n"
            "先在本机跑一次 OCR 让 rapidocr 把它们下下来，再重新打包。"
        )
    for name in SEED_MODELS:
        shutil.copy2(source / name, models / name)


def zip_it() -> Path:
    target = DIST / f"{RELEASE}.zip"
    if target.exists():
        target.unlink()
    print("── 打包 ──")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(STAGE.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(STAGE.parent))
    return target


def check_requirements_are_ascii() -> None:
    """requirements 必须是纯 ASCII，否则用户那边 pip 直接崩。

    pip 用系统区域编码读 requirements（中文 Windows 上是 GBK/cp936）。
    文件里只要有一个 UTF-8 中文字符，pip 就抛 UnicodeDecodeError 退出，
    而构建机默认 UTF-8 时完全测不出来 —— 这个坑已经让一个用户装不上一次了。
    """

    for name in ("requirements-client.txt", "requirements-ocr.txt"):
        data = (ROOT / name).read_bytes()
        bad = [(i, b) for i, b in enumerate(data) if b > 127]
        if bad:
            i, b = bad[0]
            raise SystemExit(
                f"{name} 第 {i} 字节是 0x{b:02x}，不是 ASCII。\n"
                "pip 会用 GBK 去解它然后崩掉。注释请改成英文。"
            )


def main() -> int:
    check_requirements_are_ascii()
    stage(build_exe())
    target = zip_it()
    size = target.stat().st_size / 1024 / 1024
    print(f"\n完成：{target}  ({size:.1f} MB)")
    print(f"解压后目录：{STAGE.name}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
