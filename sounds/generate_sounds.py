"""
Genera archivos .wav de muestra para el Pomodoro.
Ejecutar una vez: python sounds/generate_sounds.py
"""
import math
import struct
import wave
import os

SAMPLE_RATE = 44100
OUT_DIR = os.path.dirname(__file__)


def _write_wav(filename: str, frames: bytes, channels: int = 1):
    path = os.path.join(OUT_DIR, filename)
    with wave.open(path, "w") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(frames)
    print(f"  {filename}")


def _sine(freq: float, duration: float, amp: float = 0.5,
          fade_ms: int = 30) -> bytes:
    """Onda sinusoidal con fade-in/out."""
    n = int(SAMPLE_RATE * duration)
    fade = int(SAMPLE_RATE * fade_ms / 1000)
    data = []
    for i in range(n):
        t = i / SAMPLE_RATE
        env = 1.0
        if i < fade:
            env = i / fade
        elif i > n - fade:
            env = (n - i) / fade
        sample = amp * env * math.sin(2 * math.pi * freq * t)
        data.append(int(sample * 32767))
    return struct.pack(f"<{n}h", *data)


def _mix(*tracks: bytes) -> bytes:
    """Mezcla varios tracks sumando muestras."""
    n = max(len(t) for t in tracks) // 2
    result = [0] * n
    for track in tracks:
        samples = struct.unpack(f"<{len(track)//2}h", track)
        for i, s in enumerate(samples):
            result[i] = max(-32768, min(32767, result[i] + s))
    return struct.pack(f"<{n}h", *result)


def _concat(*tracks: bytes) -> bytes:
    return b"".join(tracks)


def _silence(duration: float) -> bytes:
    n = int(SAMPLE_RATE * duration)
    return struct.pack(f"<{n}h", *([0] * n))


# ── Sonidos de ENFOQUE (inicio de sesión focus) ────────────────────────────

print("Generando sonidos de ENFOQUE...")

# 1. Campana suave (una nota)
_write_wav("focus_bell.wav", _sine(880, 0.6, amp=0.4))

# 2. Dos tonos ascendentes (ding-dong)
_write_wav("focus_rise.wav",
    _concat(_sine(660, 0.18, amp=0.45), _silence(0.05),
            _sine(880, 0.30, amp=0.40)))

# 3. Tres pulsos cortos (alerta suave)
_write_wav("focus_triple.wav",
    _concat(_sine(740, 0.10, amp=0.40), _silence(0.08),
            _sine(740, 0.10, amp=0.40), _silence(0.08),
            _sine(740, 0.10, amp=0.40)))

# 4. Acorde mayor (do-mi-sol) → energizante
do = _sine(523, 0.55, amp=0.25)
mi = _sine(659, 0.55, amp=0.22)
sol = _sine(784, 0.55, amp=0.20)
_write_wav("focus_chord.wav", _mix(do, mi, sol))

# 5. Subida tipo nivel / game
_write_wav("focus_level.wav",
    _concat(_sine(523, 0.10), _sine(659, 0.10),
            _sine(784, 0.10), _sine(1047, 0.25, amp=0.40)))

# ── Sonidos de DESCANSO (inicio de sesión break) ──────────────────────────

print("Generando sonidos de DESCANSO...")

# 6. Nota descendente suave (relax)
_write_wav("break_soft.wav",
    _concat(_sine(880, 0.20, amp=0.38), _silence(0.04),
            _sine(660, 0.40, amp=0.30)))

# 7. Dos tonos descendentes (dong-dim)
_write_wav("break_down.wav",
    _concat(_sine(740, 0.20, amp=0.42), _silence(0.06),
            _sine(523, 0.35, amp=0.35)))

# 8. Tono largo y suave (meditación)
_write_wav("break_long.wav", _sine(528, 1.2, amp=0.35, fade_ms=200))

# 9. Arpegio descendente (re-la-fa)
_write_wav("break_arpeggio.wav",
    _concat(_sine(698, 0.14), _silence(0.04),
            _sine(587, 0.14), _silence(0.04),
            _sine(523, 0.28, amp=0.35)))

# 10. Tono cálido (acorde menor → tranquilizador)
re  = _sine(587, 0.60, amp=0.22)
fa  = _sine(698, 0.60, amp=0.20)
la  = _sine(880, 0.60, amp=0.18)
_write_wav("break_warm.wav", _mix(re, fa, la))

print("\nListo. Escuchalos con cualquier reproductor o doble clic.")
