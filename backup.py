"""数据库备份：本地轮转 + 可选上传 R2。

用 SQLite 的在线备份 API（不是 cp）—— WAL 模式下直接复制文件可能拿到
撕裂的快照，而 backup() 会拿一致性视图，且不阻塞正在服务的网站。

默认只做本地轮转。配置 .env.r2 后可将备份上传至自己的 R2 存储桶。

    python backup.py                    # 备份 + 轮转
    python backup.py --keep 30
    python backup.py --r2-config .env.r2
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.db import DEFAULT_DB_PATH  # noqa: E402


def snapshot(db_path: Path, out_dir: Path) -> Path:
    """用 SQLite 在线备份 API 取一致性快照，再 gzip。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    raw = out_dir / f"wt-{stamp}.sqlite3"

    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(raw)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()

    gz = raw.with_suffix(".sqlite3.gz")
    with open(raw, "rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)
    raw.unlink()
    return gz


def rotate(out_dir: Path, keep: int) -> list[Path]:
    files = sorted(out_dir.glob("wt-*.sqlite3.gz"))
    doomed = files[:-keep] if len(files) > keep else []
    for path in doomed:
        path.unlink()
    return doomed


def load_r2_config(path: Path) -> dict | None:
    """读 .env.r2。缺文件或缺字段就跳过上传，不报错。"""
    if not path.exists():
        return None
    cfg = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        cfg[key.strip()] = value.strip().strip('"').strip("'")
    required = {"R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"}
    if not required <= cfg.keys():
        print(f"R2 配置缺字段 {sorted(required - cfg.keys())}，跳过上传")
        return None
    return cfg


def upload_r2(path: Path, cfg: dict) -> bool:
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        print("未装 boto3，跳过 R2 上传")
        return False

    client = boto3.client(
        "s3", endpoint_url=cfg["R2_ENDPOINT"],
        aws_access_key_id=cfg["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=cfg["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 2}),
    )
    key = f"{cfg.get('R2_PREFIX', 'wt-insights')}/{path.name}"
    try:
        client.upload_file(str(path), cfg["R2_BUCKET"], key)
        print(f"已上传 R2: s3://{cfg['R2_BUCKET']}/{key}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"R2 上传失败（本地备份不受影响）: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="备份 wt-insights 数据库")
    ap.add_argument("--db", default=os.environ.get("WT_DB", DEFAULT_DB_PATH))
    ap.add_argument("--out", default="backups")
    ap.add_argument("--keep", type=int, default=14, help="本地保留几份")
    ap.add_argument("--r2-config", default=".env.r2")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"数据库不存在: {db_path}")
        return 1

    out_dir = Path(args.out)
    gz = snapshot(db_path, out_dir)
    size_mb = gz.stat().st_size / 1024 / 1024
    print(f"已备份 {gz}  ({size_mb:.2f} MB, 源库 {db_path.stat().st_size/1024/1024:.2f} MB)")

    dropped = rotate(out_dir, args.keep)
    if dropped:
        print(f"轮转删除 {len(dropped)} 份旧备份")

    cfg = load_r2_config(Path(args.r2_config))
    if cfg:
        upload_r2(gz, cfg)
    else:
        print("未配置 R2，仅保留本地备份")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
