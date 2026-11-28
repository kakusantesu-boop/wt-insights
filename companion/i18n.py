"""Localized strings for the loopback console and Windows companion."""

from __future__ import annotations

import locale
import os
from typing import Final


LANGUAGES: Final = {"zh-CN": "中文", "en": "English", "ru": "Русский"}
DEFAULT_LANGUAGE = "zh-CN"
LANGUAGE_ENV = "WT_COMPANION_LANG"


def language_tag(value: str | None) -> str | None:
    prefix = (value or "").strip().lower().replace("_", "-").split("-", 1)[0]
    if prefix in {"zh", "chinese (simplified)", "chinese (traditional)"}:
        return "zh-CN"
    if prefix in {"en", "english"}:
        return "en"
    if prefix in {"ru", "russian"}:
        return "ru"
    return None


def current_language(*, use_system_locale: bool = False) -> str:
    language = language_tag(os.getenv(LANGUAGE_ENV))
    if language is None and use_system_locale:
        language = language_tag(locale.getlocale()[0])
    return language or DEFAULT_LANGUAGE


def browser_language(header: str) -> str | None:
    preferences: list[tuple[float, str]] = []
    for entry in header.split(","):
        tag, _, quality = entry.partition(";")
        language = language_tag(tag)
        if language is None:
            continue
        try:
            weight = float(quality.strip().removeprefix("q=")) if quality else 1.0
        except ValueError:
            continue
        if 0 < weight <= 1:
            preferences.append((weight, language))
    return max(preferences, key=lambda item: item[0])[1] if preferences else None


def user_text(zh: str, en: str, ru: str) -> str:
    """Translate a standalone terminal message."""
    return (zh, en, ru)[tuple(LANGUAGES).index(current_language())]


# Entries are ordered Chinese, English, Russian. Keys prefixed with js. are
# passed to the browser for status messages generated after a poll or a save.
DASHBOARD_STRINGS = {
    "title": ("Companion 本机控制台 · 水表鸡", "Companion local console · WT Insights", "Локальная консоль Companion · WT Insights"),
    "brand": ("水表鸡 Companion", "WT Insights Companion", "WT Insights Companion"),
    "local_only": ("本机控制台 · 仅 127.0.0.1 可见", "Local console · 127.0.0.1 only", "Локальная консоль · только 127.0.0.1"),
    "language": ("语言", "Language", "Язык"),
    "hero_title": ("采集与设置", "Capture and settings", "Сбор данных и настройки"),
    "hero_description": (
        "Companion 读取本机 8111 接口并识别计分板。服务器查找名单上的玩家战绩、计算威胁度。",
        "Companion reads the local 8111 interface and recognizes the scoreboard. The server looks up player statistics, and calculates threat ratings.",
        "Companion считывает данные из локального интерфейса 8111 и распознаёт таблицу результатов. Сервер запрашивает статистику игроков, и оценивает угрозу.",
    ),
    "open_viewer": ("打开对局面板", "Open match panel", "Открыть страницу боя"),
    "no_session": ("尚未建立对局会话", "No match session yet", "Сеанс боя ещё не создан"),
    "diagnostics": ("采集诊断", "Capture diagnostics", "Диагностика сбора данных"),
    "telemetry": ("本机 8111 接口", "Local 8111 interface", "Локальный интерфейс 8111"),
    "roster": ("计分板识别", "Scoreboard recognition", "Распознавание таблицы результатов"),
    "upload": ("上报服务器", "Server upload", "Отправка на сервер"),
    "loading": ("读取中…", "Loading…", "Загрузка…"),
    "connecting": ("正在连接本机 Companion…", "Connecting to the local Companion…", "Подключение к локальному Companion…"),
    "current_ocr": ("当前 OCR 识别配置", "Current OCR configuration", "Текущая конфигурация OCR"),
    "active_values": ("本次启动实际生效的值", "Values in use for this run", "Настройки текущего запуска"),
    "resolution": ("显示器分辨率", "Display resolution", "Разрешение экрана"),
    "awaiting_resolution": ("等待识别", "Awaiting detection", "Ожидание определения"),
    "scale": ("OCR 比例档", "OCR scale", "Масштаб OCR"),
    "auto": ("自动", "Automatic", "Автоматически"),
    "profile": ("当前配置档", "Current profile", "Текущий профиль"),
    "awaiting_profile": ("等待选择", "Awaiting selection", "Ожидание выбора"),
    "current_monitor": ("当前显示器", "Current monitor", "Текущий монитор"),
    "key": ("计分板键", "Scoreboard key", "Клавиша таблицы результатов"),
    "selection": ("选择方式", "Selection mode", "Способ выбора"),
    "scoreboard_contents": ("计分板内容", "Scoreboard contents", "Данные в таблице результатов"),
    "nickname": ("昵称", "Nicknames", "Псевдонимы"),
    "calibration_start": (
        "用这些命令重新校准坐标。校准图片只保存在本机。依次运行",
        "Run these commands to recalibrate. Calibration images stay on this machine. First run",
        "Для калибровки выполните эти команды. Калибровочные изображения остаются на этом компьютере. Сначала выполните",
    ),
    "calibration_next": ("，然后运行", ", then", ", затем"),
    "calibration_file": ("校准文件", "calibration-file", "файл-калибровки"),
    "calibration_end": ("，最后运行", ", and finally run", ", а затем выполните"),
    "calibration_check": ("确认能派生出配置档。", "to confirm that an OCR profile can be derived.", "для проверки, что профиль OCR может быть построен."),
    "next_settings": ("下次启动配置", "Settings for the next run", "Настройки следующего запуска"),
    "restart_required": ("保存后重启 Companion 生效", "Restart Companion after saving", "После сохранения перезапустите Companion"),
    "local_settings": ("本机识别设置", "Local recognition settings", "Локальные настройки распознавания"),
    "auto_detection": ("自动识别", "Detect automatically", "Определять автоматически"),
    "manual_dimensions": ("手动宽高", "Enter width and height", "Указать ширину и высоту"),
    "width": ("宽度", "Width", "Ширина"),
    "height": ("高度", "Height", "Высота"),
    "monitor": ("显示器", "Monitor", "Монитор"),
    "monitor_placeholder": ("auto 或编号", "auto or a number", "auto или номер"),
    "numeric_ids": ("计分板显示的是数字 ID", "Scoreboard shows numeric IDs", "В таблице отображаются числовые ID"),
    "numeric_ids_help": (
        "在游戏里将玩家名改成数字 ID 后勾选。数字更容易识别，服务器也能按 ID 直接查询。",
        "Select this after the game is configured to display numeric player IDs. OCR reads digits more reliably, and the server can look up players by ID.",
        "Включите после того, как настроите показ числовых ID игроков в игре. OCR точнее распознаёт цифры, а сервер может запрашивать игроков по ID.",
    ),
    "key_help": ("支持 Tab、A-Z、F1-F24、Mouse1-Mouse5 等", "For example, Tab, A–Z, F1–F24 or Mouse1–Mouse5", "Например, Tab, A–Z, F1–F24 или Mouse1–Mouse5"),
    "save": ("保存本机设置", "Save local settings", "Сохранить локальные настройки"),
    "unchanged": ("尚未修改", "No changes yet", "Изменений пока нет"),
    "settings_help": (
        "重启 Companion 后会应用本机设置并重新初始化 OCR。要清除本机覆盖并恢复",
        "Companion applies the local settings and reinitializes OCR on restart. To remove the overrides and restore",
        "При перезапуске Companion применит локальные настройки и заново запустит OCR. Чтобы сбросить локальные настройки и вернуться к",
    ),
    "reset_run": ("中的配置，运行", ", run", ", выполните"),
    "period": ("。", ".", "."),
    "footnote": (
        "控制台仅在本机提供服务。截图留在本机，Companion 会向配置的服务器上报对局和名单数据。服务器令牌不会传给浏览器。",
        "This console is served on this machine only. Screenshots stay local. Companion sends match and roster data to the configured server. The browser never receives the server token.",
        "Консоль доступна только на этом компьютере. Снимки экрана остаются локальными. Companion отправляет данные боя и составов на настроенный сервер. Браузер не получает токен сервера.",
    ),
    "js.telemetry_idle": ("已连接 · 未在对局", "Connected · no match", "Подключено · боя нет"),
    "js.telemetry_candidate": ("疑似开局，确认中", "Checking for a match", "Проверка начала боя"),
    "js.telemetry_active": ("对局进行中", "Match in progress", "Идёт бой"),
    "js.telemetry_ending": ("对局收尾中", "Match ending", "Бой завершается"),
    "js.telemetry_unavailable": ("连接不上", "Cannot connect", "Нет подключения"),
    "js.telemetry_hint": (
        "确认战雷正在运行，且本机 8111 未被防火墙拦下",
        "Check that War Thunder is running and your firewall allows local access to port 8111",
        "Проверьте, что War Thunder запущен и брандмауэр разрешает локальный доступ к порту 8111",
    ),
    "js.unknown_status": ("状态未知", "Unknown status", "Неизвестное состояние"),
    "js.last_read": ("最近读到 {time}", "Last read {time}", "Последнее чтение в {time}"),
    "js.roster_unavailable": ("名单暂不可用", "Roster unavailable", "Составы недоступны"),
    "js.roster_waiting": ("等待计分板", "Waiting for scoreboard", "Ожидание таблицы результатов"),
    "js.roster_hint": (
        "开局后按住计分板键（默认 Tab）即可识别双方",
        "Hold the scoreboard key during a match (Tab by default) to capture both teams",
        "Во время боя удерживайте клавишу таблицы результатов (по умолчанию Tab), чтобы распознать обе команды",
    ),
    "js.recognized": ("识别 {count} 人", "Players recognized: {count}", "Распознано игроков: {count}"),
    "js.teams": ("我方 {friendly} · 敌方 {enemy}", "Allies {friendly} · opponents {enemy}", "Союзники {friendly} · противники {enemy}"),
    "js.upload_idle": ("尚未上报", "No upload yet", "Отправок пока нет"),
    "js.upload_ok": ("上报正常", "Upload successful", "Данные отправлены"),
    "js.upload_retrying": ("上报重试中", "Retrying upload", "Повторная отправка"),
    "js.upload_failed": ("上报失败", "Upload failed", "Ошибка отправки"),
    "js.last_upload": ("最近成功 {time}", "Last success {time}", "Последняя успешная отправка в {time}"),
    "js.viewer_session": ("会话 {id}", "Session {id}", "Сеанс {id}"),
    "js.first_resolution": ("等待首次识别", "Awaiting initial detection", "Ожидание первого определения"),
    "js.monitor_number": ("显示器 {number}", "Monitor {number}", "Монитор {number}"),
    "js.manual_selection": ("手动指定", "Manual selection", "Выбрано вручную"),
    "js.auto_selection": ("自动选择", "Automatic selection", "Выбрано автоматически"),
    "js.scoreboard_userids": ("数字 ID（识别更准）", "Numeric IDs (more reliable)", "Числовые ID (точнее)"),
    "js.connection_running": ("本机 Companion 运行中", "Local Companion is running", "Локальный Companion запущен"),
    "js.connection_online": ("本机 Companion 运行中 · 更新于 {time}", "Local Companion is running · updated at {time}", "Companion запущен · обновлено в {time}"),
    "js.connection_offline": ("Companion 已停止或无法访问，本页数据不再更新", "Companion is stopped or unavailable. This page is no longer updating.", "Companion остановлен или недоступен. Страница больше не обновляется."),
    "js.custom_scale": ("{value}%（当前配置）", "{value}% (current setting)", "{value}% (текущая настройка)"),
    "js.settings_saved": ("已保存，重启 Companion 后生效", "Saved. Restart Companion to apply.", "Сохранено. Перезапустите Companion, чтобы применить настройки."),
    "js.settings_current": ("当前启动配置", "Current startup settings", "Текущие настройки запуска"),
    "js.settings_unavailable": ("本机设置暂时无法读取", "Cannot read local settings", "Не удалось прочитать локальные настройки"),
    "js.settings_bad_resolution": ("请输入有效的显示器宽度和高度", "Enter a valid display width and height", "Введите допустимую ширину и высоту экрана"),
    "js.settings_bad_scale": ("请选择自动、75% 或 100% 比例档", "Choose Automatic, 75% or 100%", "Выберите автоматический масштаб, 75% или 100%"),
    "js.settings_bad_monitor": ("显示器请填写 auto 或 1-64", "Enter auto or a monitor number from 1 to 64", "Введите auto или номер монитора от 1 до 64"),
    "js.settings_bad_key": ("请填写计分板键", "Enter the scoreboard key", "Укажите клавишу таблицы результатов"),
    "js.settings_saving": ("正在保存…", "Saving…", "Сохранение…"),
    "js.settings_save_error": ("本机设置保存失败", "Could not save local settings", "Не удалось сохранить локальные настройки"),
}


def dashboard_strings(language: str) -> dict[str, str]:
    index = tuple(LANGUAGES).index(language)
    return {key: values[index] for key, values in DASHBOARD_STRINGS.items()}


_LAUNCHER_STRINGS = {
    "title": ("水表鸡 Companion", "WT Insights Companion", "WT Insights Companion"),
    "close": ("按回车关闭…", "Press Enter to close…", "Нажмите Enter, чтобы закрыть окно…"),
    "old_python": (
        "跳过 Python {found}。需要 {minimum} 或更新版本。",
        "Skipping Python {found}. Python {minimum} or later is required.",
        "Python {found} пропущен. Требуется Python {minimum} или новее.",
    ),
    "setup": ("准备运行环境", "Prepare the environment", "Подготовка окружения"),
    "setup_help": (
        "首次准备可能用几分钟，请保持网络连接。",
        "First-time setup can take a few minutes. Stay connected to the Internet.",
        "Подготовка при первом запуске может занять несколько минут. Не отключайте интернет.",
    ),
    "missing_python": ("没有找到可用的 Python。", "A supported Python installation was not found.", "Не найдена подходящая версия Python."),
    "install_python": (
        "请安装 Python {minimum} 或更新版本。{url}",
        "Install Python {minimum} or later. {url}",
        "Установите Python {minimum} или новее. {url}",
    ),
    "path_help": (
        "安装时勾选 “Add python.exe to PATH”，装完重新运行本程序。",
        "Select “Add python.exe to PATH” during setup, then run the launcher again.",
        "При установке выберите «Add python.exe to PATH», затем запустите Companion снова.",
    ),
    "creating_venv": ("用 {python} 创建独立环境…", "Creating a virtual environment with {python}…", "Создание виртуального окружения с {python}…"),
    "venv_failed": ("创建运行环境失败。", "Could not create the virtual environment.", "Не удалось создать виртуальное окружение."),
    "venv_hint": (
        "检查剩余磁盘空间和安装目录的写入权限。",
        "Check free disk space and write permissions for the package folder.",
        "Проверьте свободное место на диске и право записи в папку программы.",
    ),
    "install_dependencies": ("安装依赖", "Install dependencies", "Установка зависимостей"),
    "dependencies_help": (
        "OCR 依赖较大，首次安装可能要几分钟。",
        "OCR dependencies are large and can take a few minutes to install.",
        "Зависимости OCR занимают много места. Установка может занять несколько минут.",
    ),
    "dependencies_failed": ("依赖安装失败。", "Could not install the dependencies.", "Не удалось установить зависимости."),
    "dependencies_hint": (
        "检查网络连接和上面的 pip 报错。",
        "Check your connection and the pip error above.",
        "Проверьте подключение к интернету и сообщение об ошибке pip выше.",
    ),
    "models_copied": (
        "已复制 {count} 个随包提供的 OCR 模型。",
        "Copied {count} bundled OCR models.",
        "Скопированы модели OCR из комплекта ({count}).",
    ),
    "missing_config": ("缺少 {filename}。", "{filename} is missing.", "Файл {filename} не найден."),
    "extract_all": (
        "解压整个压缩包，并在解压目录中运行启动器。",
        "Extract the entire archive and run the launcher from the extracted folder.",
        "Распакуйте весь архив и запустите программу из распакованной папки.",
    ),
    "config_error": (
        "无法读取 {filename} 的服务器地址。检查 server.base_url，远程服务器请填写 HTTPS 地址。",
        "Cannot read the server URL in {filename}. Check server.base_url and use HTTPS for a remote server.",
        "Не удалось прочитать адрес сервера из {filename}. Проверьте server.base_url. Для удалённого сервера используйте HTTPS.",
    ),
    "wrong_saved_token": (
        "token.txt 内没有有效格式的设备令牌，请重新填写。",
        "token.txt does not contain a valid-looking device token. Enter it again.",
        "Формат токена устройства в token.txt неверен. Введите токен снова.",
    ),
    "device_token": ("填写设备令牌", "Enter a device token", "Ввод токена устройства"),
    "token_help": (
        "设备令牌将对局关联到你的账号。请勿共享令牌。",
        "A device token associates matches with your account. Keep it private.",
        "Токен устройства связывает бои с вашей учётной записью. Храните его в секрете.",
    ),
    "open_account": ("1. 在浏览器中打开 {url}", "1. Open {url} in your browser.", "1. Откройте {url} в браузере."),
    "generate": ("2. 登录后生成设备令牌。", "2. Sign in and generate a device token.", "2. Войдите и создайте токен устройства."),
    "copy_once": (
        "3. 复制以 wtd_ 开头的令牌。页面只显示一次。",
        "3. Copy the token starting with wtd_. The page shows it once.",
        "3. Скопируйте токен с префиксом wtd_. Страница показывает его один раз.",
    ),
    "paste_token": ("粘贴令牌后按回车。", "Paste the token and press Enter. ", "Вставьте токен и нажмите Enter. "),
    "invalid_token": ("令牌应以 wtd_ 开头，请重新粘贴。", "The token must start with wtd_. Paste it again.", "Токен должен начинаться с wtd_. Вставьте его снова."),
    "saved_token": (
        "已保存到 {filename}，下次启动会读取这个文件。",
        "Saved to {filename}. The launcher will read it next time.",
        "Токен сохранён в {filename}. При следующем запуске он будет прочитан из файла.",
    ),
    "starting": ("启动", "Start", "Запуск"),
    "running": (
        "Companion 正在运行。关闭此窗口会停止采集。",
        "Companion is running. Closing this window stops capture.",
        "Companion запущен. Закрытие этого окна остановит сбор данных.",
    ),
    "dashboard_hint": (
        "浏览器会自动打开控制台。若未打开，使用下面日志中的一次性链接。",
        "The browser opens the local console. If it does not open, use the one-time link in the log below.",
        "Браузер откроет локальную консоль. Если это не произошло, воспользуйтесь одноразовой ссылкой в журнале ниже.",
    ),
    "stopped": ("已停止。", "Stopped.", "Остановлено."),
    "exit_code": ("Companion 异常退出，代码 {code}。详见上面的日志。", "Companion stopped with code {code}. See the log above.", "Companion завершился с кодом {code}. Подробности в журнале выше."),
    "exit_hint": ("排查方法见《使用教程.txt》。", "See Guide.en.txt for troubleshooting.", "Инструкции по устранению неполадок приведены в Guide.ru.txt."),
}


def launcher_strings(language: str) -> dict[str, str]:
    index = tuple(LANGUAGES).index(language)
    return {key: values[index] for key, values in _LAUNCHER_STRINGS.items()}
