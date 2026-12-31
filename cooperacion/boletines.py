"""Boletín quincenal: un solo boletín vigente por autor y comunidad.

Hasta 5 titulares concretos de hasta 150 caracteres, sin adjuntos. Publicar
sustituye el boletín anterior; una lista vacía lo retira. No caduca a 24 h ni
acumula historial visible. Las claves de reintento impiden duplicar y evitan
que un reintento antiguo restaure un boletín ya sustituido o retirado.
"""

from __future__ import annotations

import json
import sqlite3

from .contrato import (
    EntradaInvalida,
    LimiteExcedido,
    MAX_BOLETIN_CARACTERES,
    MAX_BOLETIN_NOVEDADES,
    validar_ciclo,
)


def validar_novedades(novedades: object) -> list[str]:
    if not isinstance(novedades, list):
        raise EntradaInvalida("novedades debe ser una lista")
    if len(novedades) > MAX_BOLETIN_NOVEDADES:
        raise LimiteExcedido(
            f"el boletín admite hasta {MAX_BOLETIN_NOVEDADES} novedades"
        )
    limpias: list[str] = []
    for elemento in novedades:
        if not isinstance(elemento, str):
            raise EntradaInvalida("cada novedad debe ser texto")
        if "\x00" in elemento or not elemento.strip():
            raise EntradaInvalida("novedad no válida")
        if len(elemento) > MAX_BOLETIN_CARACTERES:
            raise LimiteExcedido(
                f"cada novedad admite hasta {MAX_BOLETIN_CARACTERES} caracteres"
            )
        limpias.append(elemento.strip())
    return limpias


def _fila_a_dict(fila: sqlite3.Row) -> dict:
    return {
        "autor": fila["autor"],
        "novedades": json.loads(fila["novedades"]),
        "ciclo": fila["ciclo"],
        "version": fila["version"],
        "actualizado": fila["actualizado"],
    }


def obtener_boletin(
    con: sqlite3.Connection, *, comunidad: str, autor: str
) -> dict | None:
    fila = con.execute(
        "SELECT * FROM boletines WHERE comunidad = ? AND autor = ?",
        (comunidad, autor),
    ).fetchone()
    return _fila_a_dict(fila) if fila is not None else None


def _siguiente_version(
    con: sqlite3.Connection, *, comunidad: str, autor: str
) -> int:
    fila = con.execute(
        "SELECT ultima FROM boletines_versiones WHERE comunidad = ? AND autor = ?",
        (comunidad, autor),
    ).fetchone()
    version = (int(fila["ultima"]) + 1) if fila is not None else 1
    if fila is None:
        con.execute(
            "INSERT INTO boletines_versiones (comunidad, autor, ultima) VALUES (?, ?, ?)",
            (comunidad, autor, version),
        )
    else:
        con.execute(
            "UPDATE boletines_versiones SET ultima = ? WHERE comunidad = ? AND autor = ?",
            (version, comunidad, autor),
        )
    return version


def publicar_boletin(
    con: sqlite3.Connection,
    *,
    comunidad: str,
    autor: str,
    novedades: list[str],
    ciclo: str | None,
    clave: str | None,
    ahora: float,
) -> dict:
    """Sustituye o retira el boletín del autor; ya validado por el llamador."""
    if clave is not None:
        usada = con.execute(
            """
            SELECT 1 FROM boletines_claves
            WHERE comunidad = ? AND autor = ? AND clave = ?
            """,
            (comunidad, autor, clave),
        ).fetchone()
        if usada is not None:
            # Reintento: nunca muta ni restaura contenido anterior.
            actual = obtener_boletin(con, comunidad=comunidad, autor=autor)
            return {
                "reintento": True,
                "aplicado": False,
                "retirado": actual is None,
                "version": actual["version"] if actual else None,
                "boletin": actual,
            }
    version = _siguiente_version(con, comunidad=comunidad, autor=autor)
    if clave is not None:
        con.execute(
            """
            INSERT INTO boletines_claves (comunidad, autor, clave, creado)
            VALUES (?, ?, ?, ?)
            """,
            (comunidad, autor, clave, float(ahora)),
        )
    if not novedades:
        con.execute(
            "DELETE FROM boletines WHERE comunidad = ? AND autor = ?",
            (comunidad, autor),
        )
        return {
            "reintento": False,
            "aplicado": True,
            "retirado": True,
            "version": version,
            "boletin": None,
        }
    con.execute(
        """
        INSERT INTO boletines (comunidad, autor, ciclo, novedades, version, actualizado)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(comunidad, autor) DO UPDATE SET
            ciclo = excluded.ciclo,
            novedades = excluded.novedades,
            version = excluded.version,
            actualizado = excluded.actualizado
        """,
        (
            comunidad,
            autor,
            ciclo,
            json.dumps(novedades, ensure_ascii=False),
            version,
            float(ahora),
        ),
    )
    actual = obtener_boletin(con, comunidad=comunidad, autor=autor)
    return {
        "reintento": False,
        "aplicado": True,
        "retirado": False,
        "version": version,
        "boletin": actual,
    }


def consultar_boletines(con: sqlite3.Connection, *, comunidad: str) -> list[dict]:
    filas = con.execute(
        "SELECT * FROM boletines WHERE comunidad = ? ORDER BY autor ASC",
        (comunidad,),
    ).fetchall()
    return [_fila_a_dict(fila) for fila in filas]


def validar_parametros_boletin(
    novedades: object, ciclo: object
) -> tuple[list[str], str | None]:
    return validar_novedades(novedades), validar_ciclo(ciclo)
