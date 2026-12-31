"""Tablón SQLite: solicitudes, respuestas, adjuntos, novedades y boletines.

Métodos de dominio con identidad ya autorizada (``comunidad`` y ``perfil``
vienen del host a través de :mod:`cooperacion.servidor`). Todas las escrituras
validan antes de abrir la transacción para rechazar sin mutar. Cada operación
ejecuta la limpieza determinista de caducidad y huérfanos.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Callable

from . import boletines, caducidad, novedades
from .caducidad import calcular_caduca
from .adjuntos import (
    adjuntos_de,
    descargar_adjunto as _descargar_adjunto,
    insertar_adjuntos,
    obtener_adjunto,
    preparar_adjuntos,
)
from .almacen import Almacen, perfil_para_v2
from .contrato import (
    Configuracion,
    EntradaInvalida,
    LimiteExcedido,
    NoAutorizado,
    NoDisponible,
    nuevo_id,
    validar_clave,
    validar_id,
    validar_texto,
)


def _meta_respuesta(con: sqlite3.Connection, fila: sqlite3.Row) -> dict:
    return {
        "id": fila["id"],
        "necesidad_id": fila["necesidad_id"],
        "autor": fila["autor"],
        "cuerpo": fila["cuerpo"],
        "creada": fila["creada"],
        "version": fila["version"],
        "adjuntos": adjuntos_de(
            con,
            comunidad=fila["comunidad"],
            origen_tipo="respuesta",
            origen_id=fila["id"],
        ),
    }


def _meta_necesidad(con: sqlite3.Connection, fila: sqlite3.Row) -> dict:
    return {
        "id": fila["id"],
        "autor": fila["autor"],
        "titulo": fila["titulo"],
        "cuerpo": fila["cuerpo"],
        "creada": fila["creada"],
        "caduca": fila["caduca"],
        "actualizada": fila["actualizada"],
        "version": fila["version"],
        "adjuntos": adjuntos_de(
            con,
            comunidad=fila["comunidad"],
            origen_tipo="necesidad",
            origen_id=fila["id"],
        ),
    }


class Tablon:
    def __init__(
        self,
        ruta_db: str | Path,
        config: Configuracion,
        *,
        reloj: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.reloj = reloj
        self.almacen = Almacen(ruta_db)
        self._inicializado = False

    def _ahora(self) -> float:
        return float(self.reloj())

    def inicializar(self) -> dict:
        self.almacen.inicializar(ahora=self._ahora())
        with self.almacen.transaccion() as con:
            resultado = caducidad.mantener(con, self._ahora())
        self._inicializado = True
        return resultado

    def asegurar_inicializado(self) -> None:
        if not self._inicializado:
            self.inicializar()

    def mantener(self) -> dict:
        self.asegurar_inicializado()
        with self.almacen.transaccion() as con:
            return caducidad.mantener(con, self._ahora())

    # --- Idempotencia ---------------------------------------------------

    @staticmethod
    def _leer_clave(
        con: sqlite3.Connection,
        comunidad: str,
        perfil: str,
        operacion: str,
        clave: str | None,
    ) -> dict | None:
        if clave is None:
            return None
        perfil_v2 = perfil_para_v2(comunidad, perfil)
        fila = con.execute(
            """
            SELECT resultado FROM claves_reintento
            WHERE comunidad = ? AND perfil IN (?, ?)
              AND operacion = ? AND clave = ?
            ORDER BY creado DESC, (perfil = ?) DESC
            LIMIT 1
            """,
            (comunidad, perfil_v2, perfil, operacion, clave, perfil_v2),
        ).fetchone()
        if fila is None:
            return None
        resultado = json.loads(fila["resultado"])
        resultado["reintento"] = True
        return resultado

    @staticmethod
    def _guardar_clave(
        con: sqlite3.Connection,
        comunidad: str,
        perfil: str,
        operacion: str,
        clave: str | None,
        resultado: dict,
        ahora: float,
        *,
        entidad_id: str,
        caduca: float,
    ) -> None:
        if clave is None:
            return
        con.execute(
            """
            INSERT INTO claves_reintento
                (comunidad, perfil, operacion, clave, entidad_id, resultado,
                 creado, caduca)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                comunidad,
                perfil_para_v2(comunidad, perfil),
                operacion,
                clave,
                entidad_id,
                json.dumps(resultado, ensure_ascii=False, sort_keys=True),
                float(ahora),
                float(caduca),
            ),
        )

    def _reintento_con_vigencia(
        self,
        con: sqlite3.Connection,
        resultado: dict,
        *,
        tabla: str,
        comunidad: str,
    ) -> dict:
        identificador = resultado.get("id")
        if tabla == "respuestas":
            existe = con.execute(
                """
                SELECT 1 FROM respuestas r
                JOIN necesidades n ON n.id = r.necesidad_id
                WHERE r.id = ? AND r.comunidad = ? AND n.comunidad = ?
                """,
                (identificador, comunidad, comunidad),
            ).fetchone()
        else:
            existe = con.execute(
                f"SELECT 1 FROM {tabla} WHERE id = ? AND comunidad = ?",
                (identificador, comunidad),
            ).fetchone()
        resultado["vigente"] = existe is not None
        return resultado

    # --- Solicitudes ----------------------------------------------------

    def publicar_necesidad(
        self,
        comunidad: str,
        autor: str,
        titulo: object,
        cuerpo: object,
        adjuntos: object = None,
        clave_reintento: object = None,
    ) -> dict:
        titulo_valido = validar_texto(
            titulo, "titulo", self.config.max_titulo, recortar=True
        )
        cuerpo_valido = validar_texto(cuerpo, "cuerpo", self.config.max_cuerpo)
        preparados = preparar_adjuntos(adjuntos, self.config)
        clave = validar_clave(clave_reintento)
        self.asegurar_inicializado()
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            previo = self._leer_clave(
                con, comunidad, autor, "publicar_necesidad", clave
            )
            if previo is not None:
                return self._reintento_con_vigencia(
                    con, previo, tabla="necesidades", comunidad=comunidad
                )
            identificador = nuevo_id("nec")
            caduca = calcular_caduca(ahora, self.config)
            con.execute(
                """
                INSERT INTO necesidades
                    (id, comunidad, autor, titulo, cuerpo, creada, caduca,
                     actualizada, version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    identificador,
                    comunidad,
                    autor,
                    titulo_valido,
                    cuerpo_valido,
                    ahora,
                    caduca,
                    ahora,
                ),
            )
            metadatos = insertar_adjuntos(
                con,
                comunidad=comunidad,
                necesidad_id=identificador,
                origen_tipo="necesidad",
                origen_id=identificador,
                autor=autor,
                preparados=preparados,
                creado=ahora,
            )
            novedades.registrar_evento(
                con,
                comunidad=comunidad,
                tipo="necesidad",
                entidad_id=identificador,
                accion="alta",
                version=1,
                creado=ahora,
            )
            resultado = {
                "id": identificador,
                "autor": autor,
                "titulo": titulo_valido,
                "cuerpo": cuerpo_valido,
                "creada": ahora,
                "caduca": caduca,
                "actualizada": ahora,
                "version": 1,
                "adjuntos": metadatos,
                "reintento": False,
            }
            self._guardar_clave(
                con,
                comunidad,
                autor,
                "publicar_necesidad",
                clave,
                resultado,
                ahora,
                entidad_id=identificador,
                caduca=caduca,
            )
            return resultado

    def editar_necesidad(
        self,
        comunidad: str,
        perfil: str,
        necesidad_id: object,
        titulo: object = None,
        cuerpo: object = None,
        clave_reintento: object = None,
    ) -> dict:
        identificador = validar_id(necesidad_id, "nec")
        if titulo is None and cuerpo is None:
            raise EntradaInvalida("nada que editar")
        titulo_valido = (
            None
            if titulo is None
            else validar_texto(
                titulo, "titulo", self.config.max_titulo, recortar=True
            )
        )
        cuerpo_valido = (
            None
            if cuerpo is None
            else validar_texto(cuerpo, "cuerpo", self.config.max_cuerpo)
        )
        clave = validar_clave(clave_reintento)
        self.asegurar_inicializado()
        error: Exception | None = None
        resultado: dict | None = None
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            previo = self._leer_clave(
                con, comunidad, perfil, "editar_necesidad", clave
            )
            if previo is not None:
                return self._reintento_con_vigencia(
                    con, previo, tabla="necesidades", comunidad=comunidad
                )
            fila = con.execute(
                "SELECT * FROM necesidades WHERE id = ? AND comunidad = ?",
                (identificador, comunidad),
            ).fetchone()
            if fila is None:
                error = NoDisponible()
            elif fila["autor"] != perfil:
                error = NoAutorizado(
                    "solo el propietario puede editar la solicitud"
                )
            else:
                nuevo_titulo = (
                    titulo_valido if titulo_valido is not None else fila["titulo"]
                )
                nuevo_cuerpo = (
                    cuerpo_valido if cuerpo_valido is not None else fila["cuerpo"]
                )
                version = int(fila["version"]) + 1
                con.execute(
                    """
                    UPDATE necesidades
                    SET titulo = ?, cuerpo = ?, actualizada = ?, version = ?
                    WHERE id = ?
                    """,
                    (nuevo_titulo, nuevo_cuerpo, ahora, version, identificador),
                )
                novedades.registrar_evento(
                    con,
                    comunidad=comunidad,
                    tipo="necesidad",
                    entidad_id=identificador,
                    accion="edicion",
                    version=version,
                    creado=ahora,
                )
                resultado = {
                    "id": identificador,
                    "autor": fila["autor"],
                    "titulo": nuevo_titulo,
                    "cuerpo": nuevo_cuerpo,
                    "creada": fila["creada"],
                    "caduca": fila["caduca"],
                    "actualizada": ahora,
                    "version": version,
                    "reintento": False,
                }
                self._guardar_clave(
                    con,
                    comunidad,
                    perfil,
                    "editar_necesidad",
                    clave,
                    resultado,
                    ahora,
                    entidad_id=identificador,
                    caduca=fila["caduca"],
                )
        if error is not None:
            raise error
        assert resultado is not None
        return resultado

    def retirar_necesidad(
        self,
        comunidad: str,
        perfil: str,
        necesidad_id: object,
        clave_reintento: object = None,
    ) -> dict:
        identificador = validar_id(necesidad_id, "nec")
        clave = validar_clave(clave_reintento)
        self.asegurar_inicializado()
        error: Exception | None = None
        resultado: dict | None = None
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            previo = self._leer_clave(
                con, comunidad, perfil, "retirar_necesidad", clave
            )
            if previo is not None:
                return self._reintento_con_vigencia(
                    con, previo, tabla="necesidades", comunidad=comunidad
                )
            fila = con.execute(
                "SELECT * FROM necesidades WHERE id = ? AND comunidad = ?",
                (identificador, comunidad),
            ).fetchone()
            if fila is None:
                error = NoDisponible()
            elif fila["autor"] != perfil:
                error = NoAutorizado(
                    "solo el propietario puede retirar la solicitud"
                )
            else:
                # El disparador de borrado elimina las claves de la solicitud;
                # se conservan las ya guardadas (su vida es hasta la caducidad
                # original) reinsertándolas en la misma transacción.
                claves_previas = con.execute(
                    """
                    SELECT comunidad, perfil, operacion, clave, entidad_id,
                           resultado, creado, caduca
                    FROM claves_reintento
                    WHERE comunidad = ? AND entidad_id = ?
                    """,
                    (comunidad, identificador),
                ).fetchall()
                con.execute(
                    "DELETE FROM adjuntos WHERE necesidad_id = ?", (identificador,)
                )
                con.execute(
                    "DELETE FROM respuestas WHERE necesidad_id = ?",
                    (identificador,),
                )
                con.execute(
                    "DELETE FROM necesidades WHERE id = ?", (identificador,)
                )
                if claves_previas:
                    con.executemany(
                        """
                        INSERT OR IGNORE INTO claves_reintento
                            (comunidad, perfil, operacion, clave, entidad_id,
                             resultado, creado, caduca)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [tuple(clave) for clave in claves_previas],
                    )
                novedades.registrar_evento(
                    con,
                    comunidad=comunidad,
                    tipo="retirada",
                    entidad_id=identificador,
                    accion="retirada",
                    version=fila["version"],
                    creado=ahora,
                )
                resultado = {
                    "id": identificador,
                    "retirada": True,
                    "reintento": False,
                }
                # La caché de reintento de la solicitud, sus ediciones y sus
                # respuestas se conserva hasta la caducidad original: así un
                # reenvío perdido tras la retirada devuelve el mismo resultado
                # con vigente=False y no resucita ni recrea nada. La limpieza
                # determinista la purga al vencer (caduca <= ahora).
                self._guardar_clave(
                    con,
                    comunidad,
                    perfil,
                    "retirar_necesidad",
                    clave,
                    resultado,
                    ahora,
                    entidad_id=identificador,
                    caduca=fila["caduca"],
                )
        if error is not None:
            raise error
        assert resultado is not None
        return resultado

    # --- Respuestas -----------------------------------------------------

    def responder_necesidad(
        self,
        comunidad: str,
        autor: str,
        necesidad_id: object,
        cuerpo: object,
        adjuntos: object = None,
        clave_reintento: object = None,
    ) -> dict:
        identificador_necesidad = validar_id(necesidad_id, "nec")
        cuerpo_valido = validar_texto(cuerpo, "cuerpo", self.config.max_cuerpo)
        preparados = preparar_adjuntos(adjuntos, self.config)
        clave = validar_clave(clave_reintento)
        self.asegurar_inicializado()
        error: Exception | None = None
        resultado: dict | None = None
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            previo = self._leer_clave(
                con, comunidad, autor, "responder_necesidad", clave
            )
            if previo is not None:
                return self._reintento_con_vigencia(
                    con, previo, tabla="respuestas", comunidad=comunidad
                )
            fila_necesidad = con.execute(
                "SELECT * FROM necesidades WHERE id = ? AND comunidad = ?",
                (identificador_necesidad, comunidad),
            ).fetchone()
            if fila_necesidad is None:
                error = NoDisponible()
            else:
                identificador = nuevo_id("rsp")
                con.execute(
                    """
                    INSERT INTO respuestas
                        (id, comunidad, necesidad_id, autor, cuerpo, creada, version)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        identificador,
                        comunidad,
                        identificador_necesidad,
                        autor,
                        cuerpo_valido,
                        ahora,
                    ),
                )
                metadatos = insertar_adjuntos(
                    con,
                    comunidad=comunidad,
                    necesidad_id=identificador_necesidad,
                    origen_tipo="respuesta",
                    origen_id=identificador,
                    autor=autor,
                    preparados=preparados,
                    creado=ahora,
                )
                novedades.registrar_evento(
                    con,
                    comunidad=comunidad,
                    tipo="respuesta",
                    entidad_id=identificador,
                    accion="alta",
                    version=1,
                    creado=ahora,
                )
                resultado = {
                    "id": identificador,
                    "necesidad_id": identificador_necesidad,
                    "autor": autor,
                    "cuerpo": cuerpo_valido,
                    "creada": ahora,
                    "version": 1,
                    "adjuntos": metadatos,
                    "reintento": False,
                }
                self._guardar_clave(
                    con,
                    comunidad,
                    autor,
                    "responder_necesidad",
                    clave,
                    resultado,
                    ahora,
                    entidad_id=identificador_necesidad,
                    caduca=fila_necesidad["caduca"],
                )
        if error is not None:
            raise error
        assert resultado is not None
        return resultado

    # --- Consultas ------------------------------------------------------

    def consultar_necesidad(self, comunidad: str, necesidad_id: object) -> dict:
        identificador = validar_id(necesidad_id, "nec")
        self.asegurar_inicializado()
        error: Exception | None = None
        resultado: dict | None = None
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            fila = con.execute(
                "SELECT * FROM necesidades WHERE id = ? AND comunidad = ?",
                (identificador, comunidad),
            ).fetchone()
            if fila is None:
                error = NoDisponible()
            else:
                respuestas = con.execute(
                    """
                    SELECT * FROM respuestas
                    WHERE necesidad_id = ? AND comunidad = ?
                    ORDER BY creada ASC, rowid ASC
                    """,
                    (identificador, comunidad),
                ).fetchall()
                resultado = {
                    "necesidad": _meta_necesidad(con, fila),
                    "respuestas": [_meta_respuesta(con, r) for r in respuestas],
                }
        if error is not None:
            raise error
        assert resultado is not None
        return resultado

    def listar_necesidades(self, comunidad: str) -> dict:
        self.asegurar_inicializado()
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            filas = con.execute(
                """
                SELECT * FROM necesidades
                WHERE comunidad = ?
                ORDER BY creada ASC, rowid ASC
                """,
                (comunidad,),
            ).fetchall()
            resultado = []
            for fila in filas:
                respuestas = con.execute(
                    "SELECT COUNT(*) AS n FROM respuestas WHERE necesidad_id = ?",
                    (fila["id"],),
                ).fetchone()["n"]
                adjuntos = con.execute(
                    "SELECT COUNT(*) AS n FROM adjuntos WHERE necesidad_id = ?",
                    (fila["id"],),
                ).fetchone()["n"]
                resultado.append(
                    {
                        "id": fila["id"],
                        "autor": fila["autor"],
                        "titulo": fila["titulo"],
                        "creada": fila["creada"],
                        "caduca": fila["caduca"],
                        "version": fila["version"],
                        "respuestas": int(respuestas),
                        "adjuntos": int(adjuntos),
                    }
                )
            return {"necesidades": resultado}

    def descargar_adjunto(self, comunidad: str, adjunto_id: object) -> dict:
        identificador = validar_id(adjunto_id, "adj")
        self.asegurar_inicializado()
        error: Exception | None = None
        resultado: dict | None = None
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            fila = obtener_adjunto(
                con, comunidad=comunidad, adjunto_id=identificador
            )
            if fila is None:
                error = NoDisponible()
            else:
                resultado = _descargar_adjunto(fila)
        if error is not None:
            raise error
        assert resultado is not None
        return resultado

    def consultar_novedades(
        self,
        comunidad: str,
        cursor: object = 0,
        lote: object = None,
    ) -> dict:
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise EntradaInvalida("cursor no válido")
        if lote is None:
            lote_valido = self.config.lote_novedades
        else:
            if isinstance(lote, bool) or not isinstance(lote, int) or lote < 1:
                raise EntradaInvalida("lote no válido")
            if lote > self.config.lote_novedades:
                raise LimiteExcedido(
                    f"lote supera el máximo {self.config.lote_novedades}"
                )
            lote_valido = lote
        self.asegurar_inicializado()
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            return novedades.leer_novedades(
                con,
                comunidad=comunidad,
                cursor=cursor,
                lote=lote_valido,
            )

    # --- Boletines ------------------------------------------------------

    def publicar_boletin(
        self,
        comunidad: str,
        autor: str,
        novedades_boletin: object,
        ciclo: object = None,
        clave_reintento: object = None,
    ) -> dict:
        limpias, ciclo_valido = boletines.validar_parametros_boletin(
            novedades_boletin, ciclo
        )
        clave = validar_clave(clave_reintento)
        self.asegurar_inicializado()
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            return boletines.publicar_boletin(
                con,
                comunidad=comunidad,
                autor=autor,
                novedades=limpias,
                ciclo=ciclo_valido,
                clave=clave,
                ahora=ahora,
            )

    def consultar_boletines(self, comunidad: str) -> dict:
        self.asegurar_inicializado()
        with self.almacen.transaccion() as con:
            ahora = self._ahora()
            caducidad.mantener(con, ahora)
            return {
                "boletines": boletines.consultar_boletines(
                    con, comunidad=comunidad
                )
            }
