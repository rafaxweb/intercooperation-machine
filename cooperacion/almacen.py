"""Almacén SQLite del tablón, fuera de la wiki y de los agentes.

Modo WAL, ``busy_timeout`` y claves foráneas activas en cada conexión. Cada
operación abre una conexión corta y usa ``BEGIN IMMEDIATE`` para serializar
escrituras entre procesos. La base no se expone por MCP: solo se llega a ella
a través de las operaciones del tablón.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .contrato import VERSION_ESQUEMA, ErrorCooperacion

BUSY_TIMEOUT_MS = 5000

SEPARADOR_PERFIL = "\x1f"
CADUCIDAD_POR_DEFECTO_S = 24 * 3600.0


def perfil_para_v2(comunidad: str, perfil: str) -> str:
    """Clave interna de perfil para v2, invisible al lector 0.1.0.

    El código 0.1.0 busca por ``(perfil, operacion, clave)`` sin filtrar
    comunidad ni caducidad. Guardar el perfil con la comunidad delante hace
    que ese lector no pueda leer filas v2 (ni vencidas ni de otra comunidad);
    las filas v1 escritas por 0.1.0 se conservan sin codificar y se normalizan
    al volver a arrancar 0.2.0.
    """
    return f"{comunidad}{SEPARADOR_PERFIL}{perfil}"


def _perfil_es_v2(perfil: object) -> bool:
    return isinstance(perfil, str) and SEPARADOR_PERFIL in perfil


TABLA_CLAVES_REINTENTO = """
CREATE TABLE IF NOT EXISTS claves_reintento (
    comunidad TEXT NOT NULL DEFAULT '',
    perfil TEXT NOT NULL,
    operacion TEXT NOT NULL,
    clave TEXT NOT NULL,
    entidad_id TEXT NOT NULL DEFAULT '',
    resultado TEXT NOT NULL,
    creado REAL NOT NULL,
    caduca REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (comunidad, perfil, operacion, clave)
);
"""

# Compatibilidad hacia atrás con el código 0.1.0: su INSERT sólo trae las
# columnas v1 (perfil, operacion, clave, resultado, creado). Los valores por
# defecto permiten insertar y el disparador completa comunidad, entidad y
# caducidad desde la solicitud viva, los eventos (incluida su retirada) o el
# resultado cacheado. Nunca deja NULL en columnas NOT NULL.
TRIGGER_CLAVES_REINTENTO_V1 = """
CREATE TRIGGER trg_claves_reintento_completar
AFTER INSERT ON claves_reintento
WHEN NEW.comunidad = '' OR NEW.entidad_id = '' OR NEW.caduca <= 0
BEGIN
    UPDATE claves_reintento
    SET
        comunidad = COALESCE(
            NULLIF(comunidad, ''),
            (
                SELECT n.comunidad FROM necesidades n
                WHERE n.id = CASE
                    WHEN json_valid(NEW.resultado) THEN
                        CASE WHEN NEW.operacion = 'responder_necesidad'
                            THEN COALESCE(
                                json_extract(NEW.resultado, '$.necesidad_id'),
                                json_extract(NEW.resultado, '$.id')
                            )
                            ELSE json_extract(NEW.resultado, '$.id')
                        END
                END
            ),
            (
                SELECT e.comunidad FROM eventos e
                WHERE e.entidad_id = CASE
                    WHEN json_valid(NEW.resultado) THEN
                        CASE WHEN NEW.operacion = 'responder_necesidad'
                            THEN COALESCE(
                                json_extract(NEW.resultado, '$.necesidad_id'),
                                json_extract(NEW.resultado, '$.id')
                            )
                            ELSE json_extract(NEW.resultado, '$.id')
                        END
                END
                  AND e.comunidad != ''
                ORDER BY e.id DESC LIMIT 1
            ),
            (
                SELECT n2.comunidad FROM respuestas r
                JOIN necesidades n2 ON n2.id = r.necesidad_id
                WHERE r.id = CASE
                    WHEN json_valid(NEW.resultado)
                        THEN json_extract(NEW.resultado, '$.id')
                END
            ),
            ''
        ),
        entidad_id = COALESCE(
            NULLIF(entidad_id, ''),
            CASE WHEN json_valid(NEW.resultado) THEN
                CASE WHEN NEW.operacion = 'responder_necesidad'
                    THEN COALESCE(
                        json_extract(NEW.resultado, '$.necesidad_id'),
                        json_extract(NEW.resultado, '$.id')
                    )
                    ELSE json_extract(NEW.resultado, '$.id')
                END
            END,
            ''
        ),
        caduca = CASE
            WHEN caduca > 0 THEN caduca
            ELSE COALESCE(
                (
                    SELECT n.caduca FROM necesidades n
                    WHERE n.id = CASE
                        WHEN json_valid(NEW.resultado) THEN
                            CASE WHEN NEW.operacion = 'responder_necesidad'
                                THEN COALESCE(
                                    json_extract(NEW.resultado, '$.necesidad_id'),
                                    json_extract(NEW.resultado, '$.id')
                                )
                                ELSE json_extract(NEW.resultado, '$.id')
                            END
                    END
                ),
                CASE WHEN json_valid(NEW.resultado)
                    THEN json_extract(NEW.resultado, '$.caduca') END,
                (
                    SELECT json_extract(c.resultado, '$.caduca')
                    FROM claves_reintento c
                    WHERE c.entidad_id = CASE
                        WHEN json_valid(NEW.resultado) THEN
                            CASE WHEN NEW.operacion = 'responder_necesidad'
                                THEN COALESCE(
                                    json_extract(NEW.resultado, '$.necesidad_id'),
                                    json_extract(NEW.resultado, '$.id')
                                )
                                ELSE json_extract(NEW.resultado, '$.id')
                            END
                    END
                      AND c.rowid != NEW.rowid
                      AND json_valid(c.resultado)
                      AND json_extract(c.resultado, '$.caduca') IS NOT NULL
                    ORDER BY c.creado DESC LIMIT 1
                ),
                (
                    SELECT MIN(e.creado) FROM eventos e
                    WHERE e.entidad_id = CASE
                        WHEN json_valid(NEW.resultado) THEN
                            CASE WHEN NEW.operacion = 'responder_necesidad'
                                THEN COALESCE(
                                    json_extract(NEW.resultado, '$.necesidad_id'),
                                    json_extract(NEW.resultado, '$.id')
                                )
                                ELSE json_extract(NEW.resultado, '$.id')
                            END
                    END
                      AND e.tipo = 'necesidad' AND e.accion = 'alta'
                ) + 86400.0,
                (
                    SELECT n2.caduca FROM respuestas r
                    JOIN necesidades n2 ON n2.id = r.necesidad_id
                    WHERE r.id = CASE
                        WHEN json_valid(NEW.resultado)
                            THEN json_extract(NEW.resultado, '$.id')
                    END
                ),
                0
            )
        END
    WHERE rowid = NEW.rowid;
END;
"""

# Cuando 0.2.0 (o el mantenimiento de 0.1.0) purga una solicitud vencida,
# emite un evento de caducidad: la caché de reintento de esa entidad deja de
# ser legible de inmediato, también para el lector antiguo.
TRIGGER_CLAVES_REINTENTO_CADUCIDAD = """
CREATE TRIGGER trg_claves_reintento_caducidad
AFTER INSERT ON eventos
WHEN NEW.accion = 'caducidad'
BEGIN
    DELETE FROM claves_reintento WHERE entidad_id = NEW.entidad_id;
END;
"""

# Al retirar/borrar una solicitud se eliminan sus claves; 0.2.0 conserva las
# que correspondan haciendo una instantánea y reinsertándolas en la misma
# transacción, mientras que 0.1.0 no las conservaba (v1 no tenía caducidad).
TRIGGER_CLAVES_REINTENTO_RETIRADA = """
CREATE TRIGGER trg_claves_reintento_retirada
AFTER DELETE ON necesidades
BEGIN
    DELETE FROM claves_reintento WHERE entidad_id = OLD.id;
END;
"""

INDICE_CLAVES_REINTENTO = """
CREATE INDEX IF NOT EXISTS idx_claves_reintento_entidad
    ON claves_reintento(comunidad, entidad_id);
"""

ESQUEMA = """
CREATE TABLE IF NOT EXISTS necesidades (
    id TEXT PRIMARY KEY,
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    titulo TEXT NOT NULL,
    cuerpo TEXT NOT NULL,
    creada REAL NOT NULL,
    caduca REAL NOT NULL,
    actualizada REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_necesidades_comunidad
    ON necesidades(comunidad, creada);

CREATE TABLE IF NOT EXISTS respuestas (
    id TEXT PRIMARY KEY,
    comunidad TEXT NOT NULL,
    necesidad_id TEXT NOT NULL REFERENCES necesidades(id) ON DELETE CASCADE,
    autor TEXT NOT NULL,
    cuerpo TEXT NOT NULL,
    creada REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_respuestas_necesidad
    ON respuestas(necesidad_id, creada);

CREATE TABLE IF NOT EXISTS adjuntos (
    id TEXT PRIMARY KEY,
    comunidad TEXT NOT NULL,
    necesidad_id TEXT NOT NULL REFERENCES necesidades(id) ON DELETE CASCADE,
    origen_tipo TEXT NOT NULL CHECK (origen_tipo IN ('necesidad', 'respuesta')),
    origen_id TEXT NOT NULL,
    nombre TEXT NOT NULL,
    bytes BLOB NOT NULL,
    huella TEXT NOT NULL,
    autor TEXT NOT NULL,
    procedencia TEXT NOT NULL DEFAULT '',
    creado REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_adjuntos_origen
    ON adjuntos(origen_tipo, origen_id);
CREATE INDEX IF NOT EXISTS idx_adjuntos_necesidad
    ON adjuntos(necesidad_id);

CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comunidad TEXT NOT NULL,
    tipo TEXT NOT NULL,
    entidad_id TEXT NOT NULL,
    accion TEXT NOT NULL,
    version INTEGER NOT NULL,
    creado REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eventos_comunidad
    ON eventos(comunidad, id);
""" + TABLA_CLAVES_REINTENTO + """
CREATE TABLE IF NOT EXISTS boletines (
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    ciclo TEXT,
    novedades TEXT NOT NULL,
    version INTEGER NOT NULL,
    actualizado REAL NOT NULL,
    PRIMARY KEY (comunidad, autor)
);
CREATE INDEX IF NOT EXISTS idx_boletines_comunidad
    ON boletines(comunidad);

CREATE TABLE IF NOT EXISTS boletines_versiones (
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    ultima INTEGER NOT NULL,
    PRIMARY KEY (comunidad, autor)
);

CREATE TABLE IF NOT EXISTS boletines_claves (
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    clave TEXT NOT NULL,
    creado REAL NOT NULL,
    PRIMARY KEY (comunidad, autor, clave)
);
"""


class Almacen:
    """Conexiones cortas y transacciones sobre ``tablon.db``."""

    def __init__(self, ruta: str | Path, *, busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> None:
        self.ruta = Path(ruta)
        self.busy_timeout_ms = int(busy_timeout_ms)

    def conectar(self) -> sqlite3.Connection:
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        try:
            con = sqlite3.connect(
                str(self.ruta),
                timeout=self.busy_timeout_ms / 1000.0,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise ErrorCooperacion("almacén no disponible") from exc
        con.row_factory = sqlite3.Row
        try:
            con.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.Error as exc:
            con.close()
            raise ErrorCooperacion("almacén no disponible") from exc
        return con

    def _fijar_wal(self, con: sqlite3.Connection, limite: float) -> None:
        """Activa WAL tolerando arranques simultáneos de varios procesos."""
        while True:
            try:
                modo = con.execute("PRAGMA journal_mode = WAL").fetchone()
                if modo is not None and str(modo[0]).lower() == "wal":
                    return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
            if time.monotonic() >= limite:
                raise ErrorCooperacion("almacén no disponible")
            time.sleep(0.05)

    @staticmethod
    def _caduca_resultado(resultado: dict) -> float | None:
        valor = resultado.get("caduca")
        if (
            isinstance(valor, (int, float))
            and not isinstance(valor, bool)
            and float(valor) > 0
        ):
            return float(valor)
        return None

    @staticmethod
    def _comunidad_de_entidad(
        con: sqlite3.Connection, entidad_id: str
    ) -> str | None:
        fila = con.execute(
            """
            SELECT comunidad FROM eventos
            WHERE entidad_id = ? AND comunidad != ''
            ORDER BY id DESC LIMIT 1
            """,
            (entidad_id,),
        ).fetchone()
        return str(fila["comunidad"]) if fila is not None else None

    @staticmethod
    def _caduca_de_entidad(
        con: sqlite3.Connection, entidad_id: str
    ) -> float | None:
        """Caducidad real de una entidad cuyas filas ya no existen.

        Si hubo un evento de caducidad manda su instante (pudo deberse a una
        caducidad configurada distinta de 24 h); solo sin ese evento se
        reconstruye el vencimiento por defecto de 24 h desde el alta.
        """
        fila = con.execute(
            """
            SELECT
                (SELECT MIN(creado) FROM eventos
                 WHERE entidad_id = ? AND accion = 'caducidad') AS caducidad,
                (SELECT MIN(creado) FROM eventos
                 WHERE entidad_id = ? AND tipo = 'necesidad'
                   AND accion = 'alta') AS alta
            """,
            (entidad_id, entidad_id),
        ).fetchone()
        if fila is not None and fila["caducidad"] is not None:
            return float(fila["caducidad"])
        if fila is not None and fila["alta"] is not None:
            return float(fila["alta"]) + CADUCIDAD_POR_DEFECTO_S
        return None

    @classmethod
    def _migrar_claves_reintento(
        cls, con: sqlite3.Connection, ahora: float
    ) -> None:
        """Pasa la caché v1 a v2 conservando claves aún no caducadas.

        La fila v1 no guarda comunidad ni caducidad; se resuelven desde la
        entidad referida por el resultado y, si la solicitud ya fue retirada,
        desde el resultado cacheado (que conserva ``caduca``) o desde el evento
        de alta (24 h). Las claves de entidades retiradas aún vigentes se
        conservan con su comunidad; las vencidas o sin evidencia se descartan.
        """
        filas = con.execute(
            "SELECT perfil, operacion, clave, resultado, creado "
            "FROM claves_reintento"
        ).fetchall()
        resultados: list[tuple[sqlite3.Row, dict, str, str | None]] = []
        caducas_por_entidad: dict[str, float] = {}
        for fila in filas:
            try:
                resultado = json.loads(fila["resultado"])
            except (TypeError, ValueError):
                continue
            if not isinstance(resultado, dict):
                continue
            operacion = fila["operacion"]
            respuesta_id = (
                resultado.get("id")
                if operacion == "responder_necesidad"
                else None
            )
            if operacion == "responder_necesidad":
                entidad_id = resultado.get("necesidad_id")
                if not isinstance(entidad_id, str) and isinstance(respuesta_id, str):
                    respuesta = con.execute(
                        "SELECT necesidad_id FROM respuestas WHERE id = ?",
                        (respuesta_id,),
                    ).fetchone()
                    if respuesta is not None:
                        entidad_id = respuesta["necesidad_id"]
            else:
                entidad_id = resultado.get("id")
            if not isinstance(entidad_id, str):
                continue
            caduca_resultado = cls._caduca_resultado(resultado)
            if caduca_resultado is not None:
                previa = caducas_por_entidad.get(entidad_id)
                caducas_por_entidad[entidad_id] = (
                    caduca_resultado
                    if previa is None
                    else max(previa, caduca_resultado)
                )
            resultados.append((fila, resultado, operacion, entidad_id))
        nuevas: list[tuple] = []
        for fila, resultado, operacion, entidad_id in resultados:
            respuesta_id = (
                resultado.get("id")
                if operacion == "responder_necesidad"
                else None
            )
            necesidad = con.execute(
                "SELECT comunidad, caduca FROM necesidades WHERE id = ?",
                (entidad_id,),
            ).fetchone()
            if necesidad is not None:
                comunidad = str(necesidad["comunidad"])
                caduca = float(necesidad["caduca"])
                if (
                    operacion == "responder_necesidad"
                    and isinstance(respuesta_id, str)
                    and con.execute(
                        "SELECT 1 FROM respuestas "
                        "WHERE id = ? AND comunidad = ? AND necesidad_id = ?",
                        (respuesta_id, comunidad, entidad_id),
                    ).fetchone()
                    is None
                ):
                    continue
            else:
                # Solicitud retirada (o ausente): conservar la clave de una
                # retirada aún no caducada, con su comunidad original.
                caduca = cls._caduca_resultado(resultado)
                if caduca is None:
                    caduca = caducas_por_entidad.get(entidad_id)
                if caduca is None:
                    caduca = cls._caduca_de_entidad(con, entidad_id)
                comunidad_valor = cls._comunidad_de_entidad(con, entidad_id)
                if caduca is None or comunidad_valor is None:
                    continue
                comunidad = comunidad_valor
                if (
                    operacion == "responder_necesidad"
                    and isinstance(respuesta_id, str)
                ):
                    respuesta = con.execute(
                        "SELECT comunidad, necesidad_id FROM respuestas WHERE id = ?",
                        (respuesta_id,),
                    ).fetchone()
                    if respuesta is not None and (
                        respuesta["comunidad"] != comunidad
                        or respuesta["necesidad_id"] != entidad_id
                    ):
                        continue
            if caduca <= float(ahora):
                continue
            perfil = fila["perfil"]
            if not _perfil_es_v2(perfil):
                perfil = perfil_para_v2(comunidad, perfil)
            nuevas.append(
                (
                    comunidad,
                    perfil,
                    operacion,
                    fila["clave"],
                    entidad_id,
                    fila["resultado"],
                    float(fila["creado"]),
                    caduca,
                )
            )
        con.execute("DROP TABLE IF EXISTS claves_reintento")
        con.execute(TABLA_CLAVES_REINTENTO)
        if nuevas:
            con.executemany(
                """
                INSERT OR IGNORE INTO claves_reintento
                    (comunidad, perfil, operacion, clave, entidad_id,
                     resultado, creado, caduca)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                nuevas,
            )

    @classmethod
    def _normalizar_claves_reintento(
        cls, con: sqlite3.Connection, ahora: float
    ) -> None:
        """Deja cualquier base v2 completa (defaults, trigger y perfiles v2)."""
        info = [
            fila
            for fila in con.execute("PRAGMA table_info(claves_reintento)")
        ]
        columnas = {fila[1] for fila in info}
        if not {"comunidad", "entidad_id", "caduca"}.issubset(columnas):
            cls._migrar_claves_reintento(con, ahora)
        else:
            defaults = {fila[1]: fila[4] for fila in info}
            if any(
                defaults.get(columna) is None
                for columna in ("comunidad", "entidad_id", "caduca")
            ):
                # Bases v2 creadas antes de añadir defaults (b353dd9): 0.1.0
                # no podía insertar su fila reducida. Se reconstruye sin
                # perder filas y queda idempotente.
                filas = con.execute(
                    "SELECT comunidad, perfil, operacion, clave, entidad_id, "
                    "resultado, creado, caduca FROM claves_reintento"
                ).fetchall()
                con.execute("DROP TABLE claves_reintento")
                con.execute(TABLA_CLAVES_REINTENTO)
                if filas:
                    con.executemany(
                        """
                        INSERT OR IGNORE INTO claves_reintento
                            (comunidad, perfil, operacion, clave, entidad_id,
                             resultado, creado, caduca)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [tuple(fila) for fila in filas],
                    )
        # Normaliza perfiles v1 (escritos por 0.1.0 o bases previas) a la
        # forma visible solo para v2, resolviendo comunidad si faltaba.
        filas = con.execute(
            "SELECT rowid, comunidad, perfil, operacion, clave, entidad_id, "
            "resultado FROM claves_reintento"
        ).fetchall()
        for fila in filas:
            perfil = fila["perfil"]
            if _perfil_es_v2(perfil):
                continue
            comunidad = fila["comunidad"]
            if not comunidad:
                entidad_id = fila["entidad_id"]
                if not entidad_id:
                    try:
                        resultado = json.loads(fila["resultado"])
                    except (TypeError, ValueError):
                        resultado = None
                    if isinstance(resultado, dict):
                        entidad_id = resultado.get("necesidad_id") or resultado.get("id")
                if isinstance(entidad_id, str) and entidad_id:
                    comunidad = cls._comunidad_de_entidad(con, entidad_id) or ""
            if not comunidad:
                continue
            codificado = perfil_para_v2(comunidad, perfil)
            existe = con.execute(
                """
                SELECT 1 FROM claves_reintento
                WHERE comunidad = ? AND perfil = ? AND operacion = ? AND clave = ?
                """,
                (comunidad, codificado, fila["operacion"], fila["clave"]),
            ).fetchone()
            if existe is not None:
                con.execute(
                    "DELETE FROM claves_reintento WHERE rowid = ?",
                    (fila["rowid"],),
                )
            else:
                con.execute(
                    "UPDATE claves_reintento SET perfil = ? WHERE rowid = ?",
                    (codificado, fila["rowid"]),
                )

    def inicializar(self, *, ahora: float | None = None) -> None:
        if ahora is None:
            ahora = time.time()
        limite = time.monotonic() + max(5.0, self.busy_timeout_ms / 1000.0)
        while True:
            con = self.conectar()
            try:
                self._fijar_wal(con, limite)
                con.executescript(ESQUEMA)
                con.execute("BEGIN IMMEDIATE")
                try:
                    self._normalizar_claves_reintento(con, ahora)
                    for disparador in (
                        "trg_claves_reintento_completar",
                        "trg_claves_reintento_caducidad",
                        "trg_claves_reintento_retirada",
                    ):
                        con.execute(f"DROP TRIGGER IF EXISTS {disparador}")
                    con.execute(TRIGGER_CLAVES_REINTENTO_V1)
                    con.execute(TRIGGER_CLAVES_REINTENTO_CADUCIDAD)
                    con.execute(TRIGGER_CLAVES_REINTENTO_RETIRADA)
                    con.execute(INDICE_CLAVES_REINTENTO)
                    con.execute(f"PRAGMA user_version = {int(VERSION_ESQUEMA)}")
                    con.execute("COMMIT")
                except BaseException:
                    try:
                        con.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                return
            except ErrorCooperacion:
                raise
            except sqlite3.Error as exc:
                if (
                    ("locked" in str(exc) or "busy" in str(exc))
                    and time.monotonic() < limite
                ):
                    con.close()
                    time.sleep(0.05)
                    continue
                raise ErrorCooperacion("no se pudo inicializar el almacén") from exc
            finally:
                con.close()

    @contextmanager
    def transaccion(self, *, inmediata: bool = True) -> Iterator[sqlite3.Connection]:
        con = self.conectar()
        try:
            con.execute("BEGIN IMMEDIATE" if inmediata else "BEGIN")
            try:
                yield con
            except BaseException:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                con.execute("COMMIT")
        except ErrorCooperacion:
            raise
        except sqlite3.Error as exc:
            raise ErrorCooperacion("no se pudo completar la operación") from exc
        finally:
            con.close()
