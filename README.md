# DeskTimer

Cronometro flotante always-on-top para **escritorios virtuales de Windows**.
Registra cuanto tiempo pasas en cada escritorio virtual, muestra el historial por dia y permite asignar metas de tiempo.

---

## Capturas

> Widget colapsado (pastilla semitransparente) y expandido al hacer hover.

---

## Requisitos

| Requisito | Version minima |
|-----------|---------------|
| Windows   | 10 / 11       |
| Python    | 3.10+         |
| Modulos   | Solo libreria estandar (`tkinter`, `ctypes`, `json`, `threading`) |

No necesitas instalar ninguna dependencia externa. Todo esta incluido en el repositorio.

---

## Instalacion rapida

### 1. Clona o descarga el repositorio

```
git clone https://github.com/tu-usuario/DeskTimer.git
cd DeskTimer
```

O descarga el ZIP desde GitHub y extrae la carpeta.

### 2. Verifica que tienes Python 3.10+

```
python --version
```

Si no tienes Python, descargalo desde [python.org](https://www.python.org/downloads/).
Durante la instalacion marca la opcion **"Add Python to PATH"**.

### 3. Ejecuta DeskTimer

```
python desktop_timer.py
```

Aparecera una pequena pastilla semitransparente en la esquina superior derecha de tu pantalla.
**No necesitas configurar ninguna ruta** — el programa detecta automaticamente los escritorios virtuales de Windows.

---

## Crear acceso directo en el Escritorio (opcional)

Para iniciar DeskTimer con doble clic sin abrir la consola, ejecuta una sola vez:

```
python create_shortcut.py
```

Esto crea un acceso directo `DeskTimer.lnk` en tu Escritorio que usa `pythonw.exe` (sin ventana de consola).
Funciona aunque tu Escritorio este sincronizado con OneDrive.

---

## Uso

### Navegacion basica

| Accion | Resultado |
|--------|-----------|
| Pasar el mouse por encima | Expande el panel con historial y controles |
| Retirar el mouse | Colapsa de vuelta a la pastilla |
| Clic y arrastrar | Mueve el widget a cualquier posicion de la pantalla |
| Soltar cerca de un borde | El widget se adapta al borde (top/bottom expande vertical, left/right expande lateral) |

### Panel expandido

- **Escritorio actual** — nombre y tiempo acumulado en la sesion actual
- **Historial del dia** — tiempo por escritorio con barra de progreso si tiene meta asignada
- **Flechas de fecha** — navega entre dias anteriores
- **Boton pausa** — pausa/reanuda el conteo del escritorio actual
- **Boton pin** — bloquea el panel expandido para que no colapse al mover el mouse
- **Boton ajustes** — abre la ventana de configuracion (transparencia, color de acento)

### Asignar nombres a los escritorios

1. Haz clic derecho sobre el nombre de cualquier escritorio en el historial
2. Escribe el nombre que quieres asignar
3. Se guarda automaticamente en `desktop_names.json`

### Asignar metas diarias

1. Haz clic derecho sobre el tiempo de un escritorio en el historial
2. Escribe la meta en horas (por ejemplo: `2` para 2 horas)
3. Aparecera una barra de progreso de 3px bajo el nombre del escritorio

### Pausa automatica por inactividad

Si no hay movimiento de mouse ni teclado durante **3 minutos y 20 segundos**, el timer se pausa solo.
Se reanuda automaticamente al detectar actividad nuevamente.

---

## Archivos generados

El programa crea estos archivos junto al script la primera vez que los necesita:

| Archivo | Contenido |
|---------|-----------|
| `desktop_history.json` | Historial de tiempo por fecha y escritorio |
| `desktop_names.json`   | Nombres personalizados para cada escritorio |
| `desktop_goals.json`   | Metas diarias por escritorio (en segundos) |
| `desktop_settings.json`| Preferencias de transparencia y color |

Estos archivos son **tuyos** — no se sincronizan con GitHub (estan en `.gitignore`).

---

## Estructura del proyecto

```
DeskTimer/
  desktop_timer.py          # Aplicacion principal
  create_shortcut.py        # Crea acceso directo en el Escritorio
  VirtualDesktopAccessor.dll  # DLL que se engancha al sistema de escritorios de Windows
  desktimer.ico             # Icono del acceso directo
  README.md
  .gitignore
```

---

## Como funciona internamente

- **Thread principal**: loop de mensajes de Windows (`PeekMessageW`) recibe los eventos de cambio de escritorio desde el DLL via `RegisterPostMessageHook`.
- **Thread tkinter**: interfaz flotante always-on-top con `overrideredirect(True)`.
- **Thread de guardado**: persiste el historial en JSON cada 30 segundos.
- **Thread de inactividad**: detecta ausencia de input del usuario para auto-pausar.

El DLL incluido (`VirtualDesktopAccessor.dll`) es de codigo abierto: [Ciantic/VirtualDesktopAccessor](https://github.com/Ciantic/VirtualDesktopAccessor).

---

## Preguntas frecuentes

**¿Necesito configurar alguna ruta?**
No. Todas las rutas se calculan automaticamente desde la ubicacion del script. Solo necesitas tener todos los archivos en la misma carpeta.

**¿Funciona con Python 32-bit?**
El DLL incluido es de 64 bits. Necesitas Python 64-bit (la version por defecto en python.org).
Para verificar: `python -c "import struct; print(struct.calcsize('P') * 8)"` — debe mostrar `64`.

**¿Por que aparece el widget en la esquina superior derecha al iniciar?**
Es la posicion por defecto. Puedes arrastrarlo a donde quieras y quedara en esa posicion hasta que cierres el programa.

**¿Como cierro DeskTimer?**
Haz hover para expandir el panel. En la barra inferior encontraras el boton de cerrar (X) a la derecha. Alternativamente, cierra el proceso desde el Administrador de Tareas.

---

## Licencia

MIT
