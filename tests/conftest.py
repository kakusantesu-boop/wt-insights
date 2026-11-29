"""测试间共享的进程内状态复位。"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _reset_auth_rate_limits():
    """登录限速是进程级的，所有 TestClient 请求又都来自同一个「IP」。

    不在用例之间复位的话，整套测试里累计的登录次数会让后面的用例吃到 429。
    只在模块已被导入时才复位 —— 仅装了 Companion 依赖的环境里没有 FastAPI。
    """
    module = sys.modules.get("app.web.accounts_routes")
    if module is not None:
        module.reset_auth_rate_limits()
    yield
