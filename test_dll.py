"""
test_dll.py - Verifica que VirtualDesktopAccessor.dll funciona correctamente.

Pruebas:
  1. Carga del DLL
  2. GetCurrentDesktopNumber() retorna un entero valido
  3. GetDesktopCount() retorna cuantos escritorios hay
  4. El hook de notificaciones se puede registrar y recibe mensajes

Uso: python test_dll.py
     Luego cambia de escritorio virtual con Win+Ctrl+Flechas para ver los eventos.
     Presiona Ctrl+C para salir.
"""

import ctypes
import ctypes.wintypes as wt
import sys
import os
import time

# ── 1. Cargar el DLL ──────────────────────────────────────────────────────────

DLL_PATH = os.path.join(os.path.dirname(__file__), "VirtualDesktopAccessor.dll")

print(f"[TEST] Cargando DLL desde: {DLL_PATH}")
print(f"[TEST] Python bitness: {8 * ctypes.sizeof(ctypes.c_void_p)} bits\n")

try:
    dll = ctypes.CDLL(DLL_PATH)
    print("[OK]  DLL cargado correctamente")
except OSError as e:
    print(f"[FAIL] No se pudo cargar el DLL: {e}")
    print("       Verifica que el DLL sea del mismo bitness que Python (32 o 64 bit).")
    sys.exit(1)

# ── 2. Configurar firmas de funciones ─────────────────────────────────────────

# int GetCurrentDesktopNumber()
dll.GetCurrentDesktopNumber.restype  = ctypes.c_int
dll.GetCurrentDesktopNumber.argtypes = []

# int GetDesktopCount()
dll.GetDesktopCount.restype  = ctypes.c_int
dll.GetDesktopCount.argtypes = []

# void RegisterPostMessageHook(HWND hwnd, int message_offset, int object_id)
dll.RegisterPostMessageHook.restype  = None
dll.RegisterPostMessageHook.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int]

# void UnregisterPostMessageHook(HWND hwnd)
dll.UnregisterPostMessageHook.restype  = None
dll.UnregisterPostMessageHook.argtypes = [wt.HWND]

print("[OK]  Firmas de funciones configuradas")

# ── 3. Llamadas basicas ───────────────────────────────────────────────────────

current = dll.GetCurrentDesktopNumber()
count   = dll.GetDesktopCount()

print(f"\n[TEST] GetCurrentDesktopNumber() = {current}  (base 0)")
print(f"[TEST] GetDesktopCount()          = {count}")

if current < 0 or current >= 100:
    print("[WARN] Valor de escritorio fuera del rango esperado (0-99). El DLL puede no funcionar.")
else:
    print("[OK]  GetCurrentDesktopNumber retorna un valor razonable")

if count <= 0 or count > 100:
    print("[WARN] GetDesktopCount retorno un valor inesperado.")
else:
    print(f"[OK]  Tienes {count} escritorio(s) virtual(es)")

# ── 4. Prueba de hook con ventana oculta ─────────────────────────────────────

print("\n[TEST] Registrando hook de notificaciones...")
print("       Cambia de escritorio virtual (Win+Ctrl+Flecha) para ver los eventos.")
print("       Presiona Ctrl+C para terminar.\n")

# Constantes de mensajes Windows
WM_USER         = 0x0400
MESSAGE_OFFSET  = 20   # El DLL enviara WM_USER + 20 cuando cambie el escritorio
OBJECT_ID       = 0    # Identificador arbitrario; el DLL lo incluye en el mensaje

# Para recibir mensajes Windows necesitamos un HWND.
# Creamos una ventana oculta ("message-only window") con CreateWindowExW.
user32   = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Callback de ventana (WNDPROC)
# En Windows 64-bit, LRESULT/WPARAM/LPARAM son 64 bits; c_ssize_t es el equivalente portable.
LRESULT     = ctypes.c_ssize_t
WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

desktop_changes = []

user32.DefWindowProcW.restype  = LRESULT
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]

def wnd_proc(hwnd, msg, wparam, lparam):
    if msg == WM_USER + MESSAGE_OFFSET:
        prev_desktop = wparam   # escritorio anterior
        new_desktop  = lparam   # escritorio nuevo
        desktop_changes.append((prev_desktop, new_desktop))
        print(f"  >> Cambio detectado: escritorio {prev_desktop} -> escritorio {new_desktop}  "
              f"(total cambios: {len(desktop_changes)})")
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

wnd_proc_ptr = WNDPROCTYPE(wnd_proc)

# Registrar clase de ventana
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

CLASS_NAME = "DeskTimerTestClass"

wc = WNDCLASSEX()
wc.cbSize      = ctypes.sizeof(WNDCLASSEX)
wc.lpfnWndProc = wnd_proc_ptr
wc.hInstance   = kernel32.GetModuleHandleW(None)
wc.lpszClassName = CLASS_NAME

if not user32.RegisterClassExW(ctypes.byref(wc)):
    err = kernel32.GetLastError()
    # ERROR_CLASS_ALREADY_EXISTS (1410) es aceptable si se corre varias veces
    if err != 1410:
        print(f"[FAIL] RegisterClassExW fallo con error {err}")
        sys.exit(1)

# HWND_MESSAGE = -3  →  ventana solo-mensajes, sin representacion visual
HWND_MESSAGE = wt.HWND(-3)

hwnd = user32.CreateWindowExW(
    0, CLASS_NAME, "DeskTimerTest",
    0, 0, 0, 0, 0,
    HWND_MESSAGE, None,
    kernel32.GetModuleHandleW(None), None
)

if not hwnd:
    print(f"[FAIL] CreateWindowExW fallo con error {kernel32.GetLastError()}")
    sys.exit(1)

print(f"[OK]  Ventana oculta creada (HWND={hwnd})")

# Registrar hook
dll.RegisterPostMessageHook(hwnd, MESSAGE_OFFSET, OBJECT_ID)
print("[OK]  Hook registrado\n")

# ── 5. Loop de mensajes ───────────────────────────────────────────────────────

msg = wt.MSG()
start = time.time()

try:
    while True:
        # PeekMessage no bloquea; permite capturar KeyboardInterrupt
        if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE = 1
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        else:
            time.sleep(0.01)

        # Cada 5 segundos imprime estado actual
        if time.time() - start > 5:
            start = time.time()
            current_now = dll.GetCurrentDesktopNumber()
            print(f"  [status] Escritorio actual: {current_now}  |  Cambios detectados: {len(desktop_changes)}")

except KeyboardInterrupt:
    print("\n[TEST] Deteniendo...")

finally:
    dll.UnregisterPostMessageHook(hwnd)
    user32.DestroyWindow(hwnd)
    print(f"[OK]  Hook liberado. Total de cambios de escritorio capturados: {len(desktop_changes)}")
    if desktop_changes:
        print("[OK]  El DLL funciona correctamente para la app principal.")
    else:
        print("[INFO] No se detectaron cambios. El DLL cargo bien; intenta cambiar de escritorio la proxima vez.")
