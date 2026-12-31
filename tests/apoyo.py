"""Apoyo común de pruebas: reloj simulado, estado temporal y almacén."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path

from cooperacion.contrato import Configuracion
from cooperacion.identidad import Padron
from cooperacion.mcp import ServidorMCP
from cooperacion.servidor import ServicioCooperacion

RAIZ = Path(__file__).resolve().parent.parent


class Reloj:
    """Reloj de host controlado en segundos epoch."""

    def __init__(self, inicio: float = 1000.0) -> None:
        self.ahora = float(inicio)

    def __call__(self) -> float:
        return self.ahora

    def avanzar(self, segundos: float) -> None:
        self.ahora += float(segundos)

    def poner(self, valor: float) -> None:
        self.ahora = float(valor)


def escribir_padron(estado: Path, comunidades: dict[str, list[str]]) -> None:
    Padron(Path(estado) / "padron.json").escribir(comunidades)


def montar(
    estado: Path,
    perfil: str | None,
    comunidad: str | None,
    reloj: Reloj,
    *,
    config: Configuracion | None = None,
    comunidades: dict[str, list[str]] | None = None,
    preparar: bool = True,
) -> ServicioCooperacion:
    estado = Path(estado)
    if comunidades is not None:
        escribir_padron(estado, comunidades)
    servicio = ServicioCooperacion(
        perfil,
        comunidad,
        estado,
        config=config,
        reloj=reloj,
    )
    if preparar:
        servicio.preparar()
    return servicio


def montar_mcp(
    estado: Path,
    perfil: str | None,
    comunidad: str | None,
    reloj: Reloj,
    *,
    config: Configuracion | None = None,
    comunidades: dict[str, list[str]] | None = None,
) -> ServidorMCP:
    return ServidorMCP(
        montar(
            estado,
            perfil,
            comunidad,
            reloj,
            config=config,
            comunidades=comunidades,
        )
    )


def adjunto(
    nombre: str,
    datos: bytes,
    *,
    procedencia: str | None = None,
) -> dict:
    resultado = {
        "nombre": nombre,
        "contenido_base64": base64.b64encode(datos).decode("ascii"),
    }
    if procedencia is not None:
        resultado["procedencia"] = procedencia
    return resultado


def b64(datos: bytes) -> str:
    return base64.b64encode(datos).decode("ascii")


def conectar(estado: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(Path(estado) / "tablon.db"))
    con.row_factory = sqlite3.Row
    return con


def contar(estado: Path) -> dict[str, int]:
    con = conectar(estado)
    try:
        resultado: dict[str, int] = {}
        for tabla in (
            "necesidades",
            "respuestas",
            "adjuntos",
            "eventos",
            "claves_reintento",
            "boletines",
            "boletines_claves",
        ):
            resultado[tabla] = int(
                con.execute(f"SELECT COUNT(*) AS n FROM {tabla}").fetchone()["n"]
            )
        resultado["respuestas_huerfanas"] = int(
            con.execute(
                """
                SELECT COUNT(*) AS n FROM respuestas r
                WHERE NOT EXISTS (
                    SELECT 1 FROM necesidades n WHERE n.id = r.necesidad_id
                )
                """
            ).fetchone()["n"]
        )
        resultado["adjuntos_huerfanos"] = int(
            con.execute(
                """
                SELECT COUNT(*) AS n FROM adjuntos a
                WHERE NOT EXISTS (
                    SELECT 1 FROM necesidades n WHERE n.id = a.necesidad_id
                )
                OR (
                    a.origen_tipo = 'respuesta' AND NOT EXISTS (
                        SELECT 1 FROM respuestas r WHERE r.id = a.origen_id
                    )
                )
                """
            ).fetchone()["n"]
        )
        return resultado
    finally:
        con.close()


def filas(estado: Path, sql: str, parametros: tuple = ()) -> list[dict]:
    con = conectar(estado)
    try:
        return [dict(f) for f in con.execute(sql, parametros).fetchall()]
    finally:
        con.close()


def llamar(
    servidor: ServidorMCP,
    nombre: str,
    argumentos: dict | None = None,
    *,
    identificador: int = 1,
) -> tuple[dict, bool]:
    """Invoca tools/call y devuelve (datos_decodificados, isError)."""
    mensaje = {
        "jsonrpc": "2.0",
        "id": identificador,
        "method": "tools/call",
        "params": {"name": nombre, "arguments": argumentos or {}},
    }
    respuesta = servidor.manejar(mensaje)
    assert respuesta is not None
    resultado = respuesta["result"]
    texto = resultado["content"][0]["text"]
    return json.loads(texto), bool(resultado["isError"])


def inicializar(
    servidor: ServidorMCP,
    *,
    protocolo: str = "2025-11-25",
    identificador: int = 1,
    version_interfaz: str | None = None,
) -> dict:
    params: dict = {"protocolVersion": protocolo}
    if version_interfaz is not None:
        params["version_interfaz"] = version_interfaz
    respuesta = servidor.manejar(
        {
            "jsonrpc": "2.0",
            "id": identificador,
            "method": "initialize",
            "params": params,
        }
    )
    assert respuesta is not None
    return respuesta
