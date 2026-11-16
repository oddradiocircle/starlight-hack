"""Leer una variable de entorno de otro proceso tuyo en Windows (sin permisos de administrador).

Sirve para saber en qué terminal de Wave corre un proceso de Claude Code: Wave pone WAVETERM_BLOCKID en el
entorno de cada terminal, y los procesos que arrancan ahí lo heredan. Se lee del bloque de parámetros del
proceso (PEB → RTL_USER_PROCESS_PARAMETERS → Environment), solo lectura. Windows de 64 bits.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os


def variables(pid: int) -> dict[str, str] | None:
    """Todas las variables de entorno de un proceso, o None si no se puede (no existe, otro usuario…)."""
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    k32.OpenProcess.restype = wt.HANDLE
    k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                      ctypes.POINTER(ctypes.c_size_t)]
    h = k32.OpenProcess(0x0410, False, pid)  # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
    if not h:
        return None
    try:
        class Basica(ctypes.Structure):
            _fields_ = [("ExitStatus", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
                        ("AffinityMask", ctypes.c_void_p), ("BasePriority", ctypes.c_void_p),
                        ("UniqueProcessId", ctypes.c_void_p), ("InheritedFromUniqueProcessId", ctypes.c_void_p)]
        info = Basica()
        if ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(info), ctypes.sizeof(info), None) != 0:
            return None

        def leer(direccion: int, n: int) -> bytes | None:
            buf, leido = ctypes.create_string_buffer(n), ctypes.c_size_t()
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(direccion), buf, n, ctypes.byref(leido)):
                return None
            return buf.raw[:leido.value]

        def puntero(direccion: int) -> int | None:
            b = leer(direccion, 8)
            return int.from_bytes(b, "little") if b and len(b) == 8 else None

        parametros = puntero(info.PebBaseAddress + 0x20)            # PEB.ProcessParameters
        if not parametros:
            return None
        entorno = puntero(parametros + 0x80)                        # RTL_USER_PROCESS_PARAMETERS.Environment
        tam = puntero(parametros + 0x3F0)                           # .EnvironmentSize
        if not entorno or not tam or tam > 1 << 20:
            return None
        crudo = leer(entorno, tam)
        if not crudo:
            return None
        salida = {}
        for linea in crudo.decode("utf-16-le", "replace").split("\0"):
            if "=" in linea[1:]:
                k, v = linea.split("=", 1) if not linea.startswith("=") else linea[1:].split("=", 1)
                salida[k] = v
        return salida
    finally:
        k32.CloseHandle(h)


def variable(pid: int, nombre: str) -> str | None:
    return (variables(pid) or {}).get(nombre)
