# -*- coding: utf-8 -*-
"""
AutoSerialConsole (Android) — автоподбор параметров USB-COM и терминал
коммутатора через USB-OTG.

Подключение: телефон --[OTG]-- переходник USB-COM -- консоль коммутатора.

Версия 1.1:
- окно пробы считается до блокирующего USB-чтения (короткий таймаут пробы);
- после open/close — пауза, DTR/RTS не дёргаются на каждой скорости;
- уверенное совпадение подтверждается повторным чтением;
- один поток ввода-вывода, порт закрывается только после join;
- экран подключения и экран сессии разделены, журнал подбора не смешивается
  с консолью.
"""

import codecs
import os
import queue
import threading
import time

import kivy
from kivy.app import App
from kivy.clock import Clock, mainthread
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.label import Label
from kivy.uix.button import Button
from kivy.uix.textinput import TextInput
from kivy.uix.spinner import Spinner
from kivy.uix.scrollview import ScrollView
from kivy.core.window import Window

from serial_core import (
    APP_VERSION,
    AUTO,
    BAUD_DETECT_ORDER,
    EOL_BYTES,
    EOL_CHOICES,
    FALLBACK_FRAMES,
    MIN_ACCEPT,
    PROBE_IDLE,
    PROBE_TOTAL,
    VENDOR_DB,
    AnsiFilter,
    ProbeWindow,
    TerminalModel,
    apply_ctrl,
    build_baud_order,
    chip_name,
    confirm_holds,
    detect_vendor,
    eol_bytes,
    format_device_label,
    frame_label,
    is_confident_match,
    is_probably_serial,
    score_readability,
)

USB_OK = False
_USB_ERR = ""
try:
    from usb4a import usb
    from usbserial4a import serial4a
    USB_OK = True
except Exception as _e:
    usb = None
    serial4a = None
    _USB_ERR = str(_e)


# Сессия: usbserial4a блокирует in_waiting на этот таймаут.
READ_TIMEOUT_MS = 250
# Проба: короткий таймаут, чтобы idle-бюджет не съедался одним чтением.
PROBE_READ_TIMEOUT_MS = 60
SETTLE_AFTER_OPEN = 0.15
SETTLE_AFTER_CLOSE = 0.25
PERM_WAIT_SEC = 45.0
TX_QUEUE_MAX = 256
TX_WRITE_TIMEOUT = 0.5
TERM_MAX_LINES = 2000
TERM_CHUNK_LINES = 25
LINK_IDLE_SEC = 5.0

_BG = (13 / 255.0, 17 / 255.0, 23 / 255.0, 1)
_TEXT = (0.788, 0.820, 0.851, 1)
_MUTED = (0.62, 0.66, 0.72, 1)
_OK = (0.40, 0.78, 0.48, 1)
_WARN = (0.92, 0.75, 0.28, 1)
_ERR = (0.90, 0.40, 0.36, 1)
_BTN = {
    "primary": (0.13, 0.50, 0.30, 1),
    "muted": (0.20, 0.23, 0.28, 1),
    "stop": (0.28, 0.32, 0.38, 1),
    "warn": (0.45, 0.32, 0.12, 1),
    "armed": (0.55, 0.38, 0.12, 1),
}
_STATUS = {
    "info": _TEXT,
    "ok": _OK,
    "warn": _WARN,
    "err": _ERR,
}


def _mono_font_path():
    try:
        path = os.path.join(kivy.kivy_data_dir, "fonts", "RobotoMono-Regular.ttf")
        if os.path.isfile(path):
            return path
    except Exception:
        pass
    return "Roboto"


def _button(text, kind="muted", **kwargs):
    params = dict(
        text=text,
        background_normal="",
        background_down="",
        background_color=_BTN[kind],
        color=(0.93, 0.94, 0.96, 1),
        font_size="15sp",
    )
    params.update(kwargs)
    return Button(**params)


def _spinner(**kwargs):
    params = dict(
        background_normal="",
        background_color=(0.16, 0.18, 0.22, 1),
        color=_TEXT,
        font_size="14sp",
    )
    params.update(kwargs)
    return Spinner(**params)


def _label(text, **kwargs):
    params = dict(
        text=text,
        color=_MUTED,
        font_size="14sp",
        halign="left",
        valign="middle",
    )
    params.update(kwargs)
    lbl = Label(**params)
    lbl.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
    return lbl


class AutoSerialApp(App):
    def build(self):
        self.title = "AutoSerialConsole %s" % APP_VERSION
        self.device = None
        self.device_map = {}
        self.port = None

        self._scan_stop = threading.Event()
        self._perm_stop = threading.Event()
        self._io_stop = threading.Event()
        self._io_thread = None
        self._scanning = False
        self._perm_waiting = False
        self._mode = "setup"

        self._rx_lock = threading.Lock()
        self._rx_chunks = []
        self._rx_text = ""
        self._tx_queue = queue.Queue()

        self._term = TerminalModel(TERM_MAX_LINES, TERM_CHUNK_LINES)
        self._ansi = AnsiFilter()
        self._chunk_labels = []
        self._rendered_trimmed = 0
        self._scroll_pending = False
        self._mono_font = _mono_font_path()

        self._eol_name = "CR"
        self._chip = "USB-COM"
        self._pending = None
        self._ctrl = False
        self._dtr = True
        self._rts = True
        self._history = []
        self._hist_pos = None
        self._log_buf = ""
        self._log_open = False
        self._last_rx = 0.0

        try:
            Window.clearcolor = _BG
        except Exception:
            pass
        try:
            Window.softinput_mode = "below_target"
        except Exception:
            pass

        root = BoxLayout(orientation="vertical", padding=8, spacing=4)

        self.row_dev = BoxLayout(size_hint_y=None, height="48dp", spacing=4)
        self.sp_dev = _spinner(text="(нет устройств)", values=[])
        self.row_dev.add_widget(self.sp_dev)
        self.row_dev.add_widget(_button(
            "Обновить", "muted", size_hint_x=None, width="108dp",
            on_release=lambda *_: self.refresh_devices()))
        root.add_widget(self.row_dev)

        self.row_session = BoxLayout(size_hint_y=None, height=0, opacity=0, spacing=6)
        self.lbl_link = Label(text="●", size_hint_x=None, width="28dp",
                              font_size="18sp", color=_MUTED)
        self.lbl_session = _label("", color=_TEXT, font_size="15sp")
        self.btn_disc = _button(
            "Отключить", "warn", size_hint_x=None, width="120dp",
            disabled=True, on_release=lambda *_: self.disconnect())
        self.row_session.add_widget(self.lbl_link)
        self.row_session.add_widget(self.lbl_session)
        self.row_session.add_widget(self.btn_disc)
        root.add_widget(self.row_session)

        self.row_vendor = BoxLayout(size_hint_y=None, height="44dp", spacing=4)
        self.row_vendor.add_widget(_label("Вендор", size_hint_x=None, width="72dp"))
        self.sp_vendor = _spinner(text="(не задан)", values=list(VENDOR_DB.keys()))
        self.row_vendor.add_widget(self.sp_vendor)
        root.add_widget(self.row_vendor)

        self.row_baud = BoxLayout(size_hint_y=None, height="44dp", spacing=4)
        self.row_baud.add_widget(_label("Скорость", size_hint_x=None, width="72dp"))
        self.sp_baud = _spinner(
            text=AUTO, values=[AUTO] + [str(b) for b in BAUD_DETECT_ORDER])
        self.sp_eol = _spinner(text="CR", values=list(EOL_CHOICES),
                               size_hint_x=None, width="88dp")
        self.row_baud.add_widget(self.sp_baud)
        self.row_baud.add_widget(self.sp_eol)
        root.add_widget(self.row_baud)

        self.row_actions = BoxLayout(size_hint_y=None, height="52dp", spacing=4)
        self.btn_start = _button("Подключить", "primary",
                                 on_release=lambda *_: self.start_scan())
        self.btn_stop = _button("Стоп", "stop", disabled=True,
                                on_release=lambda *_: self.stop_scan(),
                                size_hint_x=None, width="88dp")
        self.row_actions.add_widget(self.btn_start)
        self.row_actions.add_widget(self.btn_stop)
        root.add_widget(self.row_actions)

        self.row_force = BoxLayout(size_hint_y=None, height=0, opacity=0, spacing=4)
        self.btn_force = _button(
            "Подключить всё равно", "warn", disabled=True,
            on_release=lambda *_: self.force_connect())
        self.row_force.add_widget(self.btn_force)
        root.add_widget(self.row_force)

        self.lbl_status = _label("Готово.", size_hint_y=None, height="32dp",
                                 color=_TEXT)
        root.add_widget(self.lbl_status)

        self.btn_log = _button("Журнал ▸", "muted", size_hint_y=None, height="36dp",
                               font_size="13sp",
                               on_release=lambda *_: self._toggle_log())
        root.add_widget(self.btn_log)
        self.log_box = BoxLayout(size_hint_y=None, height=0, opacity=0)
        self.lbl_log = Label(
            text="", color=_MUTED, font_size="12sp", font_name=self._mono_font,
            halign="left", valign="top", size_hint_y=None)
        self.lbl_log.bind(width=lambda w, *_: setattr(w, "text_size", (w.width, None)))
        self.lbl_log.bind(texture_size=lambda w, *_: setattr(
            w, "height", max(w.texture_size[1], 1)))
        self.log_box.add_widget(self.lbl_log)
        root.add_widget(self.log_box)

        self.scroll = ScrollView(do_scroll_x=False, bar_width="4dp")
        self.term_box = BoxLayout(orientation="vertical", size_hint_y=None, spacing=0)
        self.term_box.bind(minimum_height=self.term_box.setter("height"))
        self.scroll.add_widget(self.term_box)
        root.add_widget(self.scroll)

        self.row_keys = BoxLayout(size_hint_y=None, height=0, opacity=0)
        key_scroll = ScrollView(do_scroll_y=False, do_scroll_x=True,
                                bar_width=0, size_hint_y=None, height="46dp")
        key_box = BoxLayout(size_hint_x=None, size_hint_y=None, height="46dp",
                            spacing=4)
        key_box.bind(minimum_width=key_box.setter("width"))
        self._key_buttons = []
        specs = (
            ("Ctrl", self._toggle_ctrl),
            ("^C", lambda *_: self.send_raw(b"\x03")),
            ("Esc", lambda *_: self.send_raw(b"\x1b")),
            ("Tab", lambda *_: self.send_raw(b"\t")),
            ("Break", lambda *_: self.send_break()),
            ("↑", self._hist_prev),
            ("↓", self._hist_next),
        )
        for title, handler in specs:
            btn = _button(title, "muted", size_hint_x=None, width="64dp",
                          font_size="14sp", on_release=handler)
            self._key_buttons.append(btn)
            key_box.add_widget(btn)
        self.btn_ctrl = self._key_buttons[0]
        key_scroll.add_widget(key_box)
        self.row_keys.add_widget(key_scroll)
        root.add_widget(self.row_keys)

        self.row_lines = BoxLayout(size_hint_y=None, height=0, opacity=0, spacing=4)
        self.btn_dtr = _button("DTR вкл", "muted", disabled=True,
                               on_release=lambda *_: self.toggle_dtr())
        self.btn_rts = _button("RTS вкл", "muted", disabled=True,
                               on_release=lambda *_: self.toggle_rts())
        self.row_lines.add_widget(self.btn_dtr)
        self.row_lines.add_widget(self.btn_rts)
        root.add_widget(self.row_lines)

        self.row_input = BoxLayout(size_hint_y=None, height=0, opacity=0, spacing=4)
        self.inp = TextInput(
            multiline=False, hint_text="команда…",
            foreground_color=_TEXT,
            background_color=(0.08, 0.09, 0.12, 1),
            cursor_color=_TEXT,
            font_name=self._mono_font,
            font_size="15sp",
            on_text_validate=lambda *_: self.send_line())
        self.row_input.add_widget(self.inp)
        self.row_input.add_widget(_button(
            "⏎", "primary", size_hint_x=None, width="56dp",
            on_release=lambda *_: self.send_line()))
        root.add_widget(self.row_input)

        self._sync_terminal_view()
        self._apply_mode("setup")
        self._show_force(False)
        self._layout_log()
        self._paint_link("off")

        if not USB_OK:
            self._append("Модуль usbserial4a недоступен.\n"
                         "Это сборка не для Android или библиотека не включена.\n")
            if _USB_ERR:
                self._append("Причина: %s\n" % _USB_ERR)

        Clock.schedule_once(lambda *_: self.refresh_devices(), 0.4)
        Clock.schedule_interval(self._flush_rx, 0.05)
        Clock.schedule_interval(self._watch_devices, 2.0)
        Clock.schedule_interval(self._refresh_link_dot, 1.0)
        return root

    # ----------------------------------------------------------- режим UI ---
    def _set_row(self, row, visible, height):
        row.height = height if visible else 0
        row.opacity = 1 if visible else 0
        row.disabled = not visible

    def _apply_mode(self, mode):
        self._mode = mode
        session = mode == "session"
        self._set_row(self.row_dev, not session, "48dp")
        self._set_row(self.row_vendor, not session, "44dp")
        self._set_row(self.row_baud, not session, "44dp")
        self._set_row(self.row_actions, not session, "52dp")
        self._set_row(self.row_session, session, "48dp")
        self._set_row(self.row_keys, session, "46dp")
        self._set_row(self.row_lines, session, "44dp")
        self._set_row(self.row_input, session, "48dp")
        self.inp.disabled = not session
        for btn in self._key_buttons:
            btn.disabled = not session

    def _show_force(self, show):
        self.btn_force.disabled = not show
        self._set_row(self.row_force, bool(show), "48dp")

    def _toggle_log(self):
        self._log_open = not self._log_open
        self._layout_log()

    def _layout_log(self):
        self.btn_log.text = "Журнал ▾" if self._log_open else "Журнал ▸"
        self.log_box.height = "130dp" if self._log_open else 0
        self.log_box.opacity = 1 if self._log_open else 0

    def _paint_link(self, state):
        colors = {"off": _MUTED, "live": _OK, "idle": _WARN, "lost": _ERR}
        self.lbl_link.color = colors.get(state, _MUTED)

    def _style_ctrl(self):
        if self._ctrl:
            self.btn_ctrl.text = "Ctrl*"
            self.btn_ctrl.background_color = _BTN["armed"]
        else:
            self.btn_ctrl.text = "Ctrl"
            self.btn_ctrl.background_color = _BTN["muted"]

    def _style_lines(self):
        self.btn_dtr.text = "DTR вкл" if self._dtr else "DTR выкл"
        self.btn_rts.text = "RTS вкл" if self._rts else "RTS выкл"
        self.btn_dtr.background_color = _BTN["primary"] if self._dtr else _BTN["muted"]
        self.btn_rts.background_color = _BTN["primary"] if self._rts else _BTN["muted"]

    # ------------------------------------------------------------- USB ------
    def refresh_devices(self, quiet=False):
        if not USB_OK:
            return
        prev = self.sp_dev.text
        prev_names = list(self.sp_dev.values or [])
        self.device_map.clear()
        names = []
        try:
            devs = usb.get_usb_device_list() or []
        except Exception as e:
            if not quiet:
                self._set_status("Ошибка списка USB: %s" % e, "err")
            devs = []

        serial_devs = [d for d in devs if is_probably_serial(d)]
        skipped = len(devs) - len(serial_devs)
        if not serial_devs and devs:
            serial_devs = list(devs)
            skipped = 0

        for d in serial_devs:
            try:
                label = format_device_label(
                    d.getVendorId(), d.getProductId(), d.getDeviceName())
            except Exception:
                label = str(d)
            if label in self.device_map:
                label = "%s #%d" % (label, len(self.device_map) + 1)
            names.append(label)
            self.device_map[label] = d

        changed = names != prev_names
        report = self._mode != "session" and (not quiet or changed)
        if names:
            self.sp_dev.values = names
            if prev in names:
                self.sp_dev.text = prev
            elif not quiet or prev not in names:
                self.sp_dev.text = names[0]
            if report:
                extra = (" (скрыто: %d)" % skipped) if skipped else ""
                level = "ok" if not quiet else "info"
                self._set_status(
                    "Найдено USB-устройств: %d%s" % (len(names), extra), level)
        else:
            self.sp_dev.values = []
            self.sp_dev.text = "(нет устройств)"
            if report:
                self._set_status(
                    "USB-устройства не найдены. Подключите переходник через OTG.",
                    "warn")

    def _selected_device(self):
        return self.device_map.get(self.sp_dev.text)

    def _chip_of(self, dev):
        try:
            return chip_name(dev.getVendorId(), dev.getProductId())
        except Exception:
            return "USB-COM"

    def _watch_devices(self, _dt):
        if not USB_OK or self._scanning or self._perm_waiting:
            return
        self.refresh_devices(quiet=True)
        self._check_link()

    def _check_link(self):
        if self._scanning or self._perm_waiting or self._mode != "session":
            return
        port = self.port
        if port is None:
            return
        reason = None
        try:
            if not port.is_open:
                reason = "порт закрыт"
        except Exception as e:
            reason = str(e)
        if reason is None and self.device is not None and USB_OK:
            try:
                name = self.device.getDeviceName()
                listed = set()
                for d in (usb.get_usb_device_list() or []):
                    try:
                        listed.add(d.getDeviceName())
                    except Exception:
                        continue
                if name not in listed:
                    reason = "USB-устройство отключено"
                elif not usb.has_usb_permission(self.device):
                    reason = "разрешение USB отозвано"
            except Exception:
                return
        if reason:
            self._on_link_lost(port, reason)

    def _refresh_link_dot(self, _dt):
        if self._mode != "session" or self.port is None:
            self._paint_link("off")
            return
        if self._last_rx and (time.time() - self._last_rx) < LINK_IDLE_SEC:
            self._paint_link("live")
        else:
            self._paint_link("idle")

    # ------------------------------------------------------------ подбор ----
    def start_scan(self):
        if not USB_OK:
            self._set_status("usbserial4a недоступен — это не Android-сборка.", "err")
            return
        if self._scanning or self._perm_waiting:
            return
        dev = self._selected_device()
        if dev is None:
            self._set_status("Выберите USB-устройство.", "warn")
            return
        if self.port is not None:
            self.disconnect(silent=True)
        try:
            if not usb.has_usb_permission(dev):
                usb.request_usb_permission(dev)
                self._wait_permission(dev)
                return
        except Exception as e:
            self._log("Не удалось проверить разрешение USB: %s" % e)
        self._begin_scan(dev)

    def stop_scan(self):
        if self._perm_waiting:
            self._perm_stop.set()
            self._set_status("Отменяю ожидание разрешения…", "warn")
            return
        if not self._scanning:
            return
        self._scan_stop.set()
        self._set_status("Останавливаю подбор…", "warn")

    def _wait_permission(self, dev):
        self._perm_stop.clear()
        self._perm_waiting = True
        self.btn_start.disabled = True
        self.btn_stop.disabled = False
        self._set_status("Ожидаю разрешение USB…", "info")
        threading.Thread(target=self._perm_worker, args=(dev,), daemon=True).start()

    def _perm_worker(self, dev):
        granted = False
        steps = int(PERM_WAIT_SEC / 0.5)
        for _ in range(max(1, steps)):
            if self._perm_stop.is_set():
                break
            try:
                if usb.has_usb_permission(dev):
                    granted = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        self._after_permission(dev, granted)

    @mainthread
    def _after_permission(self, dev, granted):
        self._perm_waiting = False
        self.btn_start.disabled = False
        self.btn_stop.disabled = True
        if self._perm_stop.is_set():
            self._set_status("Ожидание разрешения отменено.", "warn")
            return
        if granted:
            self._begin_scan(dev)
        else:
            self._set_status(
                "Разрешение на USB не выдано. Нажмите «Подключить» и подтвердите доступ.",
                "err")

    def _begin_scan(self, dev):
        self.device = dev
        self._chip = self._chip_of(dev)
        self._pending = None
        self._show_force(False)
        self._scan_stop.clear()
        self._scanning = True
        name = self.sp_eol.text
        self._eol_name = name if name in EOL_BYTES else "CR"
        allow_fallback = self.sp_baud.text == AUTO
        bauds = build_baud_order(self.sp_baud.text, self.sp_vendor.text)

        self.btn_start.disabled = True
        self.btn_stop.disabled = False
        self.btn_disc.disabled = True
        self._clear()
        self._clear_log()
        self._log_open = True
        self._layout_log()
        self._apply_mode("setup")
        self._log("Подбор. Окончание строки: %s. Скорости: %s" % (
            self._eol_name, ", ".join(str(b) for b in bauds)))
        self._set_status("Подбор 0/%d" % len(bauds), "info")
        threading.Thread(
            target=self._scan_worker,
            args=(dev, bauds, self._eol_name, allow_fallback),
            daemon=True,
        ).start()

    def _open_port(self, dev, baud, bytesize=8, parity="N", stopbits=1,
                   timeout=0.15, read_timeout_ms=None):
        """Открыть порт. Линии DTR/RTS здесь не трогаем — их ставит сессия."""
        try:
            if not usb.has_usb_permission(dev):
                self._log("%s — нет разрешения USB" % frame_label(
                    baud, bytesize, parity, stopbits))
                return None
        except Exception:
            pass
        try:
            port = serial4a.get_serial_port(
                dev.getDeviceName(),
                baudrate=int(baud),
                bytesize=int(bytesize),
                parity=parity,
                stopbits=int(stopbits),
                timeout=timeout,
            )
        except Exception as e:
            self._log("открытие %s не удалось: %s" % (
                frame_label(baud, bytesize, parity, stopbits), e))
            return None
        if port is None:
            self._log("открытие %s: порт не создан" % frame_label(
                baud, bytesize, parity, stopbits))
            return None
        if not port.is_open:
            try:
                port.open()
            except Exception as e:
                self._log("открытие %s: %s" % (
                    frame_label(baud, bytesize, parity, stopbits), e))
        if not port.is_open:
            try:
                port.close()
            except Exception:
                pass
            self._log("%s — порт не открылся" % frame_label(
                baud, bytesize, parity, stopbits))
            return None
        try:
            port.USB_READ_TIMEOUT_MILLIS = (
                READ_TIMEOUT_MS if read_timeout_ms is None else int(read_timeout_ms))
        except Exception:
            pass
        try:
            port.write_timeout = TX_WRITE_TIMEOUT
        except Exception:
            pass
        time.sleep(SETTLE_AFTER_OPEN)
        try:
            port.reset_input_buffer()
        except Exception:
            pass
        return port

    def _close_port(self, port):
        try:
            if port is not None:
                port.close()
        except Exception:
            pass
        time.sleep(SETTLE_AFTER_CLOSE)

    def _probe_read(self, port, eol_name, total=PROBE_TOTAL, idle=PROBE_IDLE):
        data = bytearray()
        payload = eol_bytes(eol_name)
        try:
            try:
                port.reset_input_buffer()
            except Exception:
                pass
            self._write_probe(port, payload)
            time.sleep(0.08)
            if self._scan_stop.is_set():
                return bytes(data)
            self._write_probe(port, payload)

            window = ProbeWindow(total, idle)
            window.start(time.time())
            while True:
                now = time.time()
                if not window.tick(now) or self._scan_stop.is_set():
                    break
                remain = window.remaining(now)
                if remain <= 0:
                    break
                try:
                    port.USB_READ_TIMEOUT_MILLIS = max(
                        1, min(PROBE_READ_TIMEOUT_MS, int(remain * 1000)))
                except Exception:
                    pass
                started = time.time()
                try:
                    n = port.in_waiting
                except Exception as e:
                    self._log("ошибка чтения: %s" % e)
                    break
                if n:
                    try:
                        chunk = port.read(n) or b""
                    except Exception as e:
                        self._log("ошибка чтения: %s" % e)
                        break
                    if chunk:
                        data += chunk
                        window.on_data(time.time())
                elif time.time() - started < 0.01:
                    # Драйвер вернул 0 сразу — не крутим ядро вхолостую.
                    time.sleep(0.02)
        except Exception as e:
            self._log("ошибка чтения: %s" % e)
        return bytes(data)

    def _write_probe(self, port, payload):
        try:
            port.write(payload)
        except Exception as e:
            self._log("ошибка записи пробы: %s" % e)

    def _scan_worker(self, dev, bauds, eol_name, allow_fallback):
        outcome = None
        aborted = False
        try:
            outcome, aborted = self._scan_impl(dev, bauds, eol_name, allow_fallback)
        except Exception as e:
            self._log("Сбой подбора: %s" % e)
            outcome, aborted = None, False
        self._finish_scan(outcome, aborted)

    def _scan_impl(self, dev, bauds, eol_name, allow_fallback):
        frames = [(b, 8, "N", 1) for b in bauds]
        base_count = len(frames)
        added_fallback = False
        opened_any = False
        best = None
        i = 0
        while i < len(frames):
            if self._scan_stop.is_set():
                return None, True
            baud, bits, parity, stops = frames[i]
            i += 1
            label = frame_label(baud, bits, parity, stops)
            self._set_status(
                "Проверка %d/%d · %s" % (i, len(frames), label), "info")
            port = self._open_port(
                dev, baud, bytesize=bits, parity=parity, stopbits=stops,
                read_timeout_ms=PROBE_READ_TIMEOUT_MS)
            if port is None:
                self._log("%s — пропуск" % label)
                time.sleep(SETTLE_AFTER_CLOSE)
                continue
            opened_any = True
            try:
                data = self._probe_read(port, eol_name)
            finally:
                self._close_port(port)
            if self._scan_stop.is_set():
                return None, True
            score = score_readability(data)
            self._log("%s — %d%% (%d байт)" % (label, int(score * 100), len(data)))
            if best is None or score > best[0]:
                best = (score, baud, bits, parity, stops, data, label)
            if is_confident_match(data):
                break
            if (allow_fallback and opened_any and not added_fallback
                    and i >= base_count and best is not None
                    and best[0] < MIN_ACCEPT
                    and not is_confident_match(best[5])):
                frames.extend(FALLBACK_FRAMES)
                added_fallback = True
                self._log("8N1 слабый — проверяю 7E1/8E1 на 9600 и 115200")

        if self._scan_stop.is_set():
            return None, True
        if best is None:
            return None, False

        score, baud, bits, parity, stops, sample, label = best
        outcome = {
            "score": score,
            "baud": baud,
            "bytesize": bits,
            "parity": parity,
            "stopbits": stops,
            "frame": label,
            "sample": sample,
            "port": None,
            "confident": False,
            "chip": self._chip,
        }
        promising = score >= MIN_ACCEPT or is_confident_match(sample)
        if not promising:
            return outcome, False
        if self._scan_stop.is_set():
            return None, True

        port = self._open_port(
            dev, baud, bytesize=bits, parity=parity, stopbits=stops,
            read_timeout_ms=PROBE_READ_TIMEOUT_MS)
        if port is None:
            self._log("Повторное открытие %s не удалось" % label)
            return outcome, False
        try:
            second = self._probe_read(port, eol_name, total=1.0, idle=0.6)
        except Exception as e:
            self._log("Повторная проверка: %s" % e)
            second = b""
        if self._scan_stop.is_set():
            self._close_port(port)
            return None, True
        if confirm_holds(score, sample, second):
            try:
                port.USB_READ_TIMEOUT_MILLIS = READ_TIMEOUT_MS
            except Exception:
                pass
            outcome["port"] = port
            outcome["confident"] = True
            shown = score_readability(second) if second else score
            self._log("Подтверждено %s (%d%%)" % (label, int(max(score, shown) * 100)))
            return outcome, False
        self._log("Повторная проверка не подтвердила %s" % label)
        self._close_port(port)
        return outcome, False

    @mainthread
    def _finish_scan(self, outcome, aborted=False):
        self._scanning = False
        self.btn_start.disabled = False
        self.btn_stop.disabled = True
        if aborted:
            self._set_status("Подбор остановлен.", "warn")
            self._apply_mode("setup")
            return
        if not outcome:
            self._set_status(
                "Порт не открылся. Проверьте OTG, питание и разрешение USB.",
                "err")
            self._apply_mode("setup")
            return
        port = outcome.get("port")
        if outcome.get("confident") and port is not None:
            self._start_terminal(port, outcome)
            return
        if port is not None:
            try:
                port.close()
            except Exception:
                pass
            outcome["port"] = None
        self._pending = outcome
        self._show_force(True)
        self._apply_mode("setup")
        self._set_status(
            "Уверенность %d%% · %s. «Подключить всё равно» или повторите подбор."
            % (int(outcome["score"] * 100), outcome["frame"]),
            "warn")

    def force_connect(self):
        pending = self._pending
        if not pending or self._scanning or self._perm_waiting:
            return
        dev = self.device or self._selected_device()
        if dev is None:
            self._set_status("Устройство уже отключено.", "err")
            return
        self._scan_stop.clear()
        self._scanning = True
        self.btn_start.disabled = True
        self.btn_stop.disabled = False
        self._show_force(False)
        self._set_status("Открываю %s…" % pending["frame"], "info")
        threading.Thread(
            target=self._force_worker,
            args=(dict(pending), dev, self._eol_name),
            daemon=True,
        ).start()

    def _force_worker(self, pending, dev, eol_name):
        port = None
        try:
            if not self._scan_stop.is_set():
                port = self._open_port(
                    dev, pending["baud"],
                    bytesize=pending["bytesize"],
                    parity=pending["parity"],
                    stopbits=pending["stopbits"],
                    read_timeout_ms=READ_TIMEOUT_MS)
        except Exception as e:
            self._log("Открытие: %s" % e)
            port = None
        self._eol_name = eol_name
        self._force_done(port, pending)

    @mainthread
    def _force_done(self, port, pending):
        self._scanning = False
        self.btn_stop.disabled = True
        self.btn_start.disabled = False
        if self._scan_stop.is_set():
            if port is not None:
                try:
                    port.close()
                except Exception:
                    pass
            self._set_status("Подключение отменено.", "warn")
            self._apply_mode("setup")
            self._show_force(True)
            return
        if port is None:
            self._set_status("Не удалось открыть %s." % pending["frame"], "err")
            self._apply_mode("setup")
            self._show_force(True)
            return
        pending = dict(pending)
        pending["confident"] = False
        pending["port"] = port
        self._start_terminal(port, pending)

    # ---------------------------------------------------------- терминал ----
    def _start_terminal(self, port, outcome):
        self.port = port
        self._pending = None
        self._show_force(False)
        self._io_stop.clear()
        self._ctrl = False
        self._style_ctrl()
        self._dtr = True
        self._rts = True
        self._style_lines()
        self._last_rx = 0.0
        self._chip = outcome.get("chip") or self._chip
        self.lbl_session.text = "%s   ·   %s" % (self._chip, outcome["frame"])
        self._clear()
        note = "" if outcome.get("confident", True) else " · без подтверждения"
        self._append("--- %s%s ---\n" % (outcome["frame"], note))
        self.btn_disc.disabled = False
        self.btn_dtr.disabled = False
        self.btn_rts.disabled = False
        self._apply_mode("session")
        level = "ok" if outcome.get("confident", True) else "warn"
        self._set_status("Соединение %s%s" % (outcome["frame"], note), level)
        self._paint_link("idle")
        self._drain_tx()
        self._io_thread = threading.Thread(
            target=self._io_worker, args=(port,), daemon=True)
        self._io_thread.start()
        self.send_raw(("line", "dtr", True))
        self.send_raw(("line", "rts", True))
        self.send_raw(eol_bytes(self._eol_name))

    def _io_worker(self, port):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while not self._io_stop.is_set() and self.port is port:
            while not self._io_stop.is_set() and self.port is port:
                try:
                    item = self._tx_queue.get_nowait()
                except queue.Empty:
                    break
                if item is None or self.port is not port:
                    return
                try:
                    self._io_handle(port, item)
                except Exception as e:
                    if not self._io_stop.is_set() and self.port is port:
                        self._on_link_lost(port, str(e))
                    return
            if self._io_stop.is_set() or self.port is not port:
                return
            try:
                n = port.in_waiting
            except Exception as e:
                if not self._io_stop.is_set() and self.port is port:
                    self._on_link_lost(port, str(e))
                return
            if not n:
                time.sleep(0.02)
                continue
            try:
                data = port.read(n)
            except Exception as e:
                if not self._io_stop.is_set() and self.port is port:
                    self._on_link_lost(port, str(e))
                return
            if not data or self.port is not port:
                continue
            text = decoder.decode(data)
            if text:
                with self._rx_lock:
                    self._rx_chunks.append(text)

    def _io_handle(self, port, item):
        if isinstance(item, tuple) and item:
            kind = item[0]
            if kind == "break":
                self._io_break(port, float(item[1]))
                return
            if kind == "line":
                setattr(port, item[1], bool(item[2]))
                return
        port.write(item)

    def _io_break(self, port, duration):
        duration = 0.25 if duration <= 0 else duration
        if hasattr(port, "send_break"):
            port.send_break(duration)
        elif hasattr(port, "break_condition"):
            port.break_condition = True
            time.sleep(duration)
            port.break_condition = False
        else:
            self._set_status("Драйвер не поддерживает BREAK", "warn")
            return
        self._append("[BREAK %.0f мс]\n" % (duration * 1000))

    @mainthread
    def _on_link_lost(self, port, err):
        if self.port is not None and self.port is not port:
            return
        self._paint_link("lost")
        self._append("\n[связь потеряна: %s]\n" % err)
        self.disconnect(silent=True)
        self._set_status("Связь потеряна: %s" % err, "err")

    def _flush_rx(self, _dt=0):
        with self._rx_lock:
            if not self._rx_chunks:
                return
            raw = "".join(self._rx_chunks)
            self._rx_chunks.clear()
        text = self._ansi.feed(raw)
        if not text:
            return
        self._last_rx = time.time()
        self._paint_link("live")
        self._term.feed(text)
        self._render_terminal()
        self._rx_text = (self._rx_text + text)[-4000:]
        vendor = detect_vendor(self._rx_text)
        if vendor and self.sp_vendor.text == "(не задан)":
            self.sp_vendor.text = vendor
            if self._mode == "session":
                self._set_status("Похоже на: %s" % vendor, "info")

    def send_line(self, *_):
        text = self.inp.text
        self.inp.text = ""
        if text:
            self._history.append(text)
            if len(self._history) > 100:
                del self._history[:-100]
        self._hist_pos = None
        if self._ctrl:
            payload = apply_ctrl(text) + eol_bytes(self._eol_name)
            self._ctrl = False
            self._style_ctrl()
        else:
            payload = text.encode("utf-8", "replace") + eol_bytes(self._eol_name)
        self.send_raw(payload)

    def send_raw(self, data):
        if self.port is None:
            self._set_status("Нет соединения.", "warn")
            return
        if self._tx_queue.qsize() > TX_QUEUE_MAX:
            self._set_status("Очередь переполнена, команда не отправлена.", "warn")
            return
        self._tx_queue.put(data)

    def send_break(self):
        if self.port is None:
            self._set_status("BREAK доступен после подключения.", "warn")
            return
        self.send_raw(("break", 0.25))

    def _toggle_ctrl(self, *_):
        if self.port is None:
            return
        self._ctrl = not self._ctrl
        self._style_ctrl()

    def toggle_dtr(self):
        if self.port is None:
            return
        self._dtr = not self._dtr
        self._style_lines()
        self.send_raw(("line", "dtr", self._dtr))

    def toggle_rts(self):
        if self.port is None:
            return
        self._rts = not self._rts
        self._style_lines()
        self.send_raw(("line", "rts", self._rts))

    def _hist_prev(self, *_):
        if not self._history or self.port is None:
            return
        if self._hist_pos is None:
            self._hist_pos = len(self._history) - 1
        else:
            self._hist_pos = max(0, self._hist_pos - 1)
        self.inp.text = self._history[self._hist_pos]

    def _hist_next(self, *_):
        if self._hist_pos is None or self.port is None:
            return
        self._hist_pos += 1
        if self._hist_pos >= len(self._history):
            self._hist_pos = None
            self.inp.text = ""
        else:
            self.inp.text = self._history[self._hist_pos]

    def _drain_tx(self):
        while True:
            try:
                self._tx_queue.get_nowait()
            except queue.Empty:
                break

    def disconnect(self, silent=False):
        self._io_stop.set()
        self._drain_tx()
        self._tx_queue.put(None)
        thread = self._io_thread
        self._io_thread = None
        if (thread is not None and thread is not threading.current_thread()
                and thread.is_alive()):
            thread.join(1.0)

        port = self.port
        self.port = None
        if port is not None:
            try:
                port.close()
            except Exception:
                pass

        with self._rx_lock:
            self._rx_chunks.clear()

        self.btn_disc.disabled = True
        self.btn_dtr.disabled = True
        self.btn_rts.disabled = True
        self._dtr = True
        self._rts = True
        self._style_lines()
        self._ctrl = False
        self._style_ctrl()
        if not self._scanning:
            self.btn_start.disabled = False
            self.btn_stop.disabled = True
        if self._mode == "session" or not self._scanning:
            self._apply_mode("setup")
        self._paint_link("off")
        if not silent:
            self._append("\n--- Соединение закрыто ---\n")
            self._set_status("Соединение закрыто.", "info")

    # ------------------------------------------------------------- вид ------
    def _new_term_label(self):
        lbl = Label(
            text="", size_hint_y=None, halign="left", valign="top",
            markup=False, font_name=self._mono_font, font_size="15sp",
            color=_TEXT)
        lbl.bind(width=lambda w, *_: setattr(w, "text_size", (w.width, None)))
        lbl.bind(texture_size=lambda w, *_: setattr(
            w, "height", max(w.texture_size[1], 1)))
        return lbl

    def _render_terminal(self):
        pinned = self.scroll.scroll_y <= 0.02
        self._sync_terminal_view()
        if pinned and not self._scroll_pending:
            self._scroll_pending = True
            Clock.schedule_once(self._scroll_bottom, 0)

    def _scroll_bottom(self, *_):
        self._scroll_pending = False
        self.scroll.scroll_y = 0

    def _sync_terminal_view(self):
        while self._rendered_trimmed < self._term.trimmed and self._chunk_labels:
            self.term_box.remove_widget(self._chunk_labels.pop(0))
            self._rendered_trimmed += TERM_CHUNK_LINES
        if not self._chunk_labels:
            self._rendered_trimmed = self._term.trimmed

        lines = self._term.display_lines()
        need = (len(lines) + TERM_CHUNK_LINES - 1) // TERM_CHUNK_LINES
        while len(self._chunk_labels) < need:
            lbl = self._new_term_label()
            self._chunk_labels.append(lbl)
            self.term_box.add_widget(lbl)
        if not self._chunk_labels:
            return
        idx = min((len(lines) - 1) // TERM_CHUNK_LINES, len(self._chunk_labels) - 1)
        start = idx * TERM_CHUNK_LINES
        text = "\n".join(lines[start:start + TERM_CHUNK_LINES])
        lbl = self._chunk_labels[idx]
        if lbl.text != text:
            lbl.text = text

    def _clear(self):
        self._term = TerminalModel(TERM_MAX_LINES, TERM_CHUNK_LINES)
        self._ansi = AnsiFilter()
        self._rx_text = ""
        with self._rx_lock:
            self._rx_chunks.clear()
        for lbl in self._chunk_labels:
            self.term_box.remove_widget(lbl)
        self._chunk_labels = []
        self._rendered_trimmed = 0
        self._sync_terminal_view()

    def _clear_log(self):
        self._log_buf = ""
        self.lbl_log.text = ""

    @mainthread
    def _append(self, text):
        if not text:
            return
        self._term.feed(text)
        self._render_terminal()

    @mainthread
    def _set_status(self, text, level="info"):
        self.lbl_status.text = text
        self.lbl_status.color = _STATUS.get(level, _TEXT)

    @mainthread
    def _log(self, text):
        if not text:
            return
        self._log_buf = (self._log_buf + text.rstrip() + "\n")[-6000:]
        self.lbl_log.text = self._log_buf

    def on_stop(self):
        self._perm_stop.set()
        self._scan_stop.set()
        self.disconnect(silent=True)

    def on_pause(self):
        return True

    def on_resume(self):
        self.refresh_devices(quiet=self._mode == "session")
        self._check_link()


if __name__ == "__main__":
    AutoSerialApp().run()
