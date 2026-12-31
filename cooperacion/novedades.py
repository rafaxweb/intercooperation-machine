"""Novedades por lotes con cursor estable y versión de evento.

Cada alta, edición, respuesta o retirada deja un evento con identificador
monótono. El cursor es el último ``id`` de evento revisado: es estable,
reanudable tras reiniciar y leer **no** confirma consumo ni marca nada. Al
leer se filtra en el momento: solo se devuelve contenido vigente y en su
versión actual; las solicitudes retiradas/vencidas y versiones superadas se
omiten, pero el cursor avanza para no releerlas.
"""

from __future__ import annotations

import sqlite3

from .adjuntos import adjuntos_de


def registrar_evento(
    con: sqlite3.Connection,
    *,
    comunidad: str,
    tipo: str,
    entidad_id: str,
    accion: str,
    version: int,
    creado: float,
) -> int:
    cursor = con.execute(
        """
        INSERT INTO eventos (comunidad, tipo, entidad_id, accion, version, creado)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (comunidad, tipo, entidad_id, accion, int(version), float(creado)),
    )
    return int(cursor.lastrowid)


def _item_necesidad(
    con: sqlite3.Connection, fila: sqlite3.Row, evento_id: int
) -> dict:
    return {
        "evento_id": evento_id,
        "tipo": "necesidad",
        "id": fila["id"],
        "version": fila["version"],
        "autor": fila["autor"],
        "titulo": fila["titulo"],
        "cuerpo": fila["cuerpo"],
        "creada": fila["creada"],
        "caduca": fila["caduca"],
        "actualizada": fila["actualizada"],
        "adjuntos": adjuntos_de(
            con,
            comunidad=fila["comunidad"],
            origen_tipo="necesidad",
            origen_id=fila["id"],
        ),
    }


def _item_respuesta(
    con: sqlite3.Connection, fila: sqlite3.Row, evento_id: int
) -> dict:
    return {
        "evento_id": evento_id,
        "tipo": "respuesta",
        "id": fila["id"],
        "version": fila["version"],
        "necesidad_id": fila["necesidad_id"],
        "autor": fila["autor"],
        "cuerpo": fila["cuerpo"],
        "creada": fila["creada"],
        "adjuntos": adjuntos_de(
            con,
            comunidad=fila["comunidad"],
            origen_tipo="respuesta",
            origen_id=fila["id"],
        ),
    }


def leer_novedades(
    con: sqlite3.Connection,
    *,
    comunidad: str,
    cursor: int,
    lote: int,
) -> dict:
    """Devuelve ``{novedades, cursor, hay_mas}`` sin modificar el consumo."""
    eventos = con.execute(
        """
        SELECT id, tipo, entidad_id, version
        FROM eventos
        WHERE comunidad = ? AND id > ?
        ORDER BY id ASC
        """,
        (comunidad, int(cursor)),
    )
    items: list[dict] = []
    ultimo = int(cursor)
    for evento in eventos:
        ultimo = int(evento["id"])
        tipo = evento["tipo"]
        if tipo == "necesidad":
            fila = con.execute(
                "SELECT * FROM necesidades WHERE id = ? AND comunidad = ?",
                (evento["entidad_id"], comunidad),
            ).fetchone()
            if fila is not None and int(fila["version"]) == int(evento["version"]):
                items.append(_item_necesidad(con, fila, int(evento["id"])))
        elif tipo == "respuesta":
            fila = con.execute(
                """
                SELECT r.*
                FROM respuestas r
                JOIN necesidades n ON n.id = r.necesidad_id
                WHERE r.id = ? AND r.comunidad = ? AND n.comunidad = ?
                """,
                (evento["entidad_id"], comunidad, comunidad),
            ).fetchone()
            if fila is not None and int(fila["version"]) == int(evento["version"]):
                items.append(_item_respuesta(con, fila, int(evento["id"])))
        # 'retirada' y tipos desconocidos solo hacen avanzar el cursor.
        if len(items) >= lote:
            break
    siguiente = con.execute(
        "SELECT 1 FROM eventos WHERE comunidad = ? AND id > ? LIMIT 1",
        (comunidad, ultimo),
    ).fetchone()
    return {
        "novedades": items,
        "cursor": ultimo,
        "hay_mas": siguiente is not None,
    }
