"""
create_shortcut.py - Crea un acceso directo en el Escritorio para DeskTimer.

Corre este script UNA SOLA VEZ:
    python create_shortcut.py

Despues puedes iniciar DeskTimer con doble clic desde el Escritorio.
No abre ventana de consola (usa pythonw.exe).
"""

import os
import subprocess
import sys
from pathlib import Path


def find_desktop() -> Path:
    """
    Encuentra el Escritorio real aunque este en OneDrive
    (comun en Windows 11 con sincronizacion activa).
    """
    # Primero intentar la ruta estandar de Windows via shell
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[Environment]::GetFolderPath('Desktop')"],
            capture_output=True, text=True, timeout=5
        )
        path = result.stdout.strip()
        if path and Path(path).exists():
            return Path(path)
    except Exception:
        pass

    # Fallback a la ruta clasica
    return Path.home() / "Desktop"


def find_pythonw() -> str:
    """Devuelve la ruta a pythonw.exe (sin ventana de consola)."""
    pythonw = Path(sys.executable).parent / "pythonw.exe"
    if pythonw.exists():
        return str(pythonw)
    # Si no existe (entornos raros), usar python.exe
    return sys.executable


def create_icon() -> str:
    """
    Genera un icono .ico simple (reloj de arena en morado) y lo guarda
    junto al script. Retorna la ruta al .ico o '' si falla.
    """
    ico_path = Path(__file__).parent / "desktimer.ico"
    if ico_path.exists():
        return str(ico_path)

    # ICO minimalista 16x16 generado con bytes raw.
    # Es un cuadrado solido con el color acento (#cba6f7 → BGR: f7, a6, cb).
    # Formato: ICO header + ICONDIRENTRY + BMP (BITMAPINFOHEADER + pixels).
    import struct

    W, H = 16, 16
    BG  = (0x1e, 0x1e, 0x2e, 0xff)   # fondo oscuro  (BGRA)
    FG  = (0xf7, 0xa6, 0xcb, 0xff)   # morado claro  (BGRA)

    # Dibujar una "D" simplificada en la cuadricula 16x16
    pixels = [BG] * (W * H)

    def px(x, y, c=FG):
        if 0 <= x < W and 0 <= y < H:
            pixels[y * W + x] = c

    # Borde exterior redondeado
    for y in range(2, 14):
        px(2, y); px(3, y) if y in (0, 15) else None
    for x in range(3, 10):
        px(x, 2); px(x, 13)
    for y in range(3, 13):
        px(2, y)
    # Arco derecho
    for y, x in [(3,10),(4,11),(5,12),(6,12),(7,12),(8,12),(9,11),(10,10)]:
        px(x, y)
    # Relleno de la D
    for y in range(3, 13):
        for x in range(3, 10):
            px(x, y)

    # Serializar como BMP de 32bpp (BGRA)
    row_bytes = W * 4
    bmp_size  = 40 + row_bytes * H * 2   # header + XOR mask + AND mask
    ico_size  = 6 + 16 + bmp_size        # ICO header + entry + BMP data

    ico  = struct.pack("<HHH", 0, 1, 1)   # ICO header: reserved, type=1, count=1
    ico += struct.pack("<BBBBHHII",        # ICONDIRENTRY
        W, H, 0, 0, 1, 32, bmp_size, 6 + 16)

    # BITMAPINFOHEADER (altura doble para XOR+AND masks)
    ico += struct.pack("<IiiHHIIiiII",
        40, W, H * 2, 1, 32, 0, row_bytes * H, 0, 0, 0, 0)

    # XOR mask (pixels en orden ascendente de fila, BMP va de abajo a arriba)
    for y in range(H - 1, -1, -1):
        for x in range(W):
            ico += bytes(pixels[y * W + x])

    # AND mask (todo 0 = opaco), padding a multiplo de 4 bytes por fila
    and_row = (W + 31) // 32 * 4
    ico += b"\x00" * (and_row * H)

    try:
        ico_path.write_bytes(ico)
        return str(ico_path)
    except Exception:
        return ""


def main():
    script_path = Path(__file__).parent / "desktop_timer.py"
    if not script_path.exists():
        print(f"[ERROR] No se encontro desktop_timer.py en:\n  {script_path.parent}")
        sys.exit(1)

    desktop   = find_desktop()
    pythonw   = find_pythonw()
    icon_path = create_icon()
    shortcut  = desktop / "DeskTimer.lnk"

    icon_line = (
        f"$Shortcut.IconLocation = '{icon_path},0'"
        if icon_path else
        f"$Shortcut.IconLocation = '{pythonw},0'"
    )

    # PowerShell crea el .lnk usando WScript.Shell (disponible en cualquier Windows)
    ps = f"""
$WshShell  = New-Object -ComObject WScript.Shell
$Shortcut  = $WshShell.CreateShortcut('{shortcut}')
$Shortcut.TargetPath       = '{pythonw}'
$Shortcut.Arguments        = '"{script_path}"'
$Shortcut.WorkingDirectory = '{script_path.parent}'
$Shortcut.Description      = 'DeskTimer - Cronometro de escritorios virtuales'
{icon_line}
$Shortcut.Save()
"""

    print(f"Creando acceso directo...")
    print(f"  Ejecutable : {pythonw}")
    print(f"  Script     : {script_path}")
    print(f"  Escritorio : {desktop}")

    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True
    )

    if result.returncode != 0 or result.stderr.strip():
        print(f"\n[ERROR] PowerShell fallo:\n{result.stderr}")
        sys.exit(1)

    if shortcut.exists():
        print(f"\n[OK] Acceso directo creado: {shortcut}")
        print("     Ahora puedes iniciar DeskTimer con doble clic desde el Escritorio.")
    else:
        print("\n[ERROR] El archivo .lnk no se creo. Revisa los permisos del Escritorio.")
        sys.exit(1)


if __name__ == "__main__":
    main()
