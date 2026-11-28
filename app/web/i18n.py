"""Language selection and translation for the server-rendered website."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request
from fastapi.templating import Jinja2Templates

DEFAULT_LOCALE = "zh-CN"
LOCALE_COOKIE = "wt_lang"
LANGUAGES = {"zh-CN": "简体中文", "en": "English", "ru": "Русский"}
_LANGUAGE_CODES = {"zh": "zh-CN", "en": "en", "ru": "ru"}
_WEB = Path(__file__).parent
_MESSAGES = {
    locale: json.loads((_WEB / "locales" / f"{locale}.json").read_text(encoding="utf-8"))
    for locale in ("en", "ru")
}
_CLIENT_MESSAGES = {
    "vehicleRange": "{start}–{end} / {total} 辆",
    "vehicleCount": "{count} / {total} 辆",
    "heatKd": "格内总击杀 ÷ 总死亡",
    "heatWinrate": "格内总胜场 ÷ 总任务数（胜+负），50% 为中性色",
    "heatKr": "格内总击杀 ÷ 总出击（出击含同局重生）",
    "heatMissions": "格内总任务数（胜+负），看这个玩家在哪些区段投入最多",
    "threat": "威胁",
    "winrate": "胜率",
    "avgScore": "场均分",
    "missions": "任务数",
    "unresolved": "等待解析 ID",
    "resolving": "正在解析 ID",
    "fetching": "正在查询战绩",
    "noStats": "该模式无榜单数据",
    "playerNotFound": "未找到玩家 ID",
    "ambiguous": "昵称对应多个玩家",
    "failed": "查询失败",
    "refreshFailed": "刷新失败，显示旧数据",
    "dataReady": "数据就绪",
    "connecting": "连接中",
    "waitingRoster": "等待名单",
    "processing": "数据处理中",
    "statsReady": "战绩已就绪",
    "matchEnded": "战局已结束",
    "threatGrade": "威胁等级 {grade}",
    "waitingThreat": "等待威胁评级",
    "unknownPlayer": "未知玩家",
    "playerUnavailable": "服务器暂时无法取得该玩家数据",
    "playerCount": "玩家：{count}",
    "readyCount": "{ready} 就绪",
    "readyAndThreats": "{ready} 就绪 · {high} 高威胁",
    "criticalRisk": "极高风险",
    "highRisk": "高风险",
    "mediumRisk": "中风险",
    "lowRisk": "低风险",
    "unknownRisk": "风险未知",
    "keyVehicles": "重点载具",
    "advice": "建议：{text}",
    "noSummary": "本场暂无总结",
    "awaitingData": "等待数据",
    "noAiSummary": "本场战局暂无 AI 总结",
    "originalStats": "玩家原始统计仍保留在上方表格中，可继续查看详细页面。",
    "summaryPlaceholder": "战术摘要将在这里出现",
    "summaryHelp": "双方战绩完成后，可展示高威胁玩家、重点载具与交战建议。",
    "analysisComplete": "分析完成",
    "noOverview": "模型未返回概览。",
    "warning": "数据提示：{text}",
    "uploadEnded": "上传已结束",
    "uploadOffline": "本机上传已中断",
    "uploadDelayedBy": "本机上传延迟 · {seconds} 秒",
    "uploadDelayed": "本机上传延迟",
    "uploadOnline": "上传正常",
    "waitingCompanion": "等待本机助手",
    "streamEnded": "数据流已结束",
    "streamOnline": "实时连接正常",
    "streamPolling": "实时连接中断，轮询重试",
    "streamConnecting": "正在建立连接",
    "sortAscending": "按{metric}从低到高",
    "sortDescending": "按{metric}从高到低",
    "progress": "{ready} / {total} 就绪",
    "progressDescription": "识别 {recognized} 人，解析 {resolved} 人，战绩就绪 {ready} 人",
    "awaitingPacket": "等待首个数据包",
    "justUpdated": "数据刚刚更新",
    "updatedAt": "更新于 {time}",
    "liveMatch": "实时对局",
    "unknownMap": "地图待确认",
    "unknownBattleMode": "模式待确认",
    "battleTitle": "{domain}{mode}",
    "battleAir": "空战",
    "battleGround": "陆战",
    "battleNaval": "海战",
    "modeArcade": "街机",
    "modeRealistic": "历史",
    "modeSimulator": "全真",
    "matchNotFound": "对局不存在",
    "connectionFailed": "连接失败",
}


def explicit_locale(request: Request) -> str | None:
    choice = request.query_params.get("lang")
    if choice in LANGUAGES:
        return choice
    return None


def _browser_locale(header: str) -> str | None:
    preferred = []
    for entry in header.split(","):
        tag, _, parameter = entry.strip().partition(";")
        locale = _LANGUAGE_CODES.get(tag.lower().split("-", 1)[0])
        weight = 1.0
        if parameter:
            name, _, value = parameter.strip().partition("=")
            if name.strip().lower() != "q":
                continue
            try:
                weight = float(value.strip())
            except ValueError:
                continue
        if locale and 0 < weight <= 1:
            preferred.append((weight, locale))
    if preferred:
        return max(preferred, key=lambda item: item[0])[1]
    return None


def get_locale(request: Request) -> str:
    chosen = explicit_locale(request) or request.cookies.get(LOCALE_COOKIE)
    if chosen in LANGUAGES:
        return chosen
    return _browser_locale(request.headers.get("accept-language", "")) or DEFAULT_LOCALE


def translate(locale: str, message: str, **values) -> str:
    if not isinstance(message, str):
        return message
    result = _MESSAGES.get(locale, {}).get(message, message)
    return result.format(**values) if values else result


def _locale_links(request: Request) -> list[dict]:
    # Keep search filters and login targets, but avoid repeating credential values.
    path = "/" + request.url.path.lstrip("/")
    if request.method == "POST" and path in {"/account/device", "/account/invite"}:
        path = "/account"
    omitted = {"lang", "admin", "token"}
    if path != "/register":
        omitted.add("invite")
    query = [(key, value) for key, value in request.query_params.multi_items()
             if key not in omitted]
    return [{"locale": locale, "label": label,
             "href": f"{path}?{urlencode([*query, ('lang', locale)])}"}
            for locale, label in LANGUAGES.items()]


_MODE_LABELS = {"arcade": "街机", "historical": "历史", "simulation": "全真"}
_DOMAIN_LABELS = {"air": "空战", "ground": "陆战", "naval": "海战"}


def _context(request: Request) -> dict:
    locale = get_locale(request)

    def text(message, **values):
        return translate(locale, message, **values)

    def battle_name(battle):
        domain = _DOMAIN_LABELS.get(battle.get("domain"))
        mode = _MODE_LABELS.get(battle.get("mode"))
        if domain and mode:
            return text("{domain}{mode}", domain=text(domain), mode=text(mode))
        label = battle.get("label") or "实时对局"
        # Live/account lists include the legacy, concatenated display label.
        for category in _DOMAIN_LABELS.values():
            if label.startswith(category) and label[len(category):] in _MODE_LABELS.values():
                return text("{domain}{mode}", domain=text(category), mode=text(label[len(category):]))
        return text(label)

    def mode_name(mode, *, full=False):
        label = _MODE_LABELS.get(mode, mode)
        return text(f"{label}战斗" if full else label)

    def vehicle_name(row, *, full=False):
        if locale == "zh-CN":
            full_name = row.get("display_name_full") if full else None
            return full_name or row.get("title") or row.get("name") or row.get("unit", "")
        if locale == "ru" and row.get("display_name_ru"):
            return row["display_name_ru"]
        return row.get("display_name_en") or row.get("unit") or row.get("title") or row.get("name", "")

    def number(value, digits=0):
        formatted = format(value, f",.{digits}f") if digits else f"{value:,}"
        if locale == "ru":
            return formatted.replace(",", "\u202f").replace(".", ",")
        return formatted

    def auth_error(message):
        minimum = message.removeprefix("密码至少 ").removesuffix(" 位")
        if message.startswith("密码至少 ") and minimum.isascii() and minimum.isdigit():
            return text("密码至少 {length} 位", length=minimum)
        return text(message)

    return {
        "auth_error": auth_error,
        "locale": locale,
        "battle_name": battle_name,
        "mode_name": mode_name,
        "vehicle_name": vehicle_name,
        "num": number,
        "_": text,
        "languages": _locale_links(request),
        "client_messages": {key: text(value) for key, value in _CLIENT_MESSAGES.items()},
    }


templates = Jinja2Templates(directory=str(_WEB / "templates"), context_processors=[_context])
