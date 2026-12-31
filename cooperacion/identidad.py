"""Identidad del perfil y pertenencia vigente a la comunidad.

El host fija ``COOPERACION_PERFIL``, ``COOPERACION_COMUNIDAD`` y
``COOPERACION_ESTADO`` al lanzar el proceso. El padrón se lee entero y de
nuevo en **cada** operación: quitar un perfil del padrón revoca su acceso
de inmediato, incluso dentro de una sesión MCP ya abierta. Si falta perfil,
comunidad o padrón, o el padrón es ilegible, se deniega con un error genérico
sin revelar datos.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .contrato import (
    AccesoDenegado,
    Configuracion,
    ESTADO_POR_DEFECTO,
    NOMBRE_DB,
    NOMBRE_PADRON,
)

# El perfil conserva el patrón estricto de nombre simple.
_RE_NOMBRE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

# La comunidad es la identidad canónica legible del remoto de la wiki: ruta
# local (``/home/forja/wiki-comun.git``), remoto (``github.com/org/repo``) o
# ruta con unidad (``C:/...``). Se aceptan ``/``, ``:``, ``.``, ``_`` y ``-``
# además de alfanuméricos, con inicio alfanumérico o ``/`` y hasta 256
# caracteres. Se rechazan vacío, espacios, caracteres de control y longitudes
# mayores. No se normaliza: mayúsculas y barras cuentan para la comparación
# exacta como clave de espacio.
_MAX_COMUNIDAD = 256
_RE_COMUNIDAD = re.compile(r"[A-Za-z0-9/][A-Za-z0-9._:/-]{0,255}")


@dataclass(frozen=True)
class Identidad:
    """Identidad autenticada por el host; no viaja en argumentos de tools."""

    perfil: str | None
    comunidad: str | None
    estado: Path
    config: Configuracion

    @property
    def valida(self) -> bool:
        return bool(
            isinstance(self.perfil, str)
            and isinstance(self.comunidad, str)
            and _RE_NOMBRE.fullmatch(self.perfil)
            and len(self.comunidad) <= _MAX_COMUNIDAD
            and _RE_COMUNIDAD.fullmatch(self.comunidad)
        )


def resolver_identidad(
    entorno: dict | None = None,
    config: Configuracion | None = None,
) -> Identidad:
    """Lee la identidad fijada por el host; nunca lanza por datos ausentes."""
    entorno = os.environ if entorno is None else entorno
    perfil = entorno.get("COOPERACION_PERFIL")
    comunidad = entorno.get("COOPERACION_COMUNIDAD")
    estado_bruto = entorno.get("COOPERACION_ESTADO")
    if not estado_bruto or not str(estado_bruto).strip():
        estado_bruto = ESTADO_POR_DEFECTO
    estado = Path(os.path.expanduser(str(estado_bruto).strip()))
    return Identidad(
        perfil=perfil.strip() if isinstance(perfil, str) and perfil.strip() else None,
        comunidad=(
            comunidad.strip()
            if isinstance(comunidad, str) and comunidad.strip()
            else None
        ),
        estado=estado,
        config=config if config is not None else Configuracion(),
    )


class Padron:
    """Lectura del padrón ``padron.json`` sin caché entre operaciones."""

    def __init__(self, ruta: Path) -> None:
        self.ruta = Path(ruta)

    def leer(self) -> dict:
        try:
            with self.ruta.open("r", encoding="utf-8") as fichero:
                datos = json.load(fichero)
        except Exception:
            raise AccesoDenegado() from None
        if not isinstance(datos, dict):
            raise AccesoDenegado()
        comunidades = datos.get("comunidades")
        if not isinstance(comunidades, dict):
            raise AccesoDenegado()
        return datos

    def contiene(self, comunidad: str, perfil: str) -> bool:
        datos = self.leer()
        try:
            miembros = datos["comunidades"].get(comunidad)
            if not isinstance(miembros, list):
                return False
            return any(isinstance(m, str) and m == perfil for m in miembros)
        except Exception:
            return False

    def escribir(self, comunidades: dict[str, list[str]]) -> None:
        """Utilidad para el host y las pruebas; escribe de forma atómica."""
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        temporal = self.ruta.with_suffix(self.ruta.suffix + ".tmp")
        with temporal.open("w", encoding="utf-8") as fichero:
            json.dump({"comunidades": comunidades}, fichero, ensure_ascii=False)
            fichero.write("\n")
            fichero.flush()
            os.fsync(fichero.fileno())
        os.replace(temporal, self.ruta)


def ruta_db(identidad: Identidad) -> Path:
    return identidad.estado / NOMBRE_DB


def ruta_padron(identidad: Identidad) -> Path:
    return identidad.estado / NOMBRE_PADRON
