# -*- coding: utf-8 -*-
"""
Чистая логика AutoSerialConsole.

Здесь нет ни Kivy, ни Android-зависимостей — модуль можно импортировать и
тестировать на обычном компьютере:

    python -m unittest discover -s tests -v
"""

import re

AUTO = "Авто"
BAUD_DETECT_ORDER = [9600, 115200, 38400, 57600, 19200, 2400, 4800, 1200, 230400]
APP_VERSION = "1.1"
GOOD_THRESHOLD = 0.85
MIN_ACCEPT = 0.60
# Ранний выход: короткая «удачная» пачка печатных байт на неверной скорости
# больше не останавливает подбор.
EARLY_EXIT_SCORE = 0.92
EARLY_EXIT_MIN_BYTES = 16
PROMPT_SCORE = 0.50
PROMPT_MIN_BYTES = 4

# Окно пробы. total — жёсткий потолок, idle — тишина с начала пробы
# или после последнего принятого байта. Проверяется ДО блокирующего чтения.
PROBE_TOTAL = 2.0
PROBE_IDLE = 1.2

EOL_CHOICES = ("CR", "LF", "CRLF")
EOL_BYTES = {"CR": b"\r", "LF": b"\n", "CRLF": b"\r\n"}

# Только если 8N1 не дотянул до MIN_ACCEPT. Не полная матрица.
FALLBACK_FRAMES = (
    (9600, 7, "E", 1),
    (9600, 8, "E", 1),
    (115200, 8, "E", 1),
)

_PRINTABLE = set(range(0x20, 0x7F)) | {0x09, 0x0A, 0x0D, 0x08, 0x1B}

# вендор -> консольные скорости (приоритет)
VENDOR_DB = {
    "(не задан)": [],
    "D-Link": [9600, 115200],
    "Cisco": [9600],
    "MikroTik": [115200],
    "Eltex": [115200, 9600],
    "3Com/H3C": [38400, 9600, 115200],
    "Huawei": [9600, 38400, 115200],
    "HP/Aruba": [9600],
    "Juniper": [9600],
    "Zyxel": [9600, 115200],
    "TP-Link": [38400, 9600],
    "QTECH": [115200, 9600],
}

# Шаблоны намеренно с \b: иначе "IOS" срабатывает на "BIOS"/"kiosk",
# а "VRP" — на случайный текст в баннере.
VENDOR_PATTERNS = [
    (r"\bD-?Link\b|DES-\d|DGS-\d", "D-Link"),
    (r"\b3Com\b|Baseline Switch|Comware|\bH3C\b|\bcmw\d", "3Com/H3C"),
    (r"\bHuawei\b|\bVRP\b|Quidway", "Huawei"),
    (r"\bCisco\b|\bIOS\b|Catalyst", "Cisco"),
    (r"\bMikroTik\b|RouterOS", "MikroTik"),
    (r"\bEltex\b|MES\d", "Eltex"),
    (r"\bAruba\b|\bHP\b|ProCurve", "HP/Aruba"),
    (r"\bJuniper\b|Junos", "Juniper"),
    (r"\bZyxel\b", "Zyxel"),
    (r"\bTP-?Link\b", "TP-Link"),
    (r"\bQtech\b", "QTECH"),
]

# Классы интерфейсов USB, которые заведомо не являются последовательным портом
# (аудио, HID, still image, принтер, mass storage, хаб, видео).
_EXCLUDED_IFACE_CLASSES = frozenset({1, 3, 6, 7, 8, 9, 14})


def score_readability(data):
    """Доля «читаемых» байт. Используется для автоподбора скорости."""
    if not data:
        return 0.0
    good = sum(1 for b in data if b in _PRINTABLE)
    ratio = good / len(data)
    n = len(data)
    if n < 8:
        return ratio * (n / 8.0)
    return ratio


def detect_vendor(text):
    """Вернуть название вендора по баннеру или None."""
    if not text:
        return None
    for pat, name in VENDOR_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            return name
    return None


def build_baud_order(selected_baud, vendor):
    """Список скоростей для проверки: явная скорость либо AUTO + приоритет вендора."""
    if selected_baud != AUTO:
        try:
            return [int(selected_baud)]
        except (TypeError, ValueError):
            pass
    bauds = list(BAUD_DETECT_ORDER)
    for b in reversed(VENDOR_DB.get(vendor, [])):
        if b in bauds:
            bauds.remove(b)
            bauds.insert(0, b)
    return bauds


def is_probably_serial(usb_device):
    """Отсеять явно не-serial USB-устройства (флешки, клавиатуры, хабы).

    При любой ошибке устройство НЕ скрывается: лучше показать лишнее,
    чем потерять рабочий переходник.
    """
    try:
        count = usb_device.getInterfaceCount()
        if not count:
            return True
        for i in range(count):
            if usb_device.getInterface(i).getInterfaceClass() not in _EXCLUDED_IFACE_CLASSES:
                return True
        return False
    except Exception:
        return True


_CHIP_EXACT = {
    (0x1A86, 0x7523): "CH340",
    (0x1A86, 0x7522): "CH340",
    (0x1A86, 0x5523): "CH341",
    (0x1A86, 0x55D4): "CH9102",
    (0x10C4, 0xEA60): "CP2102",
    (0x10C4, 0xEA70): "CP2105",
    (0x10C4, 0xEA71): "CP2108",
    (0x067B, 0x2303): "PL2303",
    (0x0403, 0x6001): "FT232",
    (0x0403, 0x6015): "FT231X",
}
_CHIP_VENDOR = {
    0x1A86: "CH34x",
    0x10C4: "CP210x",
    0x0403: "FTDI",
    0x067B: "PL2303",
}

_PROMPT_RE = re.compile(
    r"(?:login|user\s*name|username|password)\s*:|"
    r"routeros|"
    r"(?:^|[\r\n])[^\r\n]{0,48}[>#]\s*$",
    re.IGNORECASE,
)


def chip_name(vid, pid):
    """Короткое имя моста USB-COM по VID/PID. Неизвестное — «USB-COM»."""
    try:
        vid = int(vid)
        pid = int(pid)
    except (TypeError, ValueError):
        return "USB-COM"
    if (vid, pid) in _CHIP_EXACT:
        return _CHIP_EXACT[(vid, pid)]
    return _CHIP_VENDOR.get(vid, "USB-COM")


def format_device_label(vid, pid, device_name):
    """Подпись адаптера: чип и VID/PID, путь ядра — вторично."""
    try:
        vid_i = int(vid)
        pid_i = int(pid)
    except (TypeError, ValueError):
        return "USB-COM · %s" % device_name
    return "%s · VID:%04x PID:%04x · %s" % (
        chip_name(vid_i, pid_i), vid_i, pid_i, device_name)


def eol_bytes(name):
    """Байты окончания строки. Неизвестное имя — CR (консоли Cisco/Huawei)."""
    return EOL_BYTES.get(name, b"\r")


def frame_label(baud, bytesize=8, parity="N", stopbits=1):
    return "%d %d%s%d" % (int(baud), int(bytesize), parity, int(stopbits))


def apply_ctrl(text):
    """Буквы строки как Ctrl-коды: c -> ^C. Остальное — как UTF-8."""
    out = bytearray()
    for ch in text or "":
        low = ch.lower()
        if "a" <= low <= "z":
            out.append(ord(low) - 96)
        elif ch == " ":
            out.append(0)
        else:
            out.extend(ch.encode("utf-8", "replace"))
    return bytes(out)


def console_text(data):
    if not data:
        return ""
    return bytes(data).decode("utf-8", "replace")


def has_console_prompt(data):
    if not data:
        return False
    return _PROMPT_RE.search(console_text(data)) is not None


def is_confident_match(data):
    """Достаточно ли выборки, чтобы остановить подбор и открыть терминал.

    Семь случайных печатных байт (типичный шум неверной скорости) — нет.
    Либо длинный читаемый фрагмент, либо узнаваемый приглашение.
    """
    if not data:
        return False
    score = score_readability(data)
    if (has_console_prompt(data) and score >= PROMPT_SCORE
            and len(data) >= PROMPT_MIN_BYTES):
        return True
    if len(data) >= EARLY_EXIT_MIN_BYTES and score >= EARLY_EXIT_SCORE:
        return True
    return False


def confirm_holds(first_score, first_data, second_data):
    """Повторная проба не должна опровергать первую.

    Пустой второй ответ — норма для баннера, который печатается один раз,
    но только если первая выборка сама по себе уверенная. Мусор на повторе
    (низкая читаемость при заметной длине) скорость бракует.
    """
    if not second_data:
        return is_confident_match(first_data)
    second = score_readability(second_data)
    if has_console_prompt(second_data) and second >= PROMPT_SCORE:
        return True
    if len(second_data) >= 8 and second < 0.40:
        return False
    if is_confident_match(second_data):
        return True
    return second >= MIN_ACCEPT and first_score >= MIN_ACCEPT


class ProbeWindow(object):
    """Срок пробы, который считается до блокирующего USB-чтения.

    Иначе in_waiting на 250 мс съедает короткий idle-бюджет и медленный
    баннер приходит уже после выхода из цикла.
    """

    def __init__(self, total=PROBE_TOTAL, idle=PROBE_IDLE):
        self.total = float(total)
        self.idle = float(idle)
        self.deadline = 0.0
        self.idle_until = 0.0

    def start(self, now):
        now = float(now)
        self.deadline = now + self.total
        self.idle_until = now + self.idle

    def remaining(self, now):
        return min(self.deadline, self.idle_until) - float(now)

    def tick(self, now):
        return self.remaining(now) > 0

    def on_data(self, now):
        now = float(now)
        self.idle_until = min(self.deadline, now + self.idle)


# ============================================================================
#  ANSI / управляющие последовательности
# ============================================================================

_ANSI_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-9;?]*[ -/]*[@-~]"           # CSI: ESC [ ... финальный байт
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: ESC ] ... BEL или ESC \
    r"|[()][0-9A-Za-z]"                # designation: ESC ( B и т.п.
    r"|[@-Z\\-_]"                      # двухсимвольные ESC-последовательности
    r")"
)

# Хвост, который может оказаться началом разрезанной последовательности.
_ANSI_INCOMPLETE_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-9;?]*[ -/]*"
    r"|\][^\x07\x1b]*(?:\x1b)?"
    r"|[()]"
    r")?$"
)

# Управляющие символы, которые не показываем. Backspace (\x08) и DEL (\x7f)
# сохраняем: их обрабатывает TerminalModel (удаление символа).
_CONTROL_RE = re.compile(r"[\x00-\x07\x0b\x0c\x0e-\x1f]")


class AnsiFilter(object):
    """Удаляет ANSI-последовательности, корректно склеивая разрезанные чанки."""

    MAX_PENDING = 256

    def __init__(self):
        self._pending = ""

    def reset(self):
        self._pending = ""

    def feed(self, text):
        if not text:
            return ""
        text = self._pending + text
        self._pending = ""

        m = _ANSI_INCOMPLETE_RE.search(text)
        if m is not None:
            self._pending = text[m.start():]
            if len(self._pending) > self.MAX_PENDING:
                # Битый/незавершённый поток: не держим его вечно.
                self._pending = ""
            text = text[:m.start()]

        text = _ANSI_RE.sub("", text)
        return _CONTROL_RE.sub("", text)


# ============================================================================
#  Модель терминала (перевод строки, CR, backspace, табы, ограничение буфера)
# ============================================================================

TAB_SIZE = 4
MAX_LINE_CHARS = 4000


class TerminalModel(object):
    """Хранит текст терминала, корректно обрабатывая \r, \b и \t.

    completed — завершённые строки, current — текущая строка (список символов).
    trimmed — сколько завершённых строк удалено с начала; нужно представлению,
    чтобы вовремя убирать старые Label-ы.
    """

    def __init__(self, max_lines=2000, trim_step=25):
        self.max_lines = max(1, int(max_lines))
        self.trim_step = max(1, int(trim_step))
        self.completed = []
        self.current = []
        self.cursor = 0
        self.trimmed = 0

    def clear(self):
        self.completed = []
        self.current = []
        self.cursor = 0
        self.trimmed = 0

    def display_lines(self):
        """Строки для отображения (последняя — текущая, может быть пустой)."""
        return self.completed + ["".join(self.current)]

    @property
    def text(self):
        return "\n".join(self.display_lines())

    def feed(self, text):
        if not text:
            return

        completed = self.completed
        current = self.current
        cursor = self.cursor

        for ch in text:
            if ch == "\n":
                completed.append("".join(current))
                current.clear()
                cursor = 0
            elif ch == "\r":
                cursor = 0
            elif ch == "\b" or ch == "\x7f":
                if cursor > 0:
                    del current[cursor - 1]
                    cursor -= 1
            elif ch == "\t":
                spaces = TAB_SIZE - (cursor % TAB_SIZE)
                for _ in range(spaces):
                    if cursor < len(current):
                        current[cursor] = " "
                    else:
                        current.append(" ")
                    cursor += 1
            elif ch < " ":
                # прочие управляющие символы не показываем
                continue
            else:
                if cursor < len(current):
                    current[cursor] = ch
                else:
                    current.append(ch)
                cursor += 1

        self.cursor = cursor
        self._trim()

    def _trim(self):
        if len(self.completed) > self.max_lines:
            excess = len(self.completed) - self.max_lines
            drop = ((excess + self.trim_step - 1) // self.trim_step) * self.trim_step
            drop = min(drop, len(self.completed))
            if drop:
                del self.completed[:drop]
                self.trimmed += drop

        # Защита от одной бесконечной строки (например, битого потока).
        if len(self.current) > MAX_LINE_CHARS:
            drop = len(self.current) - MAX_LINE_CHARS
            del self.current[:drop]
            self.cursor = max(0, self.cursor - drop)
