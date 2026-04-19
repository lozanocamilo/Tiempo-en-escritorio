"""
desktop_timer.py - Cronometro de escritorios virtuales de Windows.

Arquitectura:
  - Thread principal: loop de mensajes Windows (recibe el hook del DLL)
  - Thread tkinter:   interfaz flotante always-on-top, top-right
  - Thread guardado:  guarda el JSON de historial cada 30 s
  - Thread idle:      detecta inactividad y auto-pausa tras IDLE_THRESHOLD seg

UI:
  - Colapsada: pastilla semitransparente (alpha 0.35) solo con escritorio + tiempo
  - Expandida (hover): panel completo con historial, goals, navegacion semanal
  - Historial: barra de progreso 3px por escritorio si tiene meta asignada
  - Click derecho en nombre/tiempo del historial → menu para asignar meta diaria

Uso: python desktop_timer.py
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import threading
import time
import tkinter as tk
import tkinter.colorchooser as cc
import tkinter.font as tkfont
import tkinter.simpledialog as sd
import winsound
from datetime import date, timedelta
from pathlib import Path

# ── Configuracion ─────────────────────────────────────────────────────────────

DLL_PATH        = os.path.join(os.path.dirname(__file__), "VirtualDesktopAccessor.dll")
HISTORY_FILE    = os.path.join(os.path.dirname(__file__), "desktop_history.json")
NAMES_FILE      = os.path.join(os.path.dirname(__file__), "desktop_names.json")
GOALS_FILE      = os.path.join(os.path.dirname(__file__), "desktop_goals.json")
SETTINGS_FILE   = os.path.join(os.path.dirname(__file__), "desktop_settings.json")
TASKS_FILE      = os.path.join(os.path.dirname(__file__), "desktop_tasks.json")
MESSAGE_OFFSET  = 20
OBJECT_ID       = 0
SAVE_INTERVAL   = 30     # segundos entre guardados automaticos
UI_REFRESH_MS   = 500    # ms entre actualizaciones de la UI
HOVER_CHECK_MS  = 120    # ms entre polls de posicion del mouse
COLLAPSE_DELAY  = 450    # ms de espera antes de colapsar al salir
MAX_DESKTOPS    = 20
IDLE_THRESHOLD  = 200    # segundos de inactividad → auto-pausa (5 min)
IDLE_RESUME_AT  = 30     # segundos de actividad para reanudar desde idle

ALPHA_COLLAPSED = 0.30
ALPHA_EXPANDED  = 0.95
WIDGET_W        = 295    # ancho fijo (ampliado para nuevos iconos en pastilla)
PILL_PINS_W     = 200    # ancho extra cuando hay tareas fijadas visibles en pastilla
PILL_V_W        = 44     # ancho de la pastilla vertical (bordes laterales)
PILL_V_H        = 180    # alto fijo del canvas colapsado (cubre nombres largos)

# ── Colores ───────────────────────────────────────────────────────────────────

BG_DARK   = "#1e1e2e"
BG_CARD   = "#2a2a3e"
BG_ACTIVE = "#313150"
ACCENT    = "#cba6f7"
TEXT_MAIN = "#cdd6f4"
TEXT_DIM  = "#6c7086"
TEXT_TIME = "#a6e3a1"
TEXT_RST  = "#f38ba8"
TEXT_WARN = "#f9e2af"
FONT_MONO  = ("Consolas", 10)
FONT_TITLE = ("Segoe UI", 9, "bold")
FONT_BIG   = ("Consolas", 16, "bold")
FONT_PILL  = ("Consolas", 11, "bold")

# ─────────────────────────────────────────────────────────────────────────────
# ESTADO COMPARTIDO
# ─────────────────────────────────────────────────────────────────────────────

_lock          = threading.Lock()
_current_desk  = 0
_desk_seconds  = {}
_desk_names    = {}
_desk_goals    = {}       # {num: segundos_meta}
_session_start = time.monotonic()
_running       = True
_paused        = False
_idle_paused   = False    # True cuando la pausa fue disparada por inactividad
_paused_desks: set = set()
_app           = None     # Referencia a DeskTimerApp para callbacks entre hilos

# ── Estado Pomodoro ────────────────────────────────────────────────────────────
_pomo_lock        = threading.Lock()
_pomo_active      = False      # True = pomo visible (corriendo o en pausa)
_pomo_phase       = "focus"    # "focus" | "break" | "long_break"
_pomo_running     = False      # True = el tick avanza
_pomo_remaining   = 25 * 60.0  # segundos restantes en la fase
_pomo_sessions    = 0          # sesiones focus completadas hoy
_pomo_last_tick   = 0.0        # time.monotonic() del último tick
_pomo_was_running = False      # True cuando timer global pausó el pomo
_pomo_sound       = True
_pomo_focus_dur   = 25 * 60
_pomo_break_dur   = 5  * 60
_pomo_long_dur    = 15 * 60
_pomo_long_every  = 4

# ── Estado To-Do ───────────────────────────────────────────────────────────────
_task_lock = threading.Lock()
_tasks: dict = {}    # {desk_num: [{"id", "text", "done", "pinned", "date_done"}, ...]}


def _fmt_time(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def _split_time(seconds: float) -> tuple[str, str]:
    """Devuelve (parte_superior, segundos) para el display apilado de la pastilla.

    Si hay horas: top = 'H:MM', bot = 'SS'
    Si no:        top = 'MM',   bot = 'SS'
    """
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        top = f"{h}:{m:02d}"
    else:
        top = f"{m:02d}"
    return top, f"{sec:02d}"


def _is_desk_paused(desk: int) -> bool:
    return _paused or desk in _paused_desks


def _get_live_seconds(desk: int) -> float:
    with _lock:
        base = _desk_seconds.get(desk, 0.0)
        if not _is_desk_paused(desk) and desk == _current_desk:
            base += time.monotonic() - _session_start
    return base


# ─────────────────────────────────────────────────────────────────────────────
# HISTORIAL
# ─────────────────────────────────────────────────────────────────────────────

def load_today() -> dict:
    today = str(date.today())
    if not Path(HISTORY_FILE).exists():
        return {}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {int(k): float(v) for k, v in data.get(today, {}).items()}
    except (json.JSONDecodeError, ValueError):
        return {}


def save_history():
    today = str(date.today())
    existing: dict = {}
    if Path(HISTORY_FILE).exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except (json.JSONDecodeError, ValueError):
            pass

    with _lock:
        snapshot = dict(_desk_seconds)
        if not _paused:
            snapshot[_current_desk] = snapshot.get(_current_desk, 0.0) + (
                time.monotonic() - _session_start
            )

    existing[today] = {str(k): round(v, 1) for k, v in snapshot.items()}
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2, ensure_ascii=False)


def reset_today():
    global _desk_seconds, _session_start
    with _lock:
        _desk_seconds  = {}
        _session_start = time.monotonic()
    save_history()


def pause_timer():
    global _paused, _session_start, _pomo_running, _pomo_was_running
    with _lock:
        if not _paused:
            elapsed = time.monotonic() - _session_start
            _desk_seconds[_current_desk] = _desk_seconds.get(_current_desk, 0.0) + elapsed
            _paused = True
    with _pomo_lock:
        if _pomo_running:
            _pomo_running     = False
            _pomo_was_running = True


def _idle_pause_timer():
    """Pausa atomica por inactividad: establece _paused e _idle_paused juntos."""
    global _paused, _session_start, _idle_paused
    with _lock:
        if not _paused:
            elapsed = time.monotonic() - _session_start
            _desk_seconds[_current_desk] = _desk_seconds.get(_current_desk, 0.0) + elapsed
            _paused      = True
            _idle_paused = True


def resume_timer():
    global _paused, _session_start, _idle_paused, _pomo_running, _pomo_last_tick, _pomo_was_running
    with _lock:
        if _paused:
            _session_start = time.monotonic()
            _paused      = False
            _idle_paused = False
    with _pomo_lock:
        if _pomo_was_running and _pomo_active and not _pomo_running:
            _pomo_running     = True
            _pomo_last_tick   = time.monotonic()
            _pomo_was_running = False


def pause_desk(desk: int):
    global _session_start
    with _lock:
        if desk not in _paused_desks:
            if desk == _current_desk and not _paused:
                elapsed = time.monotonic() - _session_start
                _desk_seconds[desk] = _desk_seconds.get(desk, 0.0) + elapsed
                _session_start = time.monotonic()
            _paused_desks.add(desk)


def resume_desk(desk: int):
    global _session_start
    with _lock:
        _paused_desks.discard(desk)
        if desk == _current_desk and not _paused:
            _session_start = time.monotonic()


def load_names() -> dict:
    if not Path(NAMES_FILE).exists():
        return {}
    try:
        with open(NAMES_FILE, "r", encoding="utf-8") as f:
            return {int(k): v for k, v in json.load(f).items()}
    except (json.JSONDecodeError, ValueError):
        return {}


def save_names():
    with open(NAMES_FILE, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in _desk_names.items()}, f,
                  indent=2, ensure_ascii=False)


def load_goals() -> dict:
    if not Path(GOALS_FILE).exists():
        return {}
    try:
        with open(GOALS_FILE, "r", encoding="utf-8") as f:
            return {int(k): float(v) for k, v in json.load(f).items()}
    except (json.JSONDecodeError, ValueError):
        return {}


def save_goals():
    with open(GOALS_FILE, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in _desk_goals.items()}, f, indent=2)


def load_settings():
    global ALPHA_COLLAPSED, ALPHA_EXPANDED, ACCENT
    global _pomo_sound, _pomo_focus_dur, _pomo_break_dur, _pomo_long_dur, _pomo_sessions
    if not Path(SETTINGS_FILE).exists():
        return
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
        ALPHA_COLLAPSED  = float(s.get("alpha_collapsed", ALPHA_COLLAPSED))
        ALPHA_EXPANDED   = float(s.get("alpha_expanded",  ALPHA_EXPANDED))
        ACCENT           = s.get("accent", ACCENT)
        _pomo_sound      = bool(s.get("pomo_sound",      _pomo_sound))
        _pomo_focus_dur  = int(s.get("pomo_focus_dur",   _pomo_focus_dur))
        _pomo_break_dur  = int(s.get("pomo_break_dur",   _pomo_break_dur))
        _pomo_long_dur   = int(s.get("pomo_long_dur",    _pomo_long_dur))
        today            = str(date.today())
        if s.get("pomo_sessions_date") == today:
            _pomo_sessions = int(s.get("pomo_sessions", 0))
    except (json.JSONDecodeError, ValueError):
        pass


def save_settings():
    today = str(date.today())
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "alpha_collapsed":    ALPHA_COLLAPSED,
            "alpha_expanded":     ALPHA_EXPANDED,
            "accent":             ACCENT,
            "pomo_sound":         _pomo_sound,
            "pomo_focus_dur":     _pomo_focus_dur,
            "pomo_break_dur":     _pomo_break_dur,
            "pomo_long_dur":      _pomo_long_dur,
            "pomo_sessions":      _pomo_sessions,
            "pomo_sessions_date": today,
        }, f, indent=2)


def load_tasks() -> dict:
    today = str(date.today())
    if not Path(TASKS_FILE).exists():
        return {}
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        result = {}
        for k, tasks in raw.items():
            cleaned = []
            for t in tasks:
                # Eliminar completadas de días anteriores
                if t.get("done") and t.get("date_done", "") < today:
                    continue
                # Quitar fijado de tareas completadas (estado inconsistente)
                if t.get("done") and t.get("pinned"):
                    t["pinned"] = False
                cleaned.append(t)
            result[int(k)] = cleaned
        return result
    except (json.JSONDecodeError, ValueError):
        return {}


def save_tasks():
    with _task_lock:
        snapshot = {str(k): list(v) for k, v in _tasks.items()}
    with open(TASKS_FILE, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2, ensure_ascii=False)


def _task_sorted(desk: int) -> list:
    """Devuelve tareas: fijadas primero, luego normales, luego completadas."""
    with _task_lock:
        tasks = list(_tasks.get(desk, []))
    pinned   = [t for t in tasks if t.get("pinned") and not t["done"]]
    unpinned = [t for t in tasks if not t.get("pinned") and not t["done"]]
    done     = [t for t in tasks if t["done"]]
    return pinned + unpinned + done


def _get_desk_name(desk: int) -> str:
    return _desk_names.get(desk) or f"Escritorio {desk + 1}"


def _set_desk_name(desk: int, name: str):
    name = name.strip()
    if name and name != f"Escritorio {desk + 1}":
        _desk_names[desk] = name
    else:
        _desk_names.pop(desk, None)
    save_names()


# ─────────────────────────────────────────────────────────────────────────────
# IDLE DETECTION
# ─────────────────────────────────────────────────────────────────────────────

def get_idle_seconds() -> float:
    """Retorna los segundos desde el ultimo input del usuario (mouse/teclado)."""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
    idle_ms = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
    return max(0.0, idle_ms / 1000.0)


def _idle_check_loop():
    """Thread daemon: auto-pausa cuando el usuario supera IDLE_THRESHOLD sin actividad."""
    while _running:
        time.sleep(10)
        if not _running:
            break
        idle = get_idle_seconds()
        with _lock:
            currently_paused      = _paused
            currently_idle_paused = _idle_paused

        if idle >= IDLE_THRESHOLD and not currently_paused:
            _idle_pause_timer()
        elif idle < IDLE_RESUME_AT and currently_idle_paused:
            # Actividad detectada — solo reanuda si fue el idle quien pausó
            resume_timer()


def _autosave_loop():
    while _running:
        time.sleep(SAVE_INTERVAL)
        if _running:
            save_history()


# ─────────────────────────────────────────────────────────────────────────────
# DLL
# ─────────────────────────────────────────────────────────────────────────────

def load_dll():
    try:
        dll = ctypes.CDLL(DLL_PATH)
    except OSError as e:
        print(f"[ERROR] No se pudo cargar el DLL: {e}")
        sys.exit(1)

    dll.GetCurrentDesktopNumber.restype  = ctypes.c_int
    dll.GetCurrentDesktopNumber.argtypes = []
    dll.GetDesktopCount.restype  = ctypes.c_int
    dll.GetDesktopCount.argtypes = []
    dll.RegisterPostMessageHook.restype  = None
    dll.RegisterPostMessageHook.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int]
    dll.UnregisterPostMessageHook.restype  = None
    dll.UnregisterPostMessageHook.argtypes = [wt.HWND]
    try:
        dll.MoveWindowToDesktopNumber.restype  = ctypes.c_bool
        dll.MoveWindowToDesktopNumber.argtypes = [wt.HWND, ctypes.c_int]
    except AttributeError:
        pass   # versión antigua del DLL
    try:
        dll.RemoveDesktop.restype  = ctypes.c_bool
        dll.RemoveDesktop.argtypes = [ctypes.c_int, ctypes.c_int]
        dll.GoToDesktopNumber.restype  = None
        dll.GoToDesktopNumber.argtypes = [ctypes.c_int]
    except AttributeError:
        pass   # versión antigua del DLL
    return dll


# ─────────────────────────────────────────────────────────────────────────────
# HOOK + LOOP DE MENSAJES
# ─────────────────────────────────────────────────────────────────────────────

WM_USER              = 0x0400
WM_POWERBROADCAST    = 0x0218
PBT_APMSUSPEND       = 0x0004
PBT_APMRESUMEAUTO    = 0x0012
PBT_APMRESUMESUSPEND = 0x0007


def _switch_desktop(new_desk: int):
    global _current_desk, _session_start
    with _lock:
        if not _is_desk_paused(_current_desk):
            elapsed = time.monotonic() - _session_start
            _desk_seconds[_current_desk] = _desk_seconds.get(_current_desk, 0.0) + elapsed
        _current_desk  = new_desk
        _session_start = time.monotonic()
    # Repinchar la ventana al escritorio nuevo desde el hilo de tkinter
    if _app is not None:
        _app.root.after(0, lambda d=new_desk: _app._move_to_desktop(d))


def run_message_loop(dll):
    global _running
    user32   = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    LRESULT     = ctypes.c_ssize_t
    WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    user32.DefWindowProcW.restype  = LRESULT
    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg in (WM_USER + MESSAGE_OFFSET, MESSAGE_OFFSET):
            new_desk = int(lparam) & 0xFFFF
            if 0 <= new_desk < MAX_DESKTOPS:
                _switch_desktop(new_desk)
        elif msg == WM_POWERBROADCAST:
            if wparam == PBT_APMSUSPEND:
                pause_timer()
            elif wparam in (PBT_APMRESUMEAUTO, PBT_APMRESUMESUSPEND):
                resume_timer()
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wnd_proc_ptr = WNDPROCTYPE(wnd_proc)

    class WNDCLASSEX(ctypes.Structure):
        _fields_ = [
            ("cbSize",        wt.UINT),
            ("style",         wt.UINT),
            ("lpfnWndProc",   WNDPROCTYPE),
            ("cbClsExtra",    ctypes.c_int),
            ("cbWndExtra",    ctypes.c_int),
            ("hInstance",     wt.HINSTANCE),
            ("hIcon",         wt.HICON),
            ("hCursor",       wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName",  wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
            ("hIconSm",       wt.HICON),
        ]

    CLASS_NAME = "DeskTimerHookClass"
    wc = WNDCLASSEX()
    wc.cbSize        = ctypes.sizeof(WNDCLASSEX)
    wc.lpfnWndProc   = wnd_proc_ptr
    wc.hInstance     = kernel32.GetModuleHandleW(None)
    wc.lpszClassName = CLASS_NAME
    user32.RegisterClassExW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0, CLASS_NAME, "DeskTimerHook", 0, 0, 0, 0, 0,
        wt.HWND(-3), None, kernel32.GetModuleHandleW(None), None
    )
    if not hwnd:
        print(f"[ERROR] CreateWindowExW fallo ({kernel32.GetLastError()})")
        sys.exit(1)

    dll.RegisterPostMessageHook(hwnd, MESSAGE_OFFSET, OBJECT_ID)

    msg = wt.MSG()
    while _running:
        if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        else:
            time.sleep(0.005)

    dll.UnregisterPostMessageHook(hwnd)
    user32.DestroyWindow(hwnd)


# ─────────────────────────────────────────────────────────────────────────────
# POMODORO
# ─────────────────────────────────────────────────────────────────────────────

def _pomo_tick():
    """Avanza el temporizador y detecta fin de fase. Llamado cada UI_REFRESH_MS."""
    global _pomo_remaining, _pomo_phase, _pomo_sessions, _pomo_last_tick
    fire_sound = False
    with _pomo_lock:
        if not _pomo_active or not _pomo_running:
            return
        now              = time.monotonic()
        _pomo_remaining -= now - _pomo_last_tick
        _pomo_last_tick  = now
        if _pomo_remaining > 0:
            return
        # Fase completada
        if _pomo_phase == "focus":
            _pomo_sessions += 1
            if _pomo_sessions % _pomo_long_every == 0:
                _pomo_phase     = "long_break"
                _pomo_remaining = float(_pomo_long_dur)
            else:
                _pomo_phase     = "break"
                _pomo_remaining = float(_pomo_break_dur)
        else:
            _pomo_phase     = "focus"
            _pomo_remaining = float(_pomo_focus_dur)
        _pomo_last_tick = time.monotonic()
        fire_sound = _pomo_sound
        new_phase  = _pomo_phase   # fase que acaba de comenzar
    if fire_sound:
        threading.Thread(target=_pomo_beep, args=(new_phase,), daemon=True).start()


def _pomo_beep(phase: str = "focus"):
    """Reproduce el sonido correspondiente a la nueva fase del Pomodoro."""
    _DIR = os.path.join(os.path.dirname(__file__), "sounds")
    # focus → triple pulso  |  break/long_break → rise
    fname = "focus_triple.wav" if phase == "focus" else "focus_rise.wav"
    path  = os.path.join(_DIR, fname)
    try:
        winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_NODEFAULT)
    except Exception:
        try:
            winsound.PlaySound("SystemAsterisk",
                               winsound.SND_ALIAS | winsound.SND_NODEFAULT)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# INTERFAZ
# ─────────────────────────────────────────────────────────────────────────────

class DeskTimerApp:

    def __init__(self, dll):
        self.dll               = dll
        self._expanded         = False
        self._collapse_job     = None
        self._expand_up        = False   # True cuando se despliega hacia arriba
        self._locked           = False   # True = hover no cambia el estado
        self._did_drag         = False   # True si hubo movimiento real al arrastrar
        self._snap_edge        = 'top'   # 'top' | 'bottom' | 'left' | 'right'
        self._is_side_mode     = False   # True cuando borde es left/right
        self._pre_expand_x      = 0       # posicion X antes de expandir
        self._pre_expand_y      = 0       # posicion Y antes de expandir
        self._pre_expand_h      = 0       # altura antes de expandir
        self._anchor_bottom_y   = 0       # borde inferior fijo al expandir hacia arriba
        self._view_date_offset = 0    # 0=hoy, -1=ayer, etc.
        self._task_mode        = False  # True = panel de tareas expandido
        self._drag_id          = None   # id de la tarea que se está arrastrando
        self._drag_desk        = 0
        self._drag_last_y      = 0
        self._drag_moved       = False  # True si se movió al menos un paso
        self.desk_rows: dict[int, dict] = {}
        self.task_rows: list[dict]      = []  # filas del panel de tareas
        self._today        = date.today()       # para detectar cambio de día
        self._pins_showing = False             # True cuando hay tareas fijadas en pastilla

        self.root = tk.Tk()
        self._build_ui()
        self._position_top_right()
        self._schedule_refresh()
        self._check_hover()
        self._check_visible()
        global _app
        _app = self

    # ── Layout ────────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = self.root
        root.title("DeskTimer")
        root.configure(bg=BG_DARK)
        root.overrideredirect(True)
        root.wm_attributes("-topmost",    True)
        root.wm_attributes("-toolwindow", True)   # oculta de barra de tareas y Alt+Tab
        root.wm_attributes("-alpha", ALPHA_COLLAPSED)
        root.resizable(False, False)

        # ── Vista colapsada: fila pill + extensión de pins ────────────────────
        # _pill_row contiene la pill principal (col 0, ancho fijo WIDGET_W)
        # y el label de tareas fijadas (col 1, ancho variable PILL_PINS_W)
        self._pill_row = tk.Frame(root, bg=BG_DARK)
        self._pill_row.pack(fill="x")
        self._pill_row.columnconfigure(0, weight=0)
        self._pill_row.columnconfigure(1, weight=0)
        self._pill_row.bind("<ButtonPress-1>",  self._start_drag)
        self._pill_row.bind("<B1-Motion>",       self._do_drag)
        self._pill_row.bind("<ButtonRelease-1>", self._end_drag)

        # Tareas fijadas — columna 1 de _pill_row (fuera del pill, nunca afecta al layout interno)
        self.lbl_pill_pins = tk.Label(
            self._pill_row, text="", bg=BG_DARK, fg=ACCENT,
            font=("Segoe UI", 8), anchor="w", padx=8
        )
        self.lbl_pill_pins.grid(row=0, column=1, sticky="nsew")
        self.lbl_pill_pins.bind("<ButtonPress-1>",  self._start_drag)
        self.lbl_pill_pins.bind("<B1-Motion>",       self._do_drag)
        self.lbl_pill_pins.bind("<ButtonRelease-1>", self._end_drag)

        self.pill = tk.Frame(self._pill_row, bg=BG_DARK, pady=5, padx=8, cursor="fleur")
        self.pill.grid(row=0, column=0, sticky="nsew")
        self.pill.bind("<ButtonPress-1>", self._start_drag)
        self.pill.bind("<B1-Motion>",     self._do_drag)

        # Orden de pack (side="right") = de derecha a izquierda en pantalla
        # Resultado: [nombre] [tiempo] [pomo_ring] [tareas] [pin] [pausa]

        self.btn_pause_pill = tk.Label(
            self.pill, text="⏸", bg=BG_DARK, fg=TEXT_DIM,
            font=("Segoe UI", 10), cursor="hand2", padx=4
        )
        self.btn_pause_pill.pack(side="right")
        self.btn_pause_pill.bind("<Button-1>", lambda _: self._toggle_pause())

        self.btn_pin = tk.Label(
            self.pill, text="◉", bg=BG_DARK, fg=TEXT_DIM,
            font=("Segoe UI", 8), cursor="hand2", padx=2
        )
        self.btn_pin.pack(side="right")
        self.btn_pin.bind("<Button-1>", lambda _: self._toggle_lock())

        # Icono de tareas (izquierda del pin)
        self.btn_task = tk.Label(
            self.pill, text="☑", bg=BG_DARK, fg=TEXT_DIM,
            font=("Segoe UI", 9), cursor="hand2", padx=2
        )
        self.btn_task.pack(side="right")
        # Activación por hover en _check_hover

        # Canvas del anillo pomodoro — SIEMPRE empaquetado (vacío cuando inactivo)
        self.pomo_pill_canvas = tk.Canvas(
            self.pill, bg=BG_DARK, width=26, height=26,
            highlightthickness=0, cursor="hand2"
        )
        self.pomo_pill_canvas.pack(side="right", padx=2)
        self.pomo_pill_canvas.bind("<Button-1>", lambda _: self._pomo_toggle_play())
        self._pomo_detail_active = False

        self.lbl_pill_time = tk.Label(
            self.pill, text="00:00",
            bg=BG_DARK, fg=ACCENT, font=FONT_PILL, anchor="e"
        )
        self.lbl_pill_time.pack(side="right")
        self.lbl_pill_time.bind("<ButtonPress-1>",  self._start_drag)
        self.lbl_pill_time.bind("<B1-Motion>",      self._do_drag)
        self.lbl_pill_time.bind("<ButtonRelease-1>", self._end_drag)

        self.lbl_pill_name = tk.Label(
            self.pill, text="Escritorio 1",
            bg=BG_DARK, fg=ACCENT, font=FONT_PILL, anchor="w"
        )
        self.lbl_pill_name.pack(side="left")
        self.lbl_pill_name.bind("<ButtonPress-1>",  self._start_drag)
        self.lbl_pill_name.bind("<B1-Motion>",      self._do_drag)
        self.lbl_pill_name.bind("<ButtonRelease-1>", self._end_drag)
        self.pill.bind("<ButtonRelease-1>", self._end_drag)

        # ── Vista expandida (oculta al inicio) ────────────────────────────────
        self.detail = tk.Frame(root, bg=BG_DARK)

        self._accent_sep = tk.Frame(self.detail, bg=ACCENT, height=1)
        self._accent_sep.pack(fill="x")

        # Bloque escritorio actual
        card = tk.Frame(self.detail, bg=BG_CARD, pady=6)
        card.pack(fill="x", padx=8, pady=(6, 3))
        tk.Label(card, text="ESCRITORIO ACTUAL", bg=BG_CARD,
                 fg=TEXT_DIM, font=("Segoe UI", 7)).pack()
        self.lbl_desk = tk.Label(card, text="Escritorio 1",
                                 bg=BG_CARD, fg=ACCENT, font=("Segoe UI", 11, "bold"))
        self.lbl_desk.pack()
        self.lbl_time = tk.Label(card, text="00:00",
                                 bg=BG_CARD, fg=TEXT_TIME, font=FONT_BIG)
        self.lbl_time.pack()

        tk.Frame(self.detail, bg=BG_ACTIVE, height=1).pack(fill="x", padx=8)

        # Barra de encabezado del historial con navegacion de fechas
        nav_bar = tk.Frame(self.detail, bg=BG_DARK)
        nav_bar.pack(fill="x", padx=8, pady=(4, 0))

        tk.Label(nav_bar, text="  HISTORIAL", bg=BG_DARK,
                 fg=TEXT_DIM, font=("Segoe UI", 7)).pack(side="left")

        btn_next = tk.Label(nav_bar, text="▶", bg=BG_DARK, fg=TEXT_DIM,
                            font=("Segoe UI", 8), cursor="hand2", padx=2)
        btn_next.pack(side="right")
        btn_next.bind("<Button-1>", lambda _: self._navigate_history(1))

        self.lbl_nav_date = tk.Label(nav_bar, text=" hoy ", bg=BG_DARK,
                                     fg=TEXT_DIM, font=("Segoe UI", 7))
        self.lbl_nav_date.pack(side="right")

        btn_prev = tk.Label(nav_bar, text="◀", bg=BG_DARK, fg=TEXT_DIM,
                            font=("Segoe UI", 8), cursor="hand2", padx=2)
        btn_prev.pack(side="right")
        btn_prev.bind("<Button-1>", lambda _: self._navigate_history(-1))

        self.list_frame = tk.Frame(self.detail, bg=BG_DARK)
        self.list_frame.pack(fill="x", padx=8, pady=(2, 0))

        tk.Frame(self.detail, bg=BG_ACTIVE, height=1).pack(fill="x", padx=8, pady=(4, 0))

        # ── Sección Pomodoro (altura fija — no causa desplazamiento al activar) ───
        self.pomo_frame = tk.Frame(self.detail, bg=BG_DARK)
        self.pomo_frame.pack(fill="x", padx=8, pady=(3, 0))

        pomo_hdr = tk.Frame(self.pomo_frame, bg=BG_DARK)
        pomo_hdr.pack(fill="x")
        tk.Label(pomo_hdr, text="  POMODORO", bg=BG_DARK, fg=TEXT_DIM,
                 font=("Segoe UI", 7)).pack(side="left")
        self.pomo_sound_btn = tk.Label(
            pomo_hdr, text="🔔", bg=BG_DARK, fg=ACCENT,
            font=("Segoe UI", 8), cursor="hand2", padx=2
        )
        self.pomo_sound_btn.pack(side="right")
        self.pomo_sound_btn.bind("<Button-1>", lambda _: self._pomo_toggle_sound())

        # Fila 1: estado (siempre visible — no cambia altura al activar/desactivar)
        pomo_row1 = tk.Frame(self.pomo_frame, bg=BG_DARK)
        pomo_row1.pack(fill="x", pady=(2, 0))
        self.pomo_dot = tk.Label(pomo_row1, text="●", bg=BG_DARK, fg=TEXT_DIM,
                                 font=("Segoe UI", 9), padx=2)
        self.pomo_dot.pack(side="left")
        self.pomo_phase_lbl = tk.Label(pomo_row1, text="Pomodoro", bg=BG_DARK,
                                       fg=TEXT_DIM, font=("Segoe UI", 9))
        self.pomo_phase_lbl.pack(side="left")
        self.pomo_time_lbl = tk.Label(pomo_row1, text="--:--", bg=BG_DARK,
                                      fg=TEXT_DIM, font=FONT_MONO, anchor="e")
        self.pomo_time_lbl.pack(side="right")

        # Fila 2: controles + selectores fase (siempre visible)
        pomo_row2 = tk.Frame(self.pomo_frame, bg=BG_DARK)
        pomo_row2.pack(fill="x", pady=(2, 0))

        self.pomo_play_btn = tk.Label(pomo_row2, text="▶", bg=BG_CARD, fg=TEXT_DIM,
                                      font=("Segoe UI", 9), cursor="hand2", padx=6, pady=2)
        self.pomo_play_btn.pack(side="left", padx=(0, 2))
        self.pomo_play_btn.bind("<Button-1>", lambda _: self._pomo_toggle_play())

        self.pomo_reset_btn = tk.Label(pomo_row2, text="↺", bg=BG_CARD, fg=TEXT_DIM,
                                       font=("Segoe UI", 9), cursor="hand2", padx=6, pady=2)
        self.pomo_reset_btn.pack(side="left", padx=(0, 2))
        self.pomo_reset_btn.bind("<Button-1>", lambda _: self._pomo_reset_phase())

        self.pomo_dismiss_btn = tk.Label(pomo_row2, text="✕", bg=BG_CARD, fg=TEXT_DIM,
                                         font=("Segoe UI", 9), cursor="hand2", padx=6, pady=2)
        self.pomo_dismiss_btn.pack(side="left", padx=(0, 8))
        self.pomo_dismiss_btn.bind("<Button-1>", lambda _: self._pomo_dismiss())
        self.pomo_dismiss_btn.bind("<Enter>", lambda _: self.pomo_dismiss_btn.config(fg=TEXT_RST))
        self.pomo_dismiss_btn.bind("<Leave>", lambda _: self.pomo_dismiss_btn.config(fg=TEXT_DIM))

        self.pomo_break_sel = tk.Label(pomo_row2, text="Descanso", bg=BG_CARD, fg=TEXT_DIM,
                                       font=("Segoe UI", 8), cursor="hand2", padx=5, pady=2)
        self.pomo_break_sel.pack(side="right")
        self.pomo_break_sel.bind("<Button-1>", lambda _: self._pomo_set_phase("break"))

        self.pomo_focus_sel = tk.Label(pomo_row2, text="Enfoque", bg=BG_CARD, fg=TEXT_DIM,
                                       font=("Segoe UI", 8), cursor="hand2", padx=5, pady=2)
        self.pomo_focus_sel.pack(side="right", padx=(0, 2))
        self.pomo_focus_sel.bind("<Button-1>", lambda _: self._pomo_set_phase("focus"))

        # Fila 3: duraciones editables
        pomo_row3 = tk.Frame(self.pomo_frame, bg=BG_DARK)
        pomo_row3.pack(fill="x", pady=(2, 3))
        tk.Label(pomo_row3, text=" ", bg=BG_DARK, width=1).pack(side="left")

        self.pomo_lbl_focus_dur = tk.Label(
            pomo_row3, text=f"F:{_pomo_focus_dur//60}m", bg=BG_DARK,
            fg=TEXT_DIM, font=("Segoe UI", 7), cursor="hand2")
        self.pomo_lbl_focus_dur.pack(side="left", padx=(0, 4))
        self.pomo_lbl_focus_dur.bind("<Button-1>", lambda _: self._pomo_edit_dur("focus"))

        self.pomo_lbl_break_dur = tk.Label(
            pomo_row3, text=f"D:{_pomo_break_dur//60}m", bg=BG_DARK,
            fg=TEXT_DIM, font=("Segoe UI", 7), cursor="hand2")
        self.pomo_lbl_break_dur.pack(side="left", padx=(0, 4))
        self.pomo_lbl_break_dur.bind("<Button-1>", lambda _: self._pomo_edit_dur("break"))

        self.pomo_lbl_long_dur = tk.Label(
            pomo_row3, text=f"L:{_pomo_long_dur//60}m", bg=BG_DARK,
            fg=TEXT_DIM, font=("Segoe UI", 7), cursor="hand2")
        self.pomo_lbl_long_dur.pack(side="left", padx=(0, 4))
        self.pomo_lbl_long_dur.bind("<Button-1>", lambda _: self._pomo_edit_dur("long"))

        self.pomo_lbl_sessions = tk.Label(
            pomo_row3, text=f"x{_pomo_long_every}", bg=BG_DARK,
            fg=TEXT_DIM, font=("Segoe UI", 7), cursor="hand2")
        self.pomo_lbl_sessions.pack(side="left")
        self.pomo_lbl_sessions.bind("<Button-1>", lambda _: self._pomo_edit_dur("sessions"))

        tk.Frame(self.detail, bg=BG_ACTIVE, height=1).pack(fill="x", padx=8, pady=(3, 0))

        # Barra inferior: pausa + cerrar
        btn_bar = tk.Frame(self.detail, bg=BG_DARK, pady=5)
        btn_bar.pack(fill="x", padx=8)

        self.btn_pause = tk.Label(
            btn_bar, text="⏸  Pausar", bg=BG_CARD, fg=TEXT_DIM,
            font=("Segoe UI", 9), cursor="hand2", pady=4, padx=8
        )
        self.btn_pause.pack(side="left", fill="x", expand=True, padx=(0, 2))
        self.btn_pause.bind("<Button-1>", lambda _: self._toggle_pause())
        self.btn_pause.bind("<Enter>", lambda _: self.btn_pause.config(bg=BG_ACTIVE))
        self.btn_pause.bind("<Leave>", lambda _: self.btn_pause.config(bg=BG_CARD))

        btn_close = tk.Label(
            btn_bar, text=" ✕ ", bg=BG_CARD, fg=TEXT_DIM,
            font=("Segoe UI", 9), cursor="hand2", pady=4, padx=8
        )
        btn_close.pack(side="right")
        btn_close.bind("<Button-1>", lambda _: self._on_close())
        btn_close.bind("<Enter>", lambda _: btn_close.config(fg=TEXT_RST))
        btn_close.bind("<Leave>", lambda _: btn_close.config(fg=TEXT_DIM))

        btn_settings = tk.Label(
            btn_bar, text=" ⚙ ", bg=BG_CARD, fg=TEXT_DIM,
            font=("Segoe UI", 9), cursor="hand2", pady=4, padx=8
        )
        btn_settings.pack(side="right", padx=(0, 2))
        btn_settings.bind("<Button-1>", lambda _: self._show_settings())
        btn_settings.bind("<Enter>", lambda _: btn_settings.config(fg=ACCENT))
        btn_settings.bind("<Leave>", lambda _: btn_settings.config(fg=TEXT_DIM))

        # ── Panel de tareas (alternativo a detail, se muestra al hover del icono) ──
        self.task_panel = tk.Frame(root, bg=BG_DARK)

        self._task_accent_sep = tk.Frame(self.task_panel, bg=ACCENT, height=1)
        self._task_accent_sep.pack(fill="x")

        task_hdr = tk.Frame(self.task_panel, bg=BG_DARK, pady=4)
        task_hdr.pack(fill="x", padx=8)
        self.lbl_task_hdr = tk.Label(task_hdr, text="TAREAS", bg=BG_DARK,
                                     fg=TEXT_DIM, font=("Segoe UI", 7))
        self.lbl_task_hdr.pack(side="left")

        # Fila para añadir nueva tarea
        task_add = tk.Frame(self.task_panel, bg=BG_CARD)
        task_add.pack(fill="x", padx=8, pady=(0, 3))
        self.task_entry_var = tk.StringVar()
        self.task_entry = tk.Entry(
            task_add, textvariable=self.task_entry_var,
            bg=BG_CARD, fg=TEXT_MAIN, font=("Segoe UI", 9),
            relief="flat", insertbackground=ACCENT,
            selectbackground=ACCENT, selectforeground=BG_DARK
        )
        self.task_entry.pack(side="left", fill="x", expand=True, padx=(6, 0), pady=4)
        self.task_entry.bind("<Return>", lambda _: self._task_add())
        task_entry_placeholder = "Nueva tarea..."
        self.task_entry.insert(0, task_entry_placeholder)
        self.task_entry.config(fg=TEXT_DIM)

        def _task_entry_focus_in(_e):
            if self.task_entry_var.get() == task_entry_placeholder:
                self.task_entry.delete(0, "end")
                self.task_entry.config(fg=TEXT_MAIN)
        def _task_entry_focus_out(_e):
            if not self.task_entry_var.get():
                self.task_entry.insert(0, task_entry_placeholder)
                self.task_entry.config(fg=TEXT_DIM)

        self.task_entry.bind("<FocusIn>",  _task_entry_focus_in)
        self.task_entry.bind("<FocusOut>", _task_entry_focus_out)
        self._task_entry_placeholder = task_entry_placeholder

        btn_add_task = tk.Label(task_add, text="+", bg=BG_CARD, fg=ACCENT,
                                font=("Segoe UI", 12, "bold"), cursor="hand2", padx=6)
        btn_add_task.pack(side="right")
        btn_add_task.bind("<Button-1>", lambda _: self._task_add())

        tk.Frame(self.task_panel, bg=BG_ACTIVE, height=1).pack(fill="x", padx=8)

        # Lista de tareas — altura dinámica, crece con el contenido
        self.tasks_list_frame = tk.Frame(self.task_panel, bg=BG_DARK)
        self.tasks_list_frame.pack(fill="x", padx=8, pady=(2, 4))

        # ── Pastilla vertical (bordes laterales, oculta al inicio) ────────────────
        self.pill_v = tk.Frame(root, bg=BG_DARK, cursor="fleur", width=PILL_V_W)
        # NO se empaqueta aquí; se activa al anclar a borde lateral
        self.canvas_v = tk.Canvas(
            self.pill_v, bg=BG_DARK, width=PILL_V_W, height=PILL_V_H, highlightthickness=0)
        self.canvas_v.pack(fill="both", expand=True)
        for w in (self.pill_v, self.canvas_v):
            w.bind("<ButtonPress-1>",    self._start_drag)
            w.bind("<B1-Motion>",        self._do_drag)
            w.bind("<ButtonRelease-1>",  self._end_drag)

        self._drag_x = self._drag_y = 0

    def _position_top_right(self):
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        w  = self.root.winfo_reqwidth()
        h  = self.root.winfo_reqheight()
        x  = sw - w - 12
        y  = 8
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    # ── Expand / Collapse ─────────────────────────────────────────────────────

    def _should_expand_up(self) -> bool:
        """True si expandir hacia abajo sacaría el panel fuera de pantalla."""
        if self._snap_edge == 'bottom':
            return True
        sh = self.root.winfo_screenheight()
        wy = self.root.winfo_y()
        wh = self.root.winfo_height()
        return (wy + wh + 280) > (sh - 20)

    def _active_panel(self):
        return self.task_panel if self._task_mode else self.detail

    def _expand(self):
        if self._expanded:
            return
        self._expanded     = True
        self._pre_expand_x = self.root.winfo_x()
        self._pre_expand_y = self.root.winfo_y()
        self._pre_expand_h = self.root.winfo_height()

        if self._is_side_mode:
            self._expand_side()
            return

        self._expand_up = self._should_expand_up()
        panel = self._active_panel()

        if self._expand_up:
            self._anchor_bottom_y = self._pre_expand_y + self._pre_expand_h
            self._pill_row.pack_forget()
            panel.pack(fill="x")
            self._pill_row.pack(fill="x")
        else:
            panel.pack(fill="x")

        self.root.wm_attributes("-alpha", ALPHA_EXPANDED)
        self.root.update_idletasks()
        new_h = self.root.winfo_reqheight()

        if self._expand_up:
            y = max(0, self._anchor_bottom_y - new_h)
        else:
            y = self._pre_expand_y

        self.root.geometry(f"{WIDGET_W}x{new_h}+{self._pre_expand_x}+{y}")

    def _expand_side(self):
        """Expandir horizontalmente hacia el interior de la pantalla."""
        if self._snap_edge == 'right':
            self.pill_v.pack_forget()
            self.detail.pack(side="left", fill="both", expand=True)
            self.pill_v.pack(side="right", fill="y")
        else:   # left
            self.pill_v.pack_forget()
            self.pill_v.pack(side="left", fill="y")
            self.detail.pack(side="right", fill="both", expand=True)

        self.root.wm_attributes("-alpha", ALPHA_EXPANDED)
        self.root.update_idletasks()

        new_h = max(self.detail.winfo_reqheight(), 120)
        new_w = WIDGET_W + PILL_V_W
        self.canvas_v.config(height=new_h)

        nx = (max(0, self._pre_expand_x - WIDGET_W)
              if self._snap_edge == 'right' else self._pre_expand_x)
        self.root.geometry(f"{new_w}x{new_h}+{nx}+{self._pre_expand_y}")

    def _switch_panel_mode(self):
        """Cambia entre panel de tiempo y panel de tareas mientras está expandido."""
        old = self.detail if self._task_mode else self.task_panel
        new = self._active_panel()
        old.pack_forget()
        if self._expand_up:
            self._pill_row.pack_forget()
            new.pack(fill="x")
            self._pill_row.pack(fill="x")
        else:
            new.pack(fill="x")
        self.root.update_idletasks()
        new_h = self.root.winfo_reqheight()
        if self._expand_up:
            y = max(0, self._anchor_bottom_y - new_h)
        else:
            y = self._pre_expand_y
        self.root.geometry(f"{WIDGET_W}x{new_h}+{self._pre_expand_x}+{y}")

    def _do_collapse(self):
        self._collapse_job = None
        if not self._expanded:
            return

        if self._is_side_mode:
            self._collapse_side()
            self._expanded = False
            return

        panel = self._active_panel()
        if self._expand_up:
            panel.pack_forget()
            self._pill_row.pack_forget()
            self._pill_row.pack(fill="x")
        else:
            panel.pack_forget()

        was_expand_up   = self._expand_up
        anchor_bottom   = self._anchor_bottom_y
        self._expanded      = False
        self._expand_up     = False
        self._task_mode     = False   # resetear al colapsar
        self._pins_showing  = False   # forzar recalculo del ancho al siguiente refresh
        self.root.wm_attributes("-alpha", ALPHA_COLLAPSED)
        self.root.update_idletasks()
        new_h = self.root.winfo_reqheight()
        if was_expand_up:
            # Mantener el borde inferior fijo al colapsar
            y = anchor_bottom - new_h
        else:
            y = self._pre_expand_y
        # Restaurar al ancho del contenido en la MISMA posición X donde estaba antes de expandir
        new_w = self.root.winfo_reqwidth()
        self.root.geometry(f"{new_w}x{new_h}+{self._pre_expand_x}+{y}")

    def _collapse_side(self):
        """Colapsar al estado de pastilla vertical estrecha."""
        self.detail.pack_forget()
        self.pill_v.pack_forget()
        self.pill_v.pack(fill="both", expand=True)
        self.canvas_v.config(height=PILL_V_H)
        self.root.wm_attributes("-alpha", ALPHA_COLLAPSED)
        self.root.geometry(
            f"{PILL_V_W}x{PILL_V_H}+{self._pre_expand_x}+{self._pre_expand_y}")

    def _check_hover(self):
        try:
            px, py = self.root.winfo_pointerxy()
            wx = self.root.winfo_x()
            wy = self.root.winfo_y()
            ww = self.root.winfo_width()
            wh = self.root.winfo_height()
            inside = wx <= px <= wx + ww and wy <= py <= wy + wh
        except tk.TclError:
            return

        # Detectar si el mouse está sobre el icono de tareas
        want_task_mode = False
        try:
            bx = self.btn_task.winfo_rootx()
            by = self.btn_task.winfo_rooty()
            bw = max(self.btn_task.winfo_width(), 18)
            bh = max(self.btn_task.winfo_height(), 18)
            want_task_mode = inside and (bx <= px <= bx + bw and by <= py <= by + bh)
        except Exception:
            pass

        # Detectar si el mouse está sobre nombre o tiempo (no sobre los botones ni el panel de tareas)
        want_time_mode = False
        try:
            for w in (self.lbl_pill_name, self.lbl_pill_time):
                wx2 = w.winfo_rootx()
                wy2 = w.winfo_rooty()
                ww2 = max(w.winfo_width(), 10)
                wh2 = max(w.winfo_height(), 10)
                if wx2 <= px <= wx2 + ww2 and wy2 <= py <= wy2 + wh2:
                    want_time_mode = True
                    break
            want_time_mode = inside and want_time_mode
        except Exception:
            pass

        if not self._locked and not self._did_drag:
            if inside:
                if self._collapse_job is not None:
                    self.root.after_cancel(self._collapse_job)
                    self._collapse_job = None
                if self._expanded:
                    # Cambiar a modo tareas si se hoverea el icono
                    if want_task_mode and not self._task_mode:
                        self._task_mode = True
                        self._switch_panel_mode()
                        self._rebuild_task_list()
                    # Volver a modo tiempo si el mouse está en la pastilla (fuera del icono)
                    elif want_time_mode and not want_task_mode and self._task_mode:
                        self._task_mode = False
                        self._switch_panel_mode()
                else:
                    self._task_mode = want_task_mode
                    self._expand()
                    if self._task_mode:
                        self._rebuild_task_list()
            else:
                if self._expanded and self._collapse_job is None:
                    self._collapse_job = self.root.after(COLLAPSE_DELAY, self._do_collapse)
        elif self._locked and not self._did_drag:
            # Bloqueado: solo el icono de tareas activa el panel
            if inside and want_task_mode:
                if self._collapse_job is not None:
                    self.root.after_cancel(self._collapse_job)
                    self._collapse_job = None
                if not self._expanded:
                    self._task_mode = True
                    self._expand()
                    self._rebuild_task_list()
                elif not self._task_mode:
                    self._task_mode = True
                    self._switch_panel_mode()
                    self._rebuild_task_list()
            elif not inside and self._expanded and self._task_mode and self._collapse_job is None:
                self._collapse_job = self.root.after(COLLAPSE_DELAY, self._do_collapse)

        self.root.after(HOVER_CHECK_MS, self._check_hover)

    def _toggle_lock(self):
        """Activa/desactiva el bloqueo de hover. Si está expandido, colapsa primero."""
        self._locked = not self._locked
        self.btn_pin.config(fg=ACCENT if self._locked else TEXT_DIM)
        if self._locked and self._expanded:
            if self._collapse_job:
                self.root.after_cancel(self._collapse_job)
                self._collapse_job = None
            self._do_collapse()

    # ── Drag ──────────────────────────────────────────────────────────────────

    def _start_drag(self, event):
        self._drag_x  = event.x_root - self.root.winfo_x()
        self._drag_y  = event.y_root - self.root.winfo_y()
        self._did_drag = False

    def _do_drag(self, event):
        self._did_drag = True
        self.root.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _end_drag(self, event):
        """Al soltar queda en la posición exacta donde se soltó (sin snap).

        Solo actualiza _snap_edge (para que el hover sepa hacia dónde expandir)
        y cambia entre modo pill/pill_v si el borde más cercano cambia de tipo.
        """
        if not self._did_drag:
            return
        self._did_drag = False

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        wx = self.root.winfo_x()
        wy = self.root.winfo_y()
        ww = self.root.winfo_width()
        wh = self.root.winfo_height()

        dist_top    = abs(wy)
        dist_bottom = abs(sh - (wy + wh))
        dist_left   = abs(wx)
        dist_right  = abs(sw - (wx + ww))
        nearest = min(dist_top, dist_bottom, dist_left, dist_right)

        if nearest == dist_top:
            new_edge = 'top'
        elif nearest == dist_bottom:
            new_edge = 'bottom'
        elif nearest == dist_left:
            new_edge = 'left'
        else:
            new_edge = 'right'

        new_is_side = (new_edge == 'left')

        # Colapsar si estaba expandido
        if self._expanded:
            if self._collapse_job:
                self.root.after_cancel(self._collapse_job)
                self._collapse_job = None
            panel = self._active_panel()
            if self._is_side_mode:
                panel.pack_forget()
                self.pill_v.pack_forget()
                self.pill_v.pack(fill="both", expand=True)
            else:
                if self._expand_up:
                    panel.pack_forget()
                    self._pill_row.pack_forget()
                    self._pill_row.pack(fill="x")
                else:
                    panel.pack_forget()
            self._expanded  = False
            self._expand_up = False
            self.root.wm_attributes("-alpha", ALPHA_COLLAPSED)

        self._snap_edge = new_edge

        # Cambiar modo (pill ↔ pill_v) según tipo de borde, SIN mover la ventana
        if new_is_side and not self._is_side_mode:
            self._is_side_mode = True
            self._pill_row.pack_forget()
            self.canvas_v.config(height=PILL_V_H)
            self.pill_v.pack(fill="both", expand=True)
            self.root.update_idletasks()
            self.root.geometry(f"{PILL_V_W}x{PILL_V_H}+{wx}+{wy}")
        elif not new_is_side and self._is_side_mode:
            self._is_side_mode = False
            self.pill_v.pack_forget()
            self._pill_row.pack(fill="x")
            self._pins_showing = False   # forzar recalculo de ancho al volver de modo lateral
            self.root.update_idletasks()
            self.root.geometry(f"{WIDGET_W}x{self.root.winfo_reqheight()}+{wx}+{wy}")

    # ── Navegacion de historial por fechas ────────────────────────────────────

    def _navigate_history(self, delta: int):
        new_offset = self._view_date_offset + delta
        if new_offset > 0:
            return  # No ir al futuro
        self._view_date_offset = new_offset

        # Destruir filas existentes para reconstruirlas con los datos del nuevo dia
        for row_data in self.desk_rows.values():
            row_data["outer"].destroy()
        self.desk_rows.clear()

        if self._view_date_offset == 0:
            self.lbl_nav_date.config(text=" hoy ", fg=TEXT_DIM)
        else:
            d = date.today() + timedelta(days=self._view_date_offset)
            self.lbl_nav_date.config(text=f" {d.strftime('%d/%m')} ", fg=ACCENT)

    def _get_history_for_date(self, offset: int) -> dict:
        """Carga el historial de un dia especifico por offset desde hoy (0=hoy)."""
        d = date.today() + timedelta(days=offset)
        if not Path(HISTORY_FILE).exists():
            return {}
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {int(k): float(v) for k, v in data.get(str(d), {}).items()}
        except (json.JSONDecodeError, ValueError):
            return {}

    # ── Refresco de datos ─────────────────────────────────────────────────────

    def _schedule_refresh(self):
        self._refresh()
        self.root.after(UI_REFRESH_MS, self._schedule_refresh)

    def _refresh(self):
        # ── Detectar cambio de día → reset automático de contadores ──────────
        today = date.today()
        if today != self._today:
            self._today = today
            reset_today()
            with _task_lock:
                _tasks.clear()
                _tasks.update(load_tasks())

        _pomo_tick()
        polled = self.dll.GetCurrentDesktopNumber()
        with _lock:
            current   = _current_desk
            paused    = _paused
            idle_p    = _idle_paused
        if 0 <= polled < MAX_DESKTOPS and polled != current:
            _switch_desktop(polled)
            current = polled

        secs      = _get_live_seconds(current)
        desk_name = _get_desk_name(current)

        # Pastilla — color e icono segun estado
        if idle_p:
            pill_fg    = TEXT_WARN
            pause_icon = "z"     # indica inactividad
            pause_fg   = TEXT_WARN
        elif paused:
            pill_fg    = TEXT_RST
            pause_icon = "▶"
            pause_fg   = TEXT_RST
        else:
            pill_fg    = ACCENT
            pause_icon = "⏸"
            pause_fg   = TEXT_DIM

        self.lbl_pill_name.config(text=desk_name, fg=pill_fg)
        self.lbl_pill_time.config(text=_fmt_time(secs), fg=pill_fg)
        self.btn_pause_pill.config(text=pause_icon, fg=pause_fg)

        # Icono de tareas: mostrar cantidad de pendientes
        with _task_lock:
            pending = sum(1 for t in _tasks.get(current, []) if not t["done"])
        task_icon_fg = ACCENT if pending > 0 else TEXT_DIM
        self.btn_task.config(text=f"☑{pending}" if pending else "☑", fg=task_icon_fg)

        if self._is_side_mode:
            self._update_pill_v(desk_name, secs, pill_fg)

        # Panel expandido — escritorio actual
        self.lbl_desk.config(text=desk_name)
        self.lbl_time.config(text=_fmt_time(secs))
        if idle_p:
            self.btn_pause.config(text="Inactivo (click para reanudar)")
        else:
            self.btn_pause.config(text="▶  Reanudar" if paused else "⏸  Pausar")

        # ── Vista de dia pasado (read-only) ───────────────────────────────────
        if self._view_date_offset != 0:
            hist = self._get_history_for_date(self._view_date_offset)
            visible = sorted(d for d in hist.keys() if 0 <= d < MAX_DESKTOPS)

            # Eliminar filas que ya no aplican
            stale = set(self.desk_rows.keys()) - set(visible)
            for d in stale:
                self.desk_rows[d]["outer"].destroy()
                del self.desk_rows[d]

            for desk in visible:
                if desk not in self.desk_rows:
                    self._add_desk_row(desk, static=True)
                row = self.desk_rows[desk]
                row["outer"].config(bg=BG_CARD)
                row["row_frame"].config(bg=BG_CARD)
                row["lbl_name"].config(bg=BG_CARD, fg=TEXT_MAIN,
                                       text=f"  {_get_desk_name(desk)}")
                row["lbl_time"].config(bg=BG_CARD, fg=TEXT_DIM,
                                       text=_fmt_time(hist.get(desk, 0)))
            self._refresh_pomo()
            return

        # ── Vista del dia actual (viva) ───────────────────────────────────────
        with _lock:
            known = set(_desk_seconds.keys())
        known.add(current)
        visible = sorted(d for d in known if 0 <= d < MAX_DESKTOPS)

        for desk in visible:
            if desk not in self.desk_rows:
                self._add_desk_row(desk)
            row         = self.desk_rows[desk]
            active      = desk == current
            bg          = BG_ACTIVE if active else BG_CARD
            desk_paused = desk in _paused_desks
            live_secs   = _get_live_seconds(desk)

            row["outer"].config(bg=bg)
            row["row_frame"].config(bg=bg)
            row["lbl_name"].config(
                bg=bg, fg=ACCENT if active else TEXT_MAIN,
                text=f"  {_get_desk_name(desk)}"
            )
            time_fg = TEXT_DIM if desk_paused else TEXT_TIME
            row["lbl_time"].config(bg=bg, fg=time_fg, text=_fmt_time(live_secs))
            row["btn_rst"].config(bg=bg)
            row["btn_pause_row"].config(
                bg=bg,
                text="▶" if desk_paused else "⏸",
                fg=TEXT_RST if desk_paused else TEXT_DIM,
            )

            # Barra de progreso hacia la meta diaria
            goal = _desk_goals.get(desk)
            if goal and goal > 0:
                ratio = min(1.0, live_secs / goal)
                if ratio >= 0.9:
                    bar_color = TEXT_TIME
                elif ratio >= 0.5:
                    bar_color = TEXT_WARN
                else:
                    bar_color = TEXT_RST
                row["bar_fill"].config(bg=bar_color)
                row["bar_fill"].place(x=0, y=0, relwidth=ratio, height=3)
                if not row.get("bar_visible"):
                    row["bar_bg"].pack(fill="x")
                    row["bar_visible"] = True
            else:
                if row.get("bar_visible"):
                    row["bar_bg"].pack_forget()
                    row["bar_visible"] = False

        self._refresh_pomo()
        self._update_pill_pins()

    # ── Tareas fijadas en pastilla ────────────────────────────────────────────

    def _update_pill_pins(self):
        """Actualiza el label de tareas fijadas y redimensiona el root si cambia el estado."""
        with _lock:
            desk = _current_desk
        with _task_lock:
            pinned = [t["text"] for t in _tasks.get(desk, [])
                      if t.get("pinned") and not t.get("done")]

        if not pinned:
            text = ""
        else:
            MAX_CHARS = 30
            parts: list[str] = []
            total = 0
            for txt in pinned:
                if total + len(txt) > MAX_CHARS:
                    gap = MAX_CHARS - total
                    if gap > 3:
                        parts.append(txt[:gap - 1] + "…")
                    elif not parts:
                        parts.append(txt[:MAX_CHARS - 1] + "…")
                    break
                parts.append(txt)
                total += len(txt) + 3   # 3 = separador " · "
            text = "  📌 " + "  ·  ".join(parts)

        # Actualizar color por si ACCENT cambió en settings
        self.lbl_pill_pins.config(text=text, fg=ACCENT)

        has_pins = bool(text)
        if has_pins == self._pins_showing:
            return   # sin cambio → no tocar geometría

        self._pins_showing = has_pins

        # Solo redimensionar en modo pastilla (no expandido, no lateral)
        if self._expanded or self._is_side_mode:
            return

        self.root.update_idletasks()
        new_w     = self.root.winfo_reqwidth()
        h         = self.root.winfo_height()
        y         = self.root.winfo_y()
        # Anclar el BORDE DERECHO: la ventana crece/encoge hacia la izquierda
        cur_right = self.root.winfo_x() + self.root.winfo_width()
        new_x     = cur_right - new_w
        self.root.geometry(f"{new_w}x{h}+{new_x}+{y}")
        # NO tocar _pre_expand_x aquí: eso lo gestiona _expand al hacer hover

    # ── Refresco Pomodoro ─────────────────────────────────────────────────────

    def _pomo_urgency_color(self, remaining: float, total: int,
                            base_color: str) -> str:
        """Devuelve color según urgencia: normal → naranja → rojo."""
        if total <= 0:
            return base_color
        ratio = remaining / total
        if ratio > 0.5:
            return base_color
        if ratio > 0.2:
            return "#f5a623"   # naranja
        return TEXT_RST        # rojo

    def _refresh_pomo(self):
        with _pomo_lock:
            active    = _pomo_active
            running   = _pomo_running
            phase     = _pomo_phase
            remaining = _pomo_remaining
            sound     = _pomo_sound

        # Etiqueta y color base por fase
        if phase == "focus":
            base_color  = ACCENT
            phase_label = "Enfoque"
            total       = _pomo_focus_dur
        elif phase == "break":
            base_color  = TEXT_TIME
            phase_label = "Descanso"
            total       = _pomo_break_dur
        else:
            base_color  = TEXT_WARN
            phase_label = "Desc. largo"
            total       = _pomo_long_dur

        if not active:
            # Estado inactivo: todo en gris
            self.pomo_dot.config(fg=TEXT_DIM)
            self.pomo_phase_lbl.config(text="Pomodoro", fg=TEXT_DIM)
            self.pomo_time_lbl.config(text="--:--", fg=TEXT_DIM)
            self.pomo_play_btn.config(text="▶", fg=TEXT_DIM)
            self.pomo_reset_btn.config(fg=TEXT_DIM)
            self.pomo_dismiss_btn.config(fg=TEXT_DIM)
            self.pomo_focus_sel.config(fg=TEXT_DIM, bg=BG_CARD)
            self.pomo_break_sel.config(fg=TEXT_DIM, bg=BG_CARD)
            self.pomo_pill_canvas.delete("all")
        else:
            # Color con gradiente de urgencia
            disp_color = self._pomo_urgency_color(remaining, total, base_color)
            if not running:
                disp_color = TEXT_DIM

            m, s     = divmod(max(0, int(remaining)), 60)
            time_str = f"{m:02d}:{s:02d}"

            self.pomo_dot.config(fg=disp_color)
            self.pomo_phase_lbl.config(text=phase_label, fg=TEXT_MAIN)
            self.pomo_time_lbl.config(text=time_str, fg=disp_color)
            self.pomo_play_btn.config(
                text="⏸" if running else "▶",
                fg=TEXT_DIM if running else base_color
            )
            self.pomo_reset_btn.config(fg=TEXT_DIM)
            self.pomo_dismiss_btn.config(fg=TEXT_DIM)
            self.pomo_focus_sel.config(
                fg=ACCENT    if phase == "focus" else TEXT_DIM,
                bg=BG_ACTIVE if phase == "focus" else BG_CARD
            )
            self.pomo_break_sel.config(
                fg=TEXT_TIME if phase != "focus" else TEXT_DIM,
                bg=BG_ACTIVE if phase != "focus" else BG_CARD
            )
            self._draw_pomo_pill(remaining, total, disp_color, m)

        # Sonido
        self.pomo_sound_btn.config(
            text="🔔" if sound else "🔕",
            fg=ACCENT if sound else TEXT_DIM
        )

    def _draw_pomo_pill(self, remaining: float, total: int,
                        color: str, minutes: int):
        c = self.pomo_pill_canvas
        c.delete("all")
        ratio = max(0.0, min(1.0, remaining / total)) if total > 0 else 0.0
        c.create_arc(3, 3, 23, 23, start=90, extent=359.9,
                     outline=BG_CARD, width=2, style="arc")
        if ratio > 0.005:
            c.create_arc(3, 3, 23, 23, start=90,
                         extent=-round(359.9 * ratio),
                         outline=color, width=2, style="arc")
        c.create_text(13, 13, text=str(minutes),
                      fill=color, font=("Consolas", 8, "bold"))

    # ── Acciones Pomodoro ─────────────────────────────────────────────────────

    def _pomo_toggle_play(self):
        global _pomo_active, _pomo_running, _pomo_last_tick
        global _pomo_phase, _pomo_remaining
        with _pomo_lock:
            if not _pomo_active:
                _pomo_active    = True
                _pomo_phase     = "focus"
                _pomo_remaining = float(_pomo_focus_dur)
                _pomo_running   = True
                _pomo_last_tick = time.monotonic()
            elif _pomo_running:
                _pomo_running = False
            else:
                _pomo_running   = True
                _pomo_last_tick = time.monotonic()

    def _pomo_reset_phase(self):
        global _pomo_remaining, _pomo_last_tick
        with _pomo_lock:
            if _pomo_phase == "focus":
                _pomo_remaining = float(_pomo_focus_dur)
            elif _pomo_phase == "break":
                _pomo_remaining = float(_pomo_break_dur)
            else:
                _pomo_remaining = float(_pomo_long_dur)
            if _pomo_running:
                _pomo_last_tick = time.monotonic()

    def _pomo_dismiss(self):
        global _pomo_active, _pomo_running, _pomo_phase, _pomo_remaining
        with _pomo_lock:
            _pomo_active    = False
            _pomo_running   = False
            _pomo_phase     = "focus"
            _pomo_remaining = float(_pomo_focus_dur)

    def _pomo_set_phase(self, phase: str):
        global _pomo_phase, _pomo_remaining, _pomo_last_tick, _pomo_active, _pomo_running
        with _pomo_lock:
            if not _pomo_active:
                _pomo_active    = True
                _pomo_running   = True
                _pomo_last_tick = time.monotonic()
            _pomo_phase = phase
            if phase == "focus":
                _pomo_remaining = float(_pomo_focus_dur)
            elif phase == "break":
                _pomo_remaining = float(_pomo_break_dur)
            else:
                _pomo_remaining = float(_pomo_long_dur)
            if _pomo_running:
                _pomo_last_tick = time.monotonic()

    def _pomo_toggle_sound(self):
        global _pomo_sound
        with _pomo_lock:
            _pomo_sound = not _pomo_sound
        save_settings()

    def _pomo_edit_dur(self, kind: str):
        global _pomo_focus_dur, _pomo_break_dur, _pomo_long_dur, _pomo_long_every
        labels = {"focus": "Enfoque (minutos)", "break": "Descanso (minutos)",
                  "long": "Descanso largo (minutos)", "sessions": "Sesiones para descanso largo"}
        defaults = {"focus": _pomo_focus_dur // 60, "break": _pomo_break_dur // 60,
                    "long": _pomo_long_dur // 60, "sessions": _pomo_long_every}
        result = sd.askinteger("Pomodoro — " + labels[kind], labels[kind],
                               initialvalue=defaults[kind], minvalue=1, maxvalue=999,
                               parent=self.root)
        if result is None:
            return
        with _pomo_lock:
            if kind == "focus":
                _pomo_focus_dur = result * 60
            elif kind == "break":
                _pomo_break_dur = result * 60
            elif kind == "long":
                _pomo_long_dur = result * 60
            else:
                _pomo_long_every = result
        # Actualizar etiquetas
        self.pomo_lbl_focus_dur.config(text=f"F:{_pomo_focus_dur//60}m")
        self.pomo_lbl_break_dur.config(text=f"D:{_pomo_break_dur//60}m")
        self.pomo_lbl_long_dur.config(text=f"L:{_pomo_long_dur//60}m")
        self.pomo_lbl_sessions.config(text=f"x{_pomo_long_every}")
        save_settings()

    # ── To-Do List ────────────────────────────────────────────────────────────

    def _task_add(self):
        text = self.task_entry_var.get().strip()
        if not text or text == self._task_entry_placeholder:
            return
        with _lock:
            desk = _current_desk
        today = str(date.today())
        task = {"id": f"{desk}_{time.time()}", "text": text,
                "done": False, "pinned": False, "date_done": None}
        with _task_lock:
            lst = _tasks.setdefault(desk, [])
            # Insertar antes de la primera completada (o al inicio si no hay)
            idx = next((i for i, t in enumerate(lst) if t["done"]), len(lst))
            # Insertar al inicio del grupo incompleto
            first_unpinned = next((i for i, t in enumerate(lst)
                                   if not t["pinned"] and not t["done"]), idx)
            lst.insert(first_unpinned, task)
        # Limpiar entrada y devolver foco para siguiente tarea
        self.task_entry.delete(0, "end")
        self.task_entry.config(fg=TEXT_MAIN)
        self.task_entry.focus_set()
        save_tasks()
        self._rebuild_task_list()

    def _task_toggle_done(self, desk: int, task_id: str):
        today = str(date.today())
        with _task_lock:
            lst = _tasks.get(desk, [])
            for t in lst:
                if t["id"] == task_id:
                    t["done"] = not t["done"]
                    t["date_done"] = today if t["done"] else None
                    if t["done"]:
                        t["pinned"] = False  # completar quita el fijado
                    break
        save_tasks()
        self._rebuild_task_list()

    def _task_toggle_pin(self, desk: int, task_id: str):
        with _task_lock:
            lst = _tasks.get(desk, [])
            idx = next((i for i, t in enumerate(lst) if t["id"] == task_id), None)
            if idx is None:
                return
            task = lst[idx]
            new_pin = not task.get("pinned")
            task["pinned"] = new_pin
            lst.pop(idx)
            if new_pin:
                # Insertar al FINAL del grupo fijado (después del último pinned no-done)
                insert_at = next(
                    (i for i, t in enumerate(lst) if not t.get("pinned") or t["done"]),
                    len(lst)
                )
            else:
                # Insertar al INICIO del grupo no-fijado incompleto
                insert_at = next(
                    (i for i, t in enumerate(lst) if not t.get("pinned") and not t["done"]),
                    next((i for i, t in enumerate(lst) if t["done"]), len(lst))
                )
            lst.insert(insert_at, task)
        save_tasks()
        self._rebuild_task_list()

    def _task_delete(self, desk: int, task_id: str):
        with _task_lock:
            lst = _tasks.get(desk, [])
            _tasks[desk] = [t for t in lst if t["id"] != task_id]
        save_tasks()
        self._rebuild_task_list()

    def _task_move_to_desk(self, desk: int, task_id: str, target_desk: int):
        """Mueve una tarea a otro escritorio virtual."""
        with _task_lock:
            lst = _tasks.get(desk, [])
            task = next((t for t in lst if t["id"] == task_id), None)
            if task is None:
                return
            _tasks[desk] = [t for t in lst if t["id"] != task_id]
            _tasks.setdefault(target_desk, []).append(task)
        save_tasks()
        self._rebuild_task_list()

    def _task_show_move_menu(self, event, desk: int, task_id: str):
        """Muestra un menú contextual para mover la tarea a otro escritorio."""
        try:
            count = self.dll.GetDesktopCount()
        except Exception:
            count = MAX_DESKTOPS
        menu = tk.Menu(self.root, tearoff=0, bg=BG_CARD, fg=TEXT_MAIN,
                       activebackground=BG_ACTIVE, activeforeground=ACCENT,
                       font=("Segoe UI", 9))
        added = 0
        for i in range(count):
            if i != desk:
                name = _get_desk_name(i)
                menu.add_command(
                    label=f"{i + 1}  {name}",
                    command=lambda t=i: self._task_move_to_desk(desk, task_id, t)
                )
                added += 1
        if added == 0:
            return
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _task_move(self, desk: int, task_id: str, direction: int, rebuild: bool = True):
        """Mueve la tarea +1 (abajo) o -1 (arriba) dentro de su grupo."""
        with _task_lock:
            lst = _tasks.get(desk, [])
            idx = next((i for i, t in enumerate(lst) if t["id"] == task_id), None)
            if idx is None:
                return
            task = lst[idx]
            # Solo mover entre tareas del mismo grupo (pinned, normal o done)
            group = [i for i, t in enumerate(lst)
                     if t["done"] == task["done"] and t["pinned"] == task["pinned"]]
            pos_in_group = group.index(idx)
            new_pos = pos_in_group + direction
            if new_pos < 0 or new_pos >= len(group):
                return
            other_idx = group[new_pos]
            lst[idx], lst[other_idx] = lst[other_idx], lst[idx]
        if rebuild:
            save_tasks()
            self._rebuild_task_list()

    def _task_rename(self, desk: int, task_id: str, lbl: tk.Label):
        """Inline rename de una tarea."""
        with _task_lock:
            task = next((t for t in _tasks.get(desk, []) if t["id"] == task_id), None)
        if task is None:
            return
        lbl.pack_forget()
        var = tk.StringVar(value=task["text"])
        entry = tk.Entry(lbl.master, textvariable=var, bg=BG_ACTIVE, fg=TEXT_MAIN,
                         font=("Segoe UI", 9), relief="flat",
                         insertbackground=ACCENT, width=18)
        entry.pack(side="left", fill="x", expand=True)
        entry.select_range(0, "end")
        entry.focus_set()

        def confirm(_=None):
            new_text = var.get().strip()
            if new_text:
                with _task_lock:
                    for t in _tasks.get(desk, []):
                        if t["id"] == task_id:
                            t["text"] = new_text
                            break
                save_tasks()
            entry.destroy()
            lbl.pack(side="left", fill="x", expand=True)
            self._rebuild_task_list()

        entry.bind("<Return>",   confirm)
        entry.bind("<Escape>",   confirm)
        entry.bind("<FocusOut>", confirm)

    def _task_drag_start(self, event, desk: int, task_id: str):
        self._drag_id     = task_id
        self._drag_desk   = desk
        self._drag_last_y = event.y_root
        self._drag_moved  = False

    def _task_drag_motion(self, event, desk: int, task_id: str):
        if self._drag_id != task_id:
            return
        dy = event.y_root - self._drag_last_y
        ROW_H = 22   # altura aproximada de cada fila
        if abs(dy) >= ROW_H:
            self._drag_moved = True
            direction = 1 if dy > 0 else -1
            # No reconstruir durante el arrastre para mantener el binding activo
            self._task_move(desk, task_id, direction, rebuild=False)
            self._drag_last_y = event.y_root

    def _task_drag_end(self, desk: int, task_id: str):
        if self._drag_id == task_id:
            if self._drag_moved:
                # Guardar y reconstruir ahora que terminó el arrastre
                save_tasks()
                self._rebuild_task_list()
            else:
                # Click sin arrastre: no hacer nada (el botón ☐ se encarga del done)
                pass
        self._drag_id    = None
        self._drag_moved = False

    def _rebuild_task_list(self):
        """Reconstruye la lista visual de tareas del escritorio actual."""
        with _lock:
            desk = _current_desk

        self.lbl_task_hdr.config(text=f"TAREAS — {_get_desk_name(desk)}")

        for w in self.tasks_list_frame.winfo_children():
            w.destroy()
        self.task_rows.clear()

        tasks = _task_sorted(desk)
        if not tasks:
            tk.Label(self.tasks_list_frame, text="Sin tareas",
                     bg=BG_DARK, fg=TEXT_DIM, font=("Segoe UI", 8)).pack(pady=4)
            return

        font_strike = tkfont.Font(family="Segoe UI", size=9, overstrike=True)
        font_normal = ("Segoe UI", 9)
        shown_sep   = False

        for task in tasks:
            tid  = task["id"]
            done = task["done"]
            pin  = task["pinned"]

            if done and not shown_sep:
                sep = tk.Frame(self.tasks_list_frame, bg=BG_ACTIVE, height=1)
                sep.pack(fill="x", pady=(2, 2))
                shown_sep = True

            bg  = BG_ACTIVE if pin and not done else BG_CARD
            row = tk.Frame(self.tasks_list_frame, bg=bg)
            row.pack(fill="x", pady=1)

            # ── Izquierda: drag handle (arrastre = reordenar) ────────────────
            if not done:
                drag_lbl = tk.Label(row, text="⠿", bg=bg, fg=TEXT_DIM,
                                    font=("Segoe UI", 11), cursor="fleur", padx=3)
                drag_lbl.pack(side="left")
                drag_lbl.bind("<ButtonPress-1>",
                              lambda e, d=desk, t=tid: self._task_drag_start(e, d, t))
                drag_lbl.bind("<B1-Motion>",
                              lambda e, d=desk, t=tid: self._task_drag_motion(e, d, t))
                drag_lbl.bind("<ButtonRelease-1>",
                              lambda e, d=desk, t=tid: self._task_drag_end(d, t))
            else:
                sp = tk.Label(row, text=" ", bg=bg, padx=3)
                sp.pack(side="left")

            # ── Botón completar (☐/☑) ─────────────────────────────────────────
            done_lbl = tk.Label(row, text="☑" if done else "☐", bg=bg,
                                fg=TEXT_DIM if done else TEXT_MAIN,
                                font=("Segoe UI", 9), cursor="hand2", padx=2)
            done_lbl.pack(side="left")
            done_lbl.bind("<Button-1>",
                          lambda _e, d=desk, t=tid: self._task_toggle_done(d, t))

            # ── Centro: nombre (click = renombrar) ───────────────────────────
            txt_fg   = TEXT_DIM if done else TEXT_MAIN
            txt_font = font_strike if done else font_normal
            OVERHEAD = 110  # drag + checkbox + pin + move + del + paddings
            txt_lbl  = tk.Label(row, text=task["text"], bg=bg, fg=txt_fg, font=txt_font,
                                anchor="w", cursor="hand2", justify="left",
                                wraplength=WIDGET_W - OVERHEAD)
            txt_lbl.pack(side="left", fill="x", expand=True)
            txt_lbl.bind("<Button-1>",
                         lambda _e, d=desk, t=tid, l=txt_lbl: self._task_rename(d, t, l))

            # ── Derecha: pin (📌) → mover escritorio → X ─────────────────────
            pin_lbl = tk.Label(row, text="📌" if pin else "📍", bg=bg,
                               fg=ACCENT if pin else TEXT_DIM,
                               font=("Segoe UI", 9), cursor="hand2", padx=2)
            pin_lbl.pack(side="right")
            pin_lbl.bind("<Button-1>",
                         lambda _e, d=desk, t=tid: self._task_toggle_pin(d, t))

            if not done:
                move_lbl = tk.Label(row, text="→", bg=bg, fg=TEXT_DIM,
                                    font=("Segoe UI", 8, "bold"), cursor="hand2", padx=2)
                move_lbl.pack(side="right")
                move_lbl.bind("<Button-1>",
                              lambda e, d=desk, t=tid: self._task_show_move_menu(e, d, t))
                move_lbl.bind("<Enter>", lambda _e, l=move_lbl: l.config(fg=ACCENT))
                move_lbl.bind("<Leave>", lambda _e, l=move_lbl: l.config(fg=TEXT_DIM))

            del_lbl = tk.Label(row, text="✕", bg=bg, fg=TEXT_DIM,
                               font=("Segoe UI", 8), cursor="hand2", padx=2)
            del_lbl.pack(side="right")
            del_lbl.bind("<Button-1>",
                         lambda _e, d=desk, t=tid: self._task_delete(d, t))
            del_lbl.bind("<Enter>", lambda _e, l=del_lbl: l.config(fg=TEXT_RST))
            del_lbl.bind("<Leave>", lambda _e, l=del_lbl: l.config(fg=TEXT_DIM))

            self.task_rows.append({"frame": row, "id": tid})

        # Ajustar geometría de la ventana al nuevo contenido
        if self._expanded and self._task_mode:
            self.root.update_idletasks()
            new_h = self.root.winfo_reqheight()
            if self._expand_up:
                y = max(0, self._anchor_bottom_y - new_h)
            else:
                y = self._pre_expand_y
            self.root.geometry(f"{WIDGET_W}x{new_h}+{self._pre_expand_x}+{y}")

    def _update_pill_v(self, name: str, secs: float, color: str):
        """Actualiza el canvas de la pastilla vertical (bordes laterales).

        Canvas de altura fija (PILL_V_H). Sin ningún resize — usar SetWindowPos
        en el loop de refresco hace que Windows ancle la ventana a un escritorio
        virtual especifico y la saque del modo "visible en todos".

        Layout proporcional:
          - Nombre rotado 90°  →  centrado en el 45 % superior
          - Stack horizontal   →  centrado en el 55 % inferior
              MM (o H:MM)
              ..
              SS
        """
        c  = self.canvas_v
        cx = PILL_V_W // 2
        h  = c.winfo_height() or PILL_V_H

        c.delete("all")

        # Nombre rotado — posicion en el 45 % superior
        c.create_text(cx, int(h * 0.25), text=name,
                      fill=color, font=("Segoe UI", 8), angle=90, anchor="center")

        # Stack del tiempo — centrado en el 55 % inferior
        top, bot = _split_time(secs)
        SPACING  = 15
        mid_y    = int(h * 0.72)
        c.create_text(cx, mid_y - SPACING, text=top,
                      fill=color, font=("Consolas", 10, "bold"), anchor="center")
        c.create_text(cx, mid_y,           text="..",
                      fill=color, font=("Consolas", 8), anchor="center")
        c.create_text(cx, mid_y + SPACING, text=bot,
                      fill=color, font=("Consolas", 10, "bold"), anchor="center")

    def _add_desk_row(self, desk: int, static: bool = False):
        outer = tk.Frame(self.list_frame, bg=BG_CARD)
        outer.pack(fill="x", pady=1)

        row_frame = tk.Frame(outer, bg=BG_CARD, pady=2)
        row_frame.pack(fill="x")

        if not static:
            btn_del = tk.Label(row_frame, text="✕", bg=BG_CARD, fg=TEXT_DIM,
                               font=("Segoe UI", 8), cursor="hand2", padx=3)
            btn_del.pack(side="right")
            btn_del.bind("<Button-1>", lambda _e, d=desk: self._delete_desk(d))
            btn_del.bind("<Enter>",    lambda _e, b=btn_del: b.config(fg=TEXT_RST))
            btn_del.bind("<Leave>",    lambda _e, b=btn_del: b.config(fg=TEXT_DIM))

            btn_rst = tk.Label(row_frame, text="↺", bg=BG_CARD, fg=TEXT_DIM,
                               font=("Segoe UI", 9), cursor="hand2", padx=3)
            btn_rst.pack(side="right")
            btn_rst.bind("<Button-1>", lambda _e, d=desk: self._reset_desk(d))
            btn_rst.bind("<Enter>",    lambda _e, b=btn_rst: b.config(fg=TEXT_RST))
            btn_rst.bind("<Leave>",    lambda _e, b=btn_rst: b.config(fg=TEXT_DIM))

            btn_pause_row = tk.Label(row_frame, text="⏸", bg=BG_CARD, fg=TEXT_DIM,
                                     font=("Segoe UI", 9), cursor="hand2", padx=3)
            btn_pause_row.pack(side="right")
            btn_pause_row.bind("<Button-1>", lambda _e, d=desk: self._toggle_desk_pause(d))
        else:
            btn_rst = btn_pause_row = None

        lbl_time = tk.Label(row_frame, text="00:00", width=7,
                            bg=BG_CARD, fg=TEXT_TIME, font=FONT_MONO, anchor="e")
        lbl_time.pack(side="right")

        lbl_name = tk.Label(row_frame, text=f"  {_get_desk_name(desk)}",
                            bg=BG_CARD, fg=TEXT_MAIN, font=FONT_MONO,
                            anchor="w", cursor="xterm" if not static else "arrow")
        lbl_name.pack(side="left", fill="x", expand=True)

        if not static:
            lbl_name.bind("<Button-1>", lambda _e, d=desk: self._start_rename(d))
            lbl_name.bind("<Button-3>", lambda e, d=desk: self._show_goal_menu(d, e))
            lbl_time.bind("<Button-3>", lambda e, d=desk: self._show_goal_menu(d, e))

        # Barra de progreso (oculta hasta que se asigne una meta)
        bar_bg = tk.Frame(outer, bg=BG_DARK, height=3)
        bar_bg.pack_propagate(False)
        bar_fill = tk.Frame(bar_bg, bg=ACCENT, height=3)

        self.desk_rows[desk] = {
            "outer": outer, "row_frame": row_frame,
            "lbl_name": lbl_name, "lbl_time": lbl_time,
            "btn_rst": btn_rst, "btn_pause_row": btn_pause_row,
            "bar_bg": bar_bg, "bar_fill": bar_fill,
            "bar_visible": False,
        }

    # ── Goals ─────────────────────────────────────────────────────────────────

    def _show_goal_menu(self, desk: int, event):
        menu = tk.Menu(self.root, tearoff=0, bg=BG_DARK, fg=TEXT_MAIN,
                       activebackground=BG_ACTIVE, activeforeground=ACCENT,
                       font=("Segoe UI", 9))
        goal = _desk_goals.get(desk)
        label = f"Meta: {_fmt_time(goal)}" if goal else "Sin meta"
        menu.add_command(label=label, state="disabled", foreground=TEXT_DIM)
        menu.add_separator()
        for h in [1, 2, 4, 6, 8]:
            secs = h * 3600
            menu.add_command(
                label=f"  {h} hora{'s' if h > 1 else ''}  ({_fmt_time(secs)})",
                command=lambda s=secs, d=desk: self._set_desk_goal(d, s)
            )
        menu.add_command(label="  Personalizada...",
                         command=lambda d=desk: self._ask_custom_goal(d))
        if goal:
            menu.add_separator()
            menu.add_command(label="  Quitar meta",
                             command=lambda d=desk: self._set_desk_goal(d, 0),
                             foreground=TEXT_RST)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _set_desk_goal(self, desk: int, seconds: float):
        if seconds > 0:
            _desk_goals[desk] = seconds
        else:
            _desk_goals.pop(desk, None)
        save_goals()

    def _ask_custom_goal(self, desk: int):
        """Dialogo para introducir una meta personalizada (H:MM o minutos)."""
        current = _desk_goals.get(desk, 0)
        if current:
            h, rem = divmod(int(current), 3600)
            m, _   = divmod(rem, 60)
            default = f"{h}:{m:02d}" if h else str(m)
        else:
            default = ""
        result = sd.askstring(
            "Meta diaria",
            f"{_get_desk_name(desk)}\nEjemplos: 2:00 = 2h  |  90 = 90 min",
            initialvalue=default,
            parent=self.root
        )
        if result is None:
            return
        result = result.strip()
        secs = 0.0
        if result:
            parts = result.split(":")
            try:
                if len(parts) == 2:
                    secs = int(parts[0]) * 3600 + int(parts[1]) * 60
                else:
                    secs = float(result) * 60
            except ValueError:
                pass
        self._set_desk_goal(desk, secs)

    # ── Ajustes de apariencia ─────────────────────────────────────────────────

    def _show_settings(self):
        global ALPHA_COLLAPSED, ALPHA_EXPANDED, ACCENT
        orig_alpha_c = ALPHA_COLLAPSED
        orig_alpha_e = ALPHA_EXPANDED
        orig_accent  = ACCENT

        win = tk.Toplevel(self.root)
        win.title("Ajustes — DeskTimer")
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        win.wm_attributes("-topmost", True)

        tk.Label(win, text="Apariencia", bg=BG_DARK, fg=TEXT_MAIN,
                 font=("Segoe UI", 10, "bold")).pack(pady=(12, 2), padx=14, anchor="w")
        tk.Frame(win, bg=ACCENT, height=1).pack(fill="x", padx=14, pady=(0, 8))

        def mk_section(text):
            f = tk.Frame(win, bg=BG_DARK)
            f.pack(fill="x", padx=14, pady=(2, 6))
            tk.Label(f, text=text, bg=BG_DARK, fg=TEXT_DIM,
                     font=("Segoe UI", 8)).pack(anchor="w")
            return f

        # Slider alpha colapsada
        r1 = mk_section("Transparencia — colapsada  (0 = invisible  ·  1 = sólida)")
        var_ac = tk.DoubleVar(value=ALPHA_COLLAPSED)
        tk.Scale(r1, variable=var_ac, from_=0.05, to=1.0, resolution=0.05,
                 orient="horizontal", bg=BG_DARK, fg=TEXT_MAIN,
                 troughcolor=BG_CARD, highlightthickness=0,
                 activebackground=ACCENT, length=250,
                 command=lambda _v: _live()).pack(fill="x")

        # Slider alpha expandida
        r2 = mk_section("Transparencia — expandida  (al pasar el mouse)")
        var_ae = tk.DoubleVar(value=ALPHA_EXPANDED)
        tk.Scale(r2, variable=var_ae, from_=0.05, to=1.0, resolution=0.05,
                 orient="horizontal", bg=BG_DARK, fg=TEXT_MAIN,
                 troughcolor=BG_CARD, highlightthickness=0,
                 activebackground=ACCENT, length=250,
                 command=lambda _v: _live()).pack(fill="x")

        # Color de acento
        r3 = mk_section("Color de acento")
        swatch = tk.Frame(r3, bg=ACCENT, width=32, height=22, cursor="hand2")
        swatch.pack(side="left", padx=(0, 8))
        swatch.pack_propagate(False)
        lbl_hex = tk.Label(r3, text=ACCENT, bg=BG_DARK, fg=TEXT_DIM, font=FONT_MONO)
        lbl_hex.pack(side="left", expand=True, anchor="w")
        btn_pick = tk.Label(r3, text="Elegir...", bg=BG_CARD, fg=TEXT_MAIN,
                            font=("Segoe UI", 9), cursor="hand2", pady=3, padx=10)
        btn_pick.pack(side="right")
        btn_pick.bind("<Enter>", lambda _: btn_pick.config(bg=BG_ACTIVE))
        btn_pick.bind("<Leave>", lambda _: btn_pick.config(bg=BG_CARD))

        def pick_color(_=None):
            global ACCENT
            res = cc.askcolor(color=ACCENT, parent=win, title="Color de acento")
            if res and res[1]:
                ACCENT = res[1].upper()
                swatch.config(bg=ACCENT)
                lbl_hex.config(text=ACCENT)
                _live()

        swatch.bind("<Button-1>", pick_color)
        btn_pick.bind("<Button-1>", pick_color)

        def _live():
            global ALPHA_COLLAPSED, ALPHA_EXPANDED
            ALPHA_COLLAPSED = round(var_ac.get(), 2)
            ALPHA_EXPANDED  = round(var_ae.get(), 2)
            self.root.wm_attributes(
                "-alpha", ALPHA_EXPANDED if self._expanded else ALPHA_COLLAPSED
            )
            self._apply_accent()

        # Botones
        tk.Frame(win, bg=BG_ACTIVE, height=1).pack(fill="x", padx=14, pady=(6, 0))
        bar = tk.Frame(win, bg=BG_DARK, pady=8)
        bar.pack(fill="x", padx=14)

        btn_save   = tk.Label(bar, text="Guardar", bg=ACCENT, fg=BG_DARK,
                              font=("Segoe UI", 9, "bold"), cursor="hand2", pady=4, padx=14)
        btn_cancel = tk.Label(bar, text="Cancelar", bg=BG_CARD, fg=TEXT_DIM,
                              font=("Segoe UI", 9), cursor="hand2", pady=4, padx=14)
        btn_save.pack(side="right", padx=(4, 0))
        btn_cancel.pack(side="right")

        def on_save(_=None):
            _live()
            save_settings()
            win.destroy()

        def on_cancel(_=None):
            global ALPHA_COLLAPSED, ALPHA_EXPANDED, ACCENT
            ALPHA_COLLAPSED = orig_alpha_c
            ALPHA_EXPANDED  = orig_alpha_e
            ACCENT          = orig_accent
            self.root.wm_attributes(
                "-alpha", ALPHA_EXPANDED if self._expanded else ALPHA_COLLAPSED
            )
            self._apply_accent()
            win.destroy()

        btn_save.bind("<Button-1>",   on_save)
        btn_cancel.bind("<Button-1>", on_cancel)
        win.protocol("WM_DELETE_WINDOW", on_cancel)

        win.update_idletasks()
        wx, wy = self.root.winfo_x(), self.root.winfo_y()
        ww = win.winfo_reqwidth()
        win.geometry(f"+{max(0, wx - ww - 6)}+{wy}")

    def _apply_accent(self):
        """Reconfigura los widgets estáticos que usan ACCENT."""
        if hasattr(self, "_accent_sep"):
            self._accent_sep.config(bg=ACCENT)
        if hasattr(self, "_task_accent_sep"):
            self._task_accent_sep.config(bg=ACCENT)

    # ── Acciones ──────────────────────────────────────────────────────────────

    def _start_rename(self, desk: int):
        row = self.desk_rows.get(desk)
        if not row or row.get("editing"):
            return
        row["editing"] = True

        lbl = row["lbl_name"]
        lbl.pack_forget()

        var   = tk.StringVar(value=_get_desk_name(desk))
        entry = tk.Entry(row["row_frame"], textvariable=var,
                         bg=BG_ACTIVE, fg=TEXT_MAIN, font=FONT_MONO,
                         relief="flat", insertbackground=ACCENT,
                         selectbackground=ACCENT, selectforeground=BG_DARK,
                         width=16)
        entry.pack(side="left")
        entry.select_range(0, "end")
        entry.focus_set()
        row["entry"] = entry

        def confirm(_event=None):
            if not row.get("editing"):
                return
            row["editing"] = False
            _set_desk_name(desk, var.get())
            entry.destroy()
            row.pop("entry", None)
            lbl.pack(side="left")

        entry.bind("<Return>",   confirm)
        entry.bind("<Escape>",   confirm)
        entry.bind("<FocusOut>", confirm)

    def _toggle_pause(self):
        with _lock:
            paused = _paused
        if paused:
            resume_timer()
        else:
            pause_timer()

    def _toggle_desk_pause(self, desk: int):
        with _lock:
            paused = desk in _paused_desks
        if paused:
            resume_desk(desk)
        else:
            pause_desk(desk)

    def _delete_desk(self, desk: int):
        """Elimina el escritorio virtual y renumera los datos."""
        global _desk_seconds, _desk_names, _desk_goals, _tasks
        try:
            count = self.dll.GetDesktopCount()
        except Exception:
            return
        if count <= 1:
            return  # no se puede eliminar el único escritorio
        fallback = desk - 1 if desk >= count - 1 else desk + 1
        try:
            ok = self.dll.RemoveDesktop(desk, fallback)
        except Exception:
            return
        if not ok:
            return

        # Renumerar: todos los escritorios > desk se desplazan -1
        def _shift(d_dict: dict) -> dict:
            out = {}
            for d, v in d_dict.items():
                if d < desk:
                    out[d] = v
                elif d > desk:
                    out[d - 1] = v
                # d == desk se descarta
            return out

        with _lock:
            new_s = _shift(_desk_seconds)
            _desk_seconds.clear()
            _desk_seconds.update(new_s)

        new_names = _shift(_desk_names)
        _desk_names.clear()
        _desk_names.update(new_names)
        save_names()

        new_goals = _shift(_desk_goals)
        _desk_goals.clear()
        _desk_goals.update(new_goals)
        save_goals()

        with _task_lock:
            new_tasks = _shift(_tasks)
            _tasks.clear()
            _tasks.update(new_tasks)
        save_tasks()

        # Forzar reconstrucción de las filas de escritorio
        for row_data in list(self.desk_rows.values()):
            row_data["outer"].destroy()
        self.desk_rows.clear()

    def _reset_desk(self, desk: int):
        global _session_start
        with _lock:
            _desk_seconds.pop(desk, None)
            if desk == _current_desk:
                _session_start = time.monotonic()
        save_history()

    def _move_to_desktop(self, desk: int):
        """Mueve la ventana al escritorio virtual indicado y la trae al frente."""
        try:
            self.dll.MoveWindowToDesktopNumber(self.root.winfo_id(), desk)
        except Exception:
            pass
        self.root.lift()
        self.root.wm_attributes("-topmost", True)

    def _check_visible(self):
        """Detecta via Win32 si Windows ocultó la ventana (tecla Windows / Start menu)
        y la restaura sin tocar la geometría."""
        try:
            hwnd = self.root.winfo_id()
            if not ctypes.windll.user32.IsWindowVisible(hwnd):
                SW_SHOWNA = 8  # muestra sin activar ni reposicionar
                ctypes.windll.user32.ShowWindow(hwnd, SW_SHOWNA)
                self.root.wm_attributes("-topmost", True)
        except Exception:
            pass
        if _running:
            self.root.after(250, self._check_visible)

    def _on_close(self):
        global _running
        _running = False
        save_history()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    global _current_desk, _session_start, _desk_seconds

    dll = load_dll()

    _current_desk  = max(0, dll.GetCurrentDesktopNumber())
    _session_start = time.monotonic()
    _desk_seconds  = load_today()    # continua desde donde se dejó hoy
    _desk_names.update(load_names())
    _desk_goals.update(load_goals())
    _tasks.update(load_tasks())
    load_settings()

    loaded = sum(1 for v in _desk_seconds.values() if v > 0)
    print(f"[DeskTimer] Iniciando en escritorio {_current_desk + 1}"
          f" | {loaded} escritorio(s) con historial cargado")

    threading.Thread(target=_autosave_loop,    daemon=True).start()
    threading.Thread(target=run_message_loop,  args=(dll,), daemon=True).start()
    threading.Thread(target=_idle_check_loop,  daemon=True).start()

    app = DeskTimerApp(dll)
    app.run()

    _running = False
    print("[DeskTimer] Cerrado.")


if __name__ == "__main__":
    main()
