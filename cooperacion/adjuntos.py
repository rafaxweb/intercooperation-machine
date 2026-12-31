"""Adjuntos inertes: bytes, huella SHA-256, procedencia y descarga explícita.

El servidor nunca abre enlaces, ejecuta contenido ni resuelve rutas del host.
El nombre es solo una etiqueta: se rechazan separadores de ruta. La descarga
se pide siempre de forma explícita con :func:`obtener_adjunto`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import sqlite3

from .contrato import (
    Configuracion,
    EntradaInvalida,
    ErrorCooperacion,
    LimiteExcedido,
    nuevo_id,
)


def _validar_nombre(valor: object, maximo: int) -> str:
    if not isinstance(valor, str):
        raise EntradaInvalida("nombre de adjunto no válido")
    nombre = valor.strip()
    if not nombre:
        raise EntradaInvalida("nombre de adjunto no válido")
    if len(nombre) > maximo:
        raise LimiteExcedido(f"nombre de adjunto supera {maximo} caracteres")
    if (
        "\x00" in nombre
        or "/" in nombre
        or "\\" in nombre
        or nombre in (".", "..")
        or any(ord(c) < 32 for c in nombre)
    ):
        raise EntradaInvalida("nombre de adjunto no válido")
    return nombre


def _validar_procedencia(valor: object, maximo: int) -> str:
    if valor is None:
        return ""
    if not isinstance(valor, str):
        raise EntradaInvalida("procedencia no válida")
    if "\x00" in valor:
        raise EntradaInvalida("procedencia no válida")
    if len(valor) > maximo:
        raise LimiteExcedido(f"procedencia supera {maximo} caracteres")
    return valor


def preparar_adjuntos(adjuntos: object, config: Configuracion) -> list[dict]:
    """Valida y decodifica todos los adjuntos antes de tocar la base.

    Un solo fallo rechaza el lote completo: así no quedan adjuntos parciales.
    """
    if adjuntos is None:
        return []
    if not isinstance(adjuntos, list):
        raise EntradaInvalida("adjuntos debe ser una lista")
    if len(adjuntos) > config.max_adjuntos:
        raise LimiteExcedido(f"como máximo {config.max_adjuntos} adjuntos")
    preparados: list[dict] = []
    max_codificado = 4 * ((config.max_adjunto_bytes + 2) // 3)
    for elemento in adjuntos:
        if not isinstance(elemento, dict):
            raise EntradaInvalida("adjunto no válido")
        claves = set(elemento)
        if not {"nombre", "contenido_base64"}.issubset(claves) or not claves.issubset(
            {"nombre", "contenido_base64", "procedencia"}
        ):
            raise EntradaInvalida("adjunto no válido")
        nombre = _validar_nombre(elemento["nombre"], config.max_nombre_adjunto)
        contenido = elemento["contenido_base64"]
        if not isinstance(contenido, str):
            raise EntradaInvalida("contenido_base64 no válido")
        if len(contenido) > max_codificado:
            raise LimiteExcedido(
                f"adjunto supera {config.max_adjunto_bytes} bytes"
            )
        try:
            datos = base64.b64decode(contenido.encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            raise EntradaInvalida("contenido_base64 no válido") from None
        if len(datos) > config.max_adjunto_bytes:
            raise LimiteExcedido(
                f"adjunto supera {config.max_adjunto_bytes} bytes"
            )
        preparados.append(
            {
                "nombre": nombre,
                "datos": datos,
                "huella": hashlib.sha256(datos).hexdigest(),
                "procedencia": _validar_procedencia(
                    elemento.get("procedencia"), config.max_procedencia
                ),
            }
        )
    return preparados


def meta_fila(fila: sqlite3.Row) -> dict:
    return {
        "id": fila["id"],
        "nombre": fila["nombre"],
        "huella": fila["huella"],
        "bytes": len(fila["bytes"]),
        "autor": fila["autor"],
        "procedencia": fila["procedencia"],
        "origen_tipo": fila["origen_tipo"],
        "origen_id": fila["origen_id"],
        "necesidad_id": fila["necesidad_id"],
        "creado": fila["creado"],
    }


def insertar_adjuntos(
    con: sqlite3.Connection,
    *,
    comunidad: str,
    necesidad_id: str,
    origen_tipo: str,
    origen_id: str,
    autor: str,
    preparados: list[dict],
    creado: float,
) -> list[dict]:
    metadatos: list[dict] = []
    for preparado in preparados:
        identificador = nuevo_id("adj")
        con.execute(
            """
            INSERT INTO adjuntos
                (id, comunidad, necesidad_id, origen_tipo, origen_id, nombre,
                 bytes, huella, autor, procedencia, creado)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                identificador,
                comunidad,
                necesidad_id,
                origen_tipo,
                origen_id,
                preparado["nombre"],
                sqlite3.Binary(preparado["datos"]),
                preparado["huella"],
                autor,
                preparado["procedencia"],
                creado,
            ),
        )
        fila = con.execute(
            "SELECT * FROM adjuntos WHERE id = ?", (identificador,)
        ).fetchone()
        metadatos.append(meta_fila(fila))
    return metadatos


def adjuntos_de(
    con: sqlite3.Connection,
    *,
    comunidad: str,
    origen_tipo: str,
    origen_id: str,
) -> list[dict]:
    filas = con.execute(
        """
        SELECT * FROM adjuntos
        WHERE comunidad = ? AND origen_tipo = ? AND origen_id = ?
        ORDER BY rowid ASC
        """,
        (comunidad, origen_tipo, origen_id),
    ).fetchall()
    return [meta_fila(fila) for fila in filas]


def obtener_adjunto(
    con: sqlite3.Connection,
    *,
    comunidad: str,
    adjunto_id: str,
) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM adjuntos WHERE id = ? AND comunidad = ?",
        (adjunto_id, comunidad),
    ).fetchone()


def descargar_adjunto(fila: sqlite3.Row) -> dict:
    datos = bytes(fila["bytes"])
    huella = hashlib.sha256(datos).hexdigest()
    if huella != fila["huella"]:
        raise ErrorCooperacion("adjunto corrupto")
    resultado = meta_fila(fila)
    resultado["contenido_base64"] = base64.b64encode(datos).decode("ascii")
    return resultado
