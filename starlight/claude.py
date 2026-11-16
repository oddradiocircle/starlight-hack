"""Estado de Claude Code, una sesión por terminal.

Los hooks de Claude Code mandan cada evento (con su session_id) a POST /api/claude/hook. Aquí se
lleva el estado de cada sesión y se calcula el que se ve en la base: el más urgente de todos.

    te necesita (esperando) > error > trabajando > listo (terminó) > inactivo

Así, con tres o más Claude Code abiertos, la base avisa en cuanto cualquiera te necesita.
Los subagentes comparten la sesión de quien los lanzó: sus permisos también cuentan.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from . import wave

PRIORIDAD =("esperando", "error", "trabajando", "listo", "inactivo")
PUESTOS = 8  # los 8 pads: A1-A4 y B1-B4
OLVIDAR = 6 * 3600  # una sesión sin eventos en 6 horas se olvida (por si se cerró la terminal sin avisar)
MOTIVOS = {"permiso": "pide permiso", "pregunta": "te hizo una pregunta", "plan": "quiere que apruebes el plan"}

_CAMPO = r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"'


def _campo(texto: str, nombre: str):
    m = re.search(_CAMPO % nombre, texto)
    if not m:
        return None
    try:
        return json.loads('"' + m.group(1) + '"')
    except ValueError:
        return m.group(1)


def leer_hook(crudo: bytes) -> dict:
    """Saca del JSON del hook solo lo que hace falta. El hook manda como mucho los primeros 16 kB,
    así que el JSON puede venir cortado: entonces se buscan los campos uno por uno (van al principio).
    De una pregunta (AskUserQuestion) se guardan el texto y las opciones, para mostrarlas y hacer titilar
    tantos pads como opciones haya. Del resto del evento no se guarda nada."""
    texto = crudo.decode("utf-8", "replace")
    # agent_id y agent_type: el evento viene de un subagente (llega con el session_id de quien lo lanzó)
    # hija y por: de scripts/wave_hook.sh (sesión en segundo plano, y qué evento disparó el aviso del bloque)
    campos = ("session_id", "hook_event_name", "notification_type", "tool_name", "cwd", "source", "message", "fin",
              "bloque", "transcript_path", "agent_id", "agent_type", "hija", "por")
    try:
        d = json.loads(texto)
    except ValueError:
        return {k: v for k in campos if (v := _campo(texto, k)) is not None}
    ev = {k: d.get(k) for k in campos if isinstance(d.get(k), str)}
    entrada = d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}
    if ev.get("tool_name") == "AskUserQuestion" and isinstance(entrada.get("questions"), list):
        preguntas = []
        for q in entrada["questions"][:4]:
            if not isinstance(q, dict):
                continue
            etiquetas = [str(o.get("label", "")) for o in (q.get("options") or []) if isinstance(o, dict)][:4]
            # Claude marca la opción que recomienda: va primero y termina en «(Recommended)» o «(Recomendado)»
            recomendada = next((i for i, t in enumerate(etiquetas) if RECOMENDADA.search(t)), None)
            preguntas.append({"texto": str(q.get("question", ""))[:300], "titulo": str(q.get("header", ""))[:40],
                              "opciones": [t[:80] for t in etiquetas], "varias": bool(q.get("multiSelect")),
                              "recomendada": recomendada})
        ev["preguntas"] = preguntas
    return ev


RECOMENDADA = re.compile(r"\((recommended|recomendad[oa])\)\s*$", re.IGNORECASE)
CONTINUO = re.compile(r'"continuedInSessionId"\s*:\s*"([0-9a-fA-F-]{36})"')


REGISTRO_CLAUDE = Path.home() / ".claude" / "sessions"  # Claude Code: un <pid>.json por proceso vivo


def _creado(pid: int) -> int | None:
    """Cuándo arrancó un proceso de Windows (FILETIME), o None si no existe."""
    import ctypes
    import ctypes.wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    t = [wt.FILETIME() for _ in range(4)]
    ok = k32.GetProcessTimes(h, *[ctypes.byref(x) for x in t])
    k32.CloseHandle(h)
    return (t[0].dwHighDateTime << 32 | t[0].dwLowDateTime) if ok else None


def registro_vivo() -> list[dict] | None:
    """Los procesos que Claude Code tiene corriendo en este Windows, según su propio registro
    (~/.claude/sessions/<pid>.json). Un archivo cuenta solo si su proceso existe y arrancó cuando dice
    (procStart), por si quedó un archivo viejo o Windows reusó el número. None si no se puede saber."""
    if os.name != "nt":
        return None
    try:
        archivos = list(REGISTRO_CLAUDE.glob("*.json"))
    except OSError:
        return None
    if not archivos:
        return None  # sin registro (otra versión de Claude Code): no se puede saber
    vivos = []
    for f in archivos:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid, inicio = d.get("pid"), str(d.get("procStart") or "")
        if not isinstance(pid, int):
            continue
        real = _creado(pid)
        if real is None or (inicio and str(real) != inicio):
            continue
        vivos.append(d)
    return vivos


def sesiones_vivas(registro: list[dict] | None = None) -> set[str] | None:
    """Los session_id que Claude Code tiene corriendo en este Windows. None si no se puede saber."""
    registro = registro_vivo() if registro is None else registro
    if registro is None:
        return None
    return {d[k] for d in registro for k in ("sessionId", "jobId") if isinstance(d.get(k), str)}


def terminales(registro: list[dict]) -> dict[str, str]:
    """session_id (o su comienzo) -> bloque de Wave donde la ves. Solo las terminales interactivas dicen
    la verdad: su proceso corre en la terminal y tiene su WAVETERM_BLOCKID; una sesión de fondo lo hereda
    de donde arrancó el proceso de fondo. Si la terminal está conectada a una sesión de fondo
    (parkedJobId), esa sesión también se ve ahí."""
    from . import entorno
    salida = {}
    for d in registro:
        if d.get("kind") != "interactive":
            continue
        bloque = entorno.variable(d["pid"], "WAVETERM_BLOCKID")
        if not bloque:
            continue
        for k in ("sessionId", "parkedJobId"):
            if isinstance(d.get(k), str) and len(d[k]) >= 8:
                salida[d[k]] = bloque
    return salida


def es_de_windows(s: dict) -> bool:
    """¿La sesión corre en Windows? Se sabe por la ruta de su historial (las de WSL empiezan con /)."""
    return bool(re.match(r"^[A-Za-z]:[\\/]", s.get("historial") or ""))


def encendido_desde() -> float:
    """Cuándo arrancó el computador (epoch). Una sesión vista antes no puede seguir viva."""
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        return time.time() - k32.GetTickCount64() / 1000
    except (AttributeError, OSError):
        try:
            return time.time() - float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return 0.0


def continuo_en(ruta: str | None) -> str | None:
    """La sesión en la que «continuó» la de este historial, si Claude Code lo anotó al final. Solo lee
    los últimos 64 kB y solo busca esa marca. Un historial de WSL (ruta de Linux) no se puede leer: None."""
    if not ruta:
        return None
    try:
        with open(ruta, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            cola = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    hallados = CONTINUO.findall(cola)
    return hallados[-1] if hallados else None


def detalle(ev: dict, motivo: str | None) -> dict | None:
    """Qué pide la sesión que te necesita: tipo, cuántas opciones hay en pantalla (si se sabe) y cuál
    recomienda Claude. «varias» = más de una pregunta o selección múltiple: no basta un toque."""
    if motivo == "pregunta" and ev.get("preguntas"):
        p = ev["preguntas"]
        return {"tipo": "pregunta", "preguntas": p, "opciones": len(p[0]["opciones"]) or None,
                "recomendada": p[0].get("recomendada"), "varias": len(p) > 1 or bool(p[0]["varias"])}
    if motivo == "permiso":
        m = re.search(r"permission to use (.+)$", ev.get("message") or "")
        texto = f"Pide permiso para usar {m.group(1).strip()}" if m else "Pide permiso"
        # el diálogo de permisos de Claude Code: 1 sí, 2 sí y no volver a preguntar, 3 no
        return {"tipo": "permiso", "texto": texto, "opciones": 3}
    if motivo == "plan":
        # por confirmar: cuántas opciones muestra la aprobación del plan en cada versión de Claude Code
        return {"tipo": "plan", "texto": "Quiere que apruebes el plan", "opciones": 3}
    if motivo == "pregunta":  # un formulario (elicitation): no hay opciones que elegir desde el control
        return {"tipo": "formulario", "texto": (ev.get("message") or "Te hizo una pregunta")[:300], "opciones": None}
    return None


def traducir(ev: dict) -> tuple[str | None, str | None]:
    """Evento de Claude Code -> (estado, motivo). (None, None) si no cambia nada."""
    nombre, herramienta = ev.get("hook_event_name"), ev.get("tool_name")
    if nombre == "UserPromptSubmit":
        return "trabajando", None
    if nombre == "PreToolUse":
        if herramienta == "AskUserQuestion":
            return "esperando", "pregunta"
        if herramienta == "ExitPlanMode":
            return "esperando", "plan"
        return "trabajando", None
    if nombre == "PostToolUse":  # también llega después de que respondes un permiso o una pregunta
        return "trabajando", None
    if nombre == "Notification":
        tipo = ev.get("notification_type")
        if tipo == "permission_prompt":
            return "esperando", "permiso"
        if tipo == "elicitation_dialog":
            return "esperando", "pregunta"
        if tipo == "idle_prompt":  # Claude Code lleva un rato esperando tu siguiente mensaje
            return "inactivo", None
        return None, None
    if nombre == "Stop":
        return "listo", None
    if nombre == "StopFailure":
        return "error", None
    if nombre == "FinEspera":  # de scripts/vigilante.sh: respondiste o cancelaste (con Esc no hay hook)
        return ("inactivo" if ev.get("fin") == "interrumpido" else "trabajando"), None
    return None, None


class Sesiones:
    def __init__(self, al_cambiar, archivo_bloques: Path | None = None):
        self._s: dict[str, dict] = {}
        # session_id -> (bloque de Wave, cuándo se supo). Se guarda en disco para que un reinicio del
        # servidor no lo olvide: wave_hook.sh no lo repite en cada evento.
        self._archivo_bloques = archivo_bloques
        self._bloques: dict[str, list] = self._leer_bloques()
        self._lock = threading.Lock()
        self._al_cambiar = al_cambiar
        self._ultimo = None
        # las sesiones también se guardan en disco: un reinicio del servidor (o desconectar la Starlight
        # con la guardia) no las borra; si no, una consola trabajando se veía apagada hasta su siguiente evento
        self._archivo_sesiones = archivo_bloques.with_name("claude-sesiones.json") if archivo_bloques else None
        self._guardado = 0.0
        self._s = self._leer_sesiones()
        if archivo_bloques:  # el servidor de verdad (no una prueba): revisa cada 15 s cuáles siguen vivas
            threading.Thread(target=self._vigilar_vivas, daemon=True, name="claude-vivas").start()

    def _puesto_libre(self) -> int | None:
        usados = {s.get("puesto") for s in self._s.values()}
        return next((n for n in range(1, PUESTOS + 1) if n not in usados), None)

    def hook(self, crudo: bytes, orden: str | None = None) -> dict:
        ev = leer_hook(crudo)
        sid = ev.get("session_id")
        if not sid:
            return {"aplicado": False, "motivo": "El evento no trae session_id."}
        try:
            n = int(orden) if orden else time.time_ns()
        except ValueError:
            n = time.time_ns()
        nombre = ev.get("hook_event_name")
        if nombre == "Bloque" and ev.get("hija") == "1":
            self._bloque_de_hija(sid, ev)
        with self._lock:
            s = self._s.get(sid)
            nuevo_bloque = False
            if ev.get("bloque"):  # de scripts/wave_hook.sh: el bloque de Wave donde corre la sesión
                nuevo_bloque = (self._bloques.get(sid) or [None])[0] != ev["bloque"]
                self._bloques[sid] = [ev["bloque"], time.time()]
                if s:
                    s["bloque"] = ev["bloque"]
        if nuevo_bloque:
            self._guardar_bloques()
        with self._lock:
            s = self._s.get(sid)
            if nombre == "Bloque":
                if s and nuevo_bloque:
                    self._ultimo = None  # que el tablero y el piloto se enteren
                    threading.Thread(target=self._avisar, daemon=True).start()
                return {"aplicado": bool(s)}
            if s and n < s["orden"]:
                return {"aplicado": False, "motivo": "Llegó tarde: ya hay un evento más nuevo."}
            # agent_id: un subagente dentro de esta sesión; su trabajo es trabajo de la sesión (la consola está
            # ocupada). agent_type sin agent_id: la sesión entera es un agente aparte (--agent): no ocupa pad.
            de_subagente = bool(ev.get("agent_id"))
            sesion_agente = bool(ev.get("agent_type")) and not de_subagente
            if sesion_agente:
                if nombre == "SessionEnd":
                    self._s.pop(sid, None)
                return {"aplicado": False, "motivo": "Es un agente aparte: no ocupa pad."}
            creada = False
            if nombre == "SessionEnd":
                if not de_subagente:  # que termine un subagente no cierra su sesión
                    self._s.pop(sid, None)
            elif nombre == "SessionStart":
                if de_subagente:
                    return {"aplicado": False, "motivo": "Empezó un subagente."}
                if not s:
                    creada = True
                    self._s[sid] = self._nueva(ev, "listo", None, n)
                    self._s[sid]["puesto"] = self._puesto_libre()
                    if sid in self._bloques:
                        self._s[sid]["bloque"] = self._bloques[sid][0]
                else:
                    s["orden"], s["ts"] = n, time.time()
            else:
                estado, motivo = traducir(ev)
                if estado is None:
                    return {"aplicado": False}
                if de_subagente and estado not in ("trabajando", "esperando"):
                    return {"aplicado": False, "motivo": "Es de un subagente."}
                if de_subagente and s and s["estado"] == "esperando" and estado == "trabajando":
                    # mientras la sesión te espera, que un subagente siga trabajando no tapa la espera
                    return {"aplicado": False, "motivo": "La sesión te espera."}
                esperaba = bool(s) and s["estado"] == "esperando"
                if nombre == "FinEspera" and not esperaba:  # ya llegó otro evento que cerró la espera
                    return {"aplicado": False}
                if motivo == "permiso" and esperaba and s["motivo"] in ("pregunta", "plan"):
                    # Claude Code manda también un aviso de permiso unos segundos después de una
                    # pregunta o un plan: no debe tapar la pregunta (ni sus opciones)
                    s["orden"], s["ts"] = n, time.time()
                    return {"aplicado": False}
                if not s:
                    s = self._s[sid] = self._nueva(ev, estado, motivo, n)
                    s["puesto"] = self._puesto_libre()
                    if sid in self._bloques:
                        s["bloque"] = self._bloques[sid][0]
                    antes, creada = None, True
                else:
                    antes = s["estado"]
                if ev.get("transcript_path"):
                    s["historial"] = ev["transcript_path"]
                if estado == "esperando" and antes != "esperando":
                    s["esperando_desde"] = time.time()
                if estado == "listo" and antes != "listo":
                    s["visto"] = False  # terminó: hasta que vayas a verla
                s.update(estado=estado, motivo=motivo, orden=n, ts=time.time(),
                         detalle=detalle(ev, motivo) if estado == "esperando" else None)
                if ev.get("cwd"):
                    s["proyecto"] = Path(ev["cwd"]).name or ev["cwd"]
        self._avisar()
        if creada:
            # ¿alguna sesión conocida «continuó» en esta? Se mira ya y otra vez en 5 s, por si Claude Code
            # escribe esa marca en el historial viejo un poco después de que la nueva avisa
            self._heredar(sid)
            threading.Timer(5, self._heredar, (sid,)).start()
        return {"aplicado": True}

    def _bloque_de_hija(self, sid: str, ev: dict):
        """Una sesión en segundo plano hereda WAVETERM_BLOCKID de la terminal que arrancó el proceso de fondo
        de Claude Code, no de la terminal donde la ves. Cuando le escribes, la estás viendo en la terminal que
        tiene el foco en Wave: esa manda. Lo heredado solo sirve si no se sabe nada mejor."""
        foco = None
        if ev.get("por") == "UserPromptSubmit":
            try:
                foco = wave.enfocado()
            except Exception:
                foco = None
        with self._lock:
            conocido = (self._bloques.get(sid) or [None])[0] or (self._s.get(sid) or {}).get("bloque")
        if foco:
            ev["bloque"] = foco
        elif conocido:
            ev.pop("bloque", None)

    def _heredar(self, nuevo: str):
        """Cuando Claude Code pasa una sesión a segundo plano (o la retoma), sigue en una sesión nueva y
        el historial viejo termina en «continued-in». La nueva se queda con el pad y la terminal de la
        vieja, y la vieja desaparece: si no, quedaría un pad prendido de una sesión que ya no existe."""
        with self._lock:
            candidatas = [(k, s.get("historial")) for k, s in self._s.items() if k != nuevo and s.get("historial")]
        viejas = [k for k, ruta in candidatas if continuo_en(ruta) == nuevo]
        if not viejas:
            return
        with self._lock:
            n = self._s.get(nuevo)
            if not n:
                return
            for k in viejas:
                v = self._s.pop(k, None) or {}
                if v.get("puesto") and (not n.get("puesto") or v["puesto"] < n["puesto"]):
                    n["puesto"] = v["puesto"]
                if v.get("bloque") and not n.get("bloque"):
                    n["bloque"] = v["bloque"]
            self._ultimo = None
        self._avisar()

    def _leer_sesiones(self) -> dict:
        """Las sesiones de antes del reinicio. Se descartan las de hace más de 6 horas, las vistas antes de
        encender el computador, las que «continuaron» en otra y las de Windows que Claude Code ya no tiene
        corriendo (su registro de procesos). A una de WSL no se le puede preguntar: si figuraba trabajando o
        esperándote y su historial no cambia hace 10 minutos, queda inactiva (su pad, apagado)."""
        try:
            datos = json.loads(self._archivo_sesiones.read_text(encoding="utf-8"))
        except (AttributeError, OSError, ValueError):
            return {}
        ahora, salida = time.time(), {}
        encendido, vivas = encendido_desde(), sesiones_vivas()
        for sid, s in datos.items() if isinstance(datos, dict) else []:
            if not isinstance(s, dict) or not isinstance(s.get("ts"), (int, float)) or ahora - s["ts"] > OLVIDAR:
                continue
            if s["ts"] < encendido or s.get("estado") not in PRIORIDAD or continuo_en(s.get("historial")):
                continue
            if vivas is not None and es_de_windows(s) and sid not in vivas:
                continue
            if s["estado"] in ("trabajando", "esperando") and s.get("historial") and (vivas is None or not es_de_windows(s)):
                try:
                    quieto = ahora - os.path.getmtime(s["historial"]) > 600
                except OSError:
                    quieto = False  # un historial de WSL no se puede mirar: se deja como estaba
                if quieto:
                    s.update(estado="inactivo", motivo=None, detalle=None)
            salida[sid] = s
        return salida

    def _vigilar_vivas(self, cada: float = 15.0, gracia: float = 30.0):
        """Con el registro de Claude Code: quita las sesiones de Windows que ya no corren (una consola cerrada
        de golpe, o con el servidor apagado) y le pone a cada sesión la terminal donde de verdad la ves.
        Las de WSL no se pueden revisar así."""
        while True:
            try:
                self._revisar_registro(gracia)
            except Exception:  # nunca tumbar el hilo
                pass
            time.sleep(cada)

    def _revisar_registro(self, gracia: float = 30.0):
        registro = registro_vivo()
        if registro is None:
            return
        vivas, donde = sesiones_vivas(registro), terminales(registro)
        ahora, cambio, bloques = time.time(), False, False
        with self._lock:
            for k in [k for k, s in self._s.items() if es_de_windows(s) and k not in vivas and ahora - s["ts"] > gracia]:
                del self._s[k]
                cambio = True
            for k, s in self._s.items():
                b = next((b for clave, b in donde.items() if k.startswith(clave)), None)
                if b and s.get("bloque") != b:
                    s["bloque"], self._bloques[k], cambio, bloques = b, [b, ahora], True, True
        if bloques:
            self._guardar_bloques()
        if cambio:
            self._ultimo = None
            self._avisar()

    def _guardar_sesiones(self, forzar: bool = False):
        """Como mucho cada 2 s, salvo que algo visible haya cambiado."""
        if not self._archivo_sesiones or (not forzar and time.time() - self._guardado < 2):
            return
        self._guardado = time.time()
        try:
            with self._lock:
                datos = json.dumps(self._s)
            self._archivo_sesiones.write_text(datos, encoding="utf-8")
        except (OSError, TypeError, ValueError):
            pass

    def _leer_bloques(self) -> dict:
        try:
            datos = json.loads(self._archivo_bloques.read_text(encoding="utf-8"))
        except (AttributeError, OSError, ValueError):
            return {}
        viejo = time.time() - 7 * 24 * 3600  # una sesión de hace más de una semana ya no existe
        return {k: v for k, v in datos.items() if isinstance(v, list) and len(v) == 2 and v[1] > viejo}

    def _guardar_bloques(self):
        if not self._archivo_bloques:
            return
        try:
            with self._lock:
                datos = json.dumps(self._bloques)
            self._archivo_bloques.parent.mkdir(parents=True, exist_ok=True)
            self._archivo_bloques.write_text(datos, encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------- para el control (la vista de sesiones)
    def sesion(self, sid: str | None) -> dict | None:
        """Copia de una sesión (con su id completo), o None."""
        with self._lock:
            s = self._s.get(sid) if sid else None
            return {**s, "sid": sid} if s else None

    def por_bloque(self, bloque: str | None) -> str | None:
        """La sesión que corre en ese bloque de Wave, o None. Si hay varias (una terminal donde ves varias
        sesiones en segundo plano), la que tuvo actividad más reciente."""
        if not bloque:
            return None
        with self._lock:
            hay = [(s["ts"], k) for k, s in self._s.items() if s.get("bloque") == bloque]
        return max(hay)[1] if hay else None

    def por_puesto(self, puesto: int) -> str | None:
        with self._lock:
            return next((k for k, s in self._s.items() if s.get("puesto") == puesto), None)

    def la_que_espera(self, excepto: str | None = None) -> str | None:
        """La sesión que más lleva esperándote."""
        with self._lock:
            esperan = [(s.get("esperando_desde", s["ts"]), k) for k, s in self._s.items()
                       if s["estado"] == "esperando" and k != excepto]
        return min(esperan)[1] if esperan else None

    def terminada_sin_ver(self) -> str | None:
        """La última sesión que terminó (es tu turno) y no has ido a ver."""
        with self._lock:
            listas = [(s["ts"], k) for k, s in self._s.items()
                      if s["estado"] in ("listo", "inactivo") and s.get("visto") is False]
        return max(listas)[1] if listas else None

    def sin_ver(self) -> list[tuple[str, str]]:
        """(sesión, bloque de Wave) de las que terminaron, no has visto y se sabe dónde corren."""
        with self._lock:
            return [(k, s["bloque"]) for k, s in self._s.items()
                    if s["estado"] in ("listo", "inactivo") and s.get("visto") is False and s.get("bloque")]

    def marcar_vista(self, sid: str):
        with self._lock:
            s = self._s.get(sid)
            if not s or s.get("visto") is not False:
                return
            s["visto"] = True
        self._avisar()

    def fijar(self, estado: str, sesion: str = "manual"):
        """Para `starlight claude <estado>` o la página: una sesión «a mano»."""
        if estado not in PRIORIDAD:
            raise ValueError(f"Estado desconocido: {estado}. Usa {', '.join(PRIORIDAD)}.")
        with self._lock:
            puesto = (self._s.get(sesion) or {}).get("puesto") or self._puesto_libre()
            self._s[sesion] = self._nueva({"cwd": ""}, estado, None, time.time_ns())
            self._s[sesion].update(proyecto="a mano", puesto=puesto)
        self._avisar()

    def olvidar(self):
        with self._lock:
            self._s.clear()
        self._avisar()

    @staticmethod
    def _nueva(ev, estado, motivo, n):
        cwd = ev.get("cwd") or ""
        return {"estado": estado, "motivo": motivo, "orden": n, "ts": time.time(), "desde": time.time(),
                "proyecto": Path(cwd).name if cwd else "Claude Code"}

    def _limpiar(self):
        viejo = time.time() - OLVIDAR
        for k in [k for k, s in self._s.items() if s["ts"] < viejo]:
            del self._s[k]

    def resumen(self) -> dict:
        """Estado global (el más urgente) y la lista de sesiones, la más urgente primero."""
        with self._lock:
            self._limpiar()
            lista = sorted(self._s.items(), key=lambda kv: (PRIORIDAD.index(kv[1]["estado"]), -kv[1]["ts"]))
            ahora = time.time()
            sesiones = [{"id": k[:8], "proyecto": s["proyecto"], "estado": s["estado"],
                         "motivo": MOTIVOS.get(s["motivo"]) if s["motivo"] else None,
                         "detalle": s.get("detalle"), "puesto": s.get("puesto"),
                         "visto": s.get("visto", True), "en_wave": bool(s.get("bloque")),
                         "hace": round(ahora - s["ts"])} for k, s in lista]
        estado = sesiones[0]["estado"] if sesiones else None
        cuantas = sum(1 for s in sesiones if s["estado"] == estado) if estado else 0
        trabajando = sum(1 for s in sesiones if s["estado"] == "trabajando")
        # cuántas opciones tiene en pantalla la sesión que te necesita (para hacer titilar esos pads)
        opciones = ((sesiones[0].get("detalle") or {}).get("opciones") if estado == "esperando" else None)
        return {"estado": estado, "cuantas": cuantas, "trabajando": trabajando, "opciones": opciones,
                "sesiones": sesiones}

    def _avisar(self):
        r = self.resumen()
        clave = (r["estado"], r["opciones"], r["trabajando"],
                 tuple((s["id"], s["estado"], s["motivo"], s["puesto"], s["visto"], s["en_wave"], str(s["detalle"]))
                       for s in r["sesiones"]))
        if clave == self._ultimo:
            self._guardar_sesiones()
            return
        self._ultimo = clave
        self._guardar_sesiones(forzar=True)
        try:
            self._al_cambiar(r)
        except Exception:  # nunca romper el hook
            pass
