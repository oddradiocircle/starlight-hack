"""La guardia: el servidor corre solo mientras la Starlight está conectada.

    starlight guardia instalar   la deja lista: arranca sola cada vez que entras a Windows
    starlight guardia quitar     la quita y cierra el servidor que ella arrancó
    starlight guardia estado     si está instalada, si la Starlight está conectada y si el servidor responde
    starlight guardia            la guardia misma (la corre la tarea; no hace falta correrla a mano)

Cada 2 s mira si Windows ve la Starlight (la misma lista de puertos MIDI que usa el servidor):
- Cuando aparece, arranca `starlight serve`, escondido.
- Cuando lleva 30 s desconectada, cierra ese servidor. Un tirón del cable no lo cierra:
  el servidor se reconecta solo.
- Si el servidor se cae con la Starlight conectada, lo vuelve a arrancar. Si se cae otra vez
  antes de un minuto, espera el doble cada vez (hasta 5 min) para no insistir en un error.
- Si ya hay un servidor en el puerto (uno que arrancaste a mano), no arranca otro ni lo toca.

Por qué no es un servicio de Windows: los servicios corren en una sesión aparte, sin escritorio.
Desde ahí el piloto no podría escribir en tu terminal, traer Wave al frente ni mover la rueda.
Por eso es una tarea programada que corre en tu sesión al entrar a Windows. Y por qué no arranca
«al conectar»: Windows no anota cuándo conectas la Starlight (su registro de dispositivos solo
guarda instalaciones), así que no hay evento que sirva de disparador. Mirar la lista de puertos
cuesta casi nada.

Lo que pasa queda en ~/.starlight/guardia.log; lo del servidor, en ~/.starlight/servidor.log.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

from . import midi

CARPETA = Path.home() / ".starlight"
REGISTRO = CARPETA / "guardia.log"
TAREA = "Starlight"
MUTEX = "Local\\starlight-guardia"
_mutex = None   # se guarda para que el mutex viva lo que vive la guardia


# ----------------------------------------------------------------------------- piezas
def anotar(texto: str):
    """Una línea con fecha en guardia.log. Si pasa de 200 KB, se queda con las últimas 500."""
    try:
        CARPETA.mkdir(exist_ok=True)
        if REGISTRO.exists() and REGISTRO.stat().st_size > 200_000:
            lineas = REGISTRO.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
            REGISTRO.write_text("\n".join(lineas) + "\n", encoding="utf-8")
        with REGISTRO.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + texto + "\n")
    except OSError:
        pass


def conectada(texto: str = "Starlight") -> bool:
    """¿Windows ve la Starlight? Solo lista los puertos: no los abre."""
    try:
        entradas, _ = midi.puertos()
    except midi.MidiError:
        return False
    return any(texto.lower() in n.lower() for n in entradas)


def responde(puerto: int) -> bool:
    """¿Hay algo escuchando en ese puerto de este equipo?"""
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", puerto)) == 0


def _ultimas(archivo: Path, n: int = 12) -> list[str]:
    try:
        return archivo.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-n:]
    except OSError:
        return []


def _unica() -> bool:
    """Toma el mutex de la guardia. False si ya hay otra corriendo."""
    global _mutex
    if os.name != "nt":
        return True
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    _mutex = k32.CreateMutexW(None, False, MUTEX)
    return ctypes.get_last_error() != 183   # ERROR_ALREADY_EXISTS


def corriendo() -> bool:
    """¿Hay una guardia corriendo en esta sesión?"""
    if os.name != "nt":
        return False
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenMutexW.restype = ctypes.c_void_p
    h = k32.OpenMutexW(0x00100000, False, MUTEX)   # SYNCHRONIZE
    if h:
        k32.CloseHandle(ctypes.c_void_p(h))
    return bool(h)


def _trabajo():
    """Un «job» de Windows: si la guardia muere (al quitarla o al salir de Windows), el servidor muere con ella."""
    if os.name != "nt":
        return None
    import ctypes
    import ctypes.wintypes as wt

    class Basica(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

    class Extendida(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basica), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    trabajo = k32.CreateJobObjectW(None, None)
    info = Extendida()
    info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not trabajo or not k32.SetInformationJobObject(trabajo, 9, ctypes.byref(info), ctypes.sizeof(info)):
        anotar("aviso: no pude crear el job; si la guardia muere, el servidor quedaría corriendo")
        return None
    return lambda pid_handle: k32.AssignProcessToJobObject(trabajo, pid_handle)


def _arrancar(texto: str, puerto: int, meter_en_trabajo) -> subprocess.Popen:
    """Arranca `starlight serve` sin ventana, con su salida en ~/.starlight/servidor.log."""
    CARPETA.mkdir(exist_ok=True)
    exe = Path(sys.executable)
    consola = exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe
    if not consola.exists():
        consola = exe
    entorno = {**os.environ, "PYTHONUNBUFFERED": "1"}
    with open(CARPETA / "servidor.log", "w", encoding="utf-8") as salida, \
            open(CARPETA / "servidor.log.err", "w", encoding="utf-8") as errores:
        hijo = subprocess.Popen([str(consola), "-m", "starlight", "serve", "--puerto", str(puerto), "--aparato", texto],
                                stdin=subprocess.DEVNULL, stdout=salida, stderr=errores, cwd=str(Path.home()),
                                env=entorno, creationflags=0x08000000 if os.name == "nt" else 0)  # CREATE_NO_WINDOW
    if meter_en_trabajo and not meter_en_trabajo(int(hijo._handle)):
        anotar("aviso: no pude meter el servidor en el job")
    return hijo


def _detener(hijo: subprocess.Popen):
    hijo.terminate()
    try:
        hijo.wait(5)
    except subprocess.TimeoutExpired:
        hijo.kill()


# ----------------------------------------------------------------------------- la guardia
def vigilar(texto: str = "Starlight", puerto: int = 8765, cada: float = 2.0, gracia: float = 30.0,
            espera_max: float = 300.0):
    if not _unica():
        anotar("ya hay otra guardia corriendo; esta se cierra")
        return
    anotar(f"empieza la guardia (mira cada {cada:g} s; cierra el servidor tras {gracia:g} s sin la Starlight)")
    meter = _trabajo()
    hijo, arranco, ausente_desde = None, 0.0, None
    espera, no_antes = 0.0, 0.0
    antes, ocupado = None, False
    try:
        while True:
            ahora = time.monotonic()
            esta = conectada(texto)
            if esta != antes:
                anotar("la Starlight está conectada" if esta else "la Starlight no está conectada")
                antes = esta
            if hijo and hijo.poll() is not None:
                espera = min(max(espera * 2, 5.0), espera_max) if ahora - arranco < 60 else 5.0
                anotar(f"el servidor se cerró solo (código {hijo.returncode}); lo vuelvo a arrancar en {espera:g} s")
                for linea in _ultimas(CARPETA / "servidor.log.err"):
                    anotar("    " + linea)
                hijo, no_antes = None, ahora + espera
            if esta:
                ausente_desde = None
                if not hijo and ahora >= no_antes:
                    if responde(puerto):
                        if not ocupado:
                            anotar(f"ya hay un servidor en el puerto {puerto}; no arranco otro")
                            ocupado = True
                    else:
                        ocupado = False
                        hijo, arranco = _arrancar(texto, puerto, meter), ahora
                        anotar(f"arranqué el servidor (proceso {hijo.pid})")
            elif hijo:
                ausente_desde = ausente_desde if ausente_desde is not None else ahora
                if ahora - ausente_desde >= gracia:
                    anotar(f"la Starlight lleva {gracia:g} s desconectada: cierro el servidor")
                    _detener(hijo)
                    hijo, ausente_desde, espera, no_antes = None, None, 0.0, 0.0
            time.sleep(cada)
    finally:
        if hijo and hijo.poll() is None:
            _detener(hijo)
        anotar("la guardia termina")


# ----------------------------------------------------------------------------- instalar y quitar (Windows)
def _xml(puerto: int, texto: str) -> str:
    exe = Path(sys.executable)
    ventana = exe.with_name("pythonw.exe")
    if not ventana.exists():
        ventana = exe
    usuario = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
    argumentos = subprocess.list2cmdline(["-m", "starlight", "guardia", "--puerto", str(puerto), "--aparato", texto])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>starlight-hack: arranca el servidor de la Starlight solo mientras está conectada (starlight guardia).</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(usuario)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(usuario)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(ventana))}</Command>
      <Arguments>{escape(argumentos)}</Arguments>
      <WorkingDirectory>{escape(str(Path.home()))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, errors="replace")


def instalada() -> bool:
    return os.name == "nt" and _schtasks("/Query", "/TN", TAREA).returncode == 0


def instalar(puerto: int = 8765, texto: str = "Starlight") -> str:
    if os.name != "nt":
        return ("Por ahora «instalar» solo funciona en Windows. En macOS o Linux, haz que `starlight guardia` "
                "arranque al iniciar sesión.")
    archivo = Path(tempfile.gettempdir()) / "starlight-guardia.xml"
    archivo.write_text(_xml(puerto, texto), encoding="utf-16")
    try:
        r = _schtasks("/Create", "/TN", TAREA, "/XML", str(archivo), "/F")
    finally:
        archivo.unlink(missing_ok=True)
    if r.returncode != 0:
        return f"No pude crear la tarea: {(r.stderr or r.stdout).strip()}"
    anotar("instalada la tarea «Starlight» (arranca al entrar a Windows)")
    _schtasks("/Run", "/TN", TAREA)
    texto_final = ("Listo. La guardia arranca cada vez que entras a Windows y ya está corriendo.\n"
                   "Con la Starlight conectada, el servidor arranca solo; 30 s después de desconectarla, se cierra.")
    if responde(puerto):
        texto_final += ("\nYa hay un servidor corriendo en el puerto " + str(puerto) + ": la guardia lo deja quieto. "
                        "Si lo cierras, ella arranca el suyo.")
    return texto_final


def quitar() -> str:
    if os.name != "nt":
        return "No hay nada que quitar: «instalar» solo funciona en Windows."
    if not instalada():
        return "La guardia no estaba instalada."
    _schtasks("/End", "/TN", TAREA)          # al morir la guardia, su servidor muere con ella
    r = _schtasks("/Delete", "/TN", TAREA, "/F")
    if r.returncode != 0:
        return f"No pude quitar la tarea: {(r.stderr or r.stdout).strip()}"
    anotar("quitada la tarea «Starlight»")
    return "Listo. La guardia ya no arranca al entrar a Windows, y el servidor que ella arrancó se cerró."


def estado(puerto: int = 8765, texto: str = "Starlight") -> str:
    lineas = [
        "Guardia: " + ("instalada, arranca al entrar a Windows" if instalada() else "no instalada")
        + (" · corriendo" if corriendo() else " · no está corriendo"),
        "Starlight: " + ("conectada" if conectada(texto) else "no conectada"),
        "Servidor: " + (f"responde en http://127.0.0.1:{puerto}" if responde(puerto) else "no responde"),
    ]
    ultimas = _ultimas(REGISTRO, 6)
    if ultimas:
        lineas += ["", "Lo último que anotó (~/.starlight/guardia.log):", *["  " + x for x in ultimas]]
    return "\n".join(lineas)
