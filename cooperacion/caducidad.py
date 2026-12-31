"""Caducidad fija desde la creación y limpieza determinista sin modelo.

Una solicitud vence a las ``COOPERACION_CADUCIDAD_HORAS`` de su creación
(24 h por defecto). Editar o responder no prorroga. Al vencer se bloquea y la
siguiente limpieza (en cada operación y al arrancar el servicio) borra en
cascada solicitud, respuestas y adjuntos. También se purgan huérfanos por si
un cierre abrupto dejara restos.
"""

from __future__ import annotations

import sqlite3

from .contrato import Configuracion


def calcular_caduca(creada: float, config: Configuracion) -> float:
    return float(creada) + float(config.caducidad_horas) * 3600.0


def purgar_huerfanos(con: sqlite3.Connection) -> dict:
    """Elimina respuestas y adjuntos sin solicitud viva; determinista."""
    respuestas = con.execute(
        """
        DELETE FROM respuestas
        WHERE NOT EXISTS (
            SELECT 1 FROM necesidades n WHERE n.id = respuestas.necesidad_id
        )
        """
    ).rowcount
    adjuntos = con.execute(
        """
        DELETE FROM adjuntos
        WHERE NOT EXISTS (
            SELECT 1 FROM necesidades n WHERE n.id = adjuntos.necesidad_id
        )
           OR (
               adjuntos.origen_tipo = 'respuesta'
               AND NOT EXISTS (
                   SELECT 1 FROM respuestas r WHERE r.id = adjuntos.origen_id
               )
           )
        """
    ).rowcount
    return {"respuestas_huerfanas": max(0, respuestas), "adjuntos_huerfanos": max(0, adjuntos)}


def mantener(con: sqlite3.Connection, ahora: float) -> dict:
    """Purga vencidas y huérfanos; no usa modelo ni notificaciones."""
    vencidas = con.execute(
        "SELECT id, comunidad, autor, version FROM necesidades WHERE caduca <= ?",
        (float(ahora),),
    ).fetchall()
    for fila in vencidas:
        con.execute("DELETE FROM necesidades WHERE id = ?", (fila["id"],))
        con.execute(
            """
            INSERT INTO eventos
                (comunidad, tipo, entidad_id, accion, version, creado)
            VALUES (?, 'retirada', ?, 'caducidad', ?, ?)
            """,
            (fila["comunidad"], fila["id"], fila["version"], float(ahora)),
        )
    ids_vencidas = [fila["id"] for fila in vencidas]
    reintentos = con.execute(
        "DELETE FROM claves_reintento WHERE caduca <= ?", (float(ahora),)
    ).rowcount
    if ids_vencidas:
        marcadores = ",".join("?" for _ in ids_vencidas)
        reintentos += con.execute(
            f"DELETE FROM claves_reintento WHERE entidad_id IN ({marcadores})",
            tuple(ids_vencidas),
        ).rowcount
    huerfanos = purgar_huerfanos(con)
    return {
        "solicitudes_purgadas": len(vencidas),
        "reintentos_purgados": max(0, reintentos),
        **huerfanos,
    }
