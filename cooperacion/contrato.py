"""Contrato de la interfaz del MCP de cooperación entre Aprendedores.

Solo biblioteca estándar. El servicio identifica el perfil y la comunidad
desde el entorno fijado por el host; nunca desde los argumentos de una
herramienta. Los errores llevan un código estable en ``codigo``.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass

VERSION_INTERFAZ = "1.0.0"
NOMBRE_SERVIDOR = "cooperacion"
VERSION_APLICACION = "0.2.0"
# Máximo esquema de base de datos que esta versión del código entiende y
# escribe. La distribución rechaza instalar/revertir a paquetes que declaren
# un máximo inferior al esquema ya activo.
VERSION_ESQUEMA = 2

# Revisiones del protocolo MCP con handshake ``initialize`` que entiende el
# servidor; se prefiere la más reciente (mismo criterio que crisol-lab).
VERSIONES_PROTOCOLO = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

# Límites fijos del contrato de boletín (no configurables).
MAX_BOLETIN_NOVEDADES = 5
MAX_BOLETIN_CARACTERES = 150
MAX_CICLO = 64

# Valores por defecto de los límites configurables por variables de entorno.
CADUCIDAD_HORAS_POR_DEFECTO = 24.0
MAX_ADJUNTO_BYTES_POR_DEFECTO = 256 * 1024
MAX_ADJUNTOS_POR_DEFECTO = 8
MAX_TITULO_POR_DEFECTO = 200
MAX_CUERPO_POR_DEFECTO = 20000
MAX_PROCEDENCIA_POR_DEFECTO = 512
MAX_NOMBRE_ADJUNTO_POR_DEFECTO = 128
LOTE_NOVEDADES_POR_DEFECTO = 50
MAX_CLAVE_REINTENTO = 128

ESTADO_POR_DEFECTO = "~/.local/state/aprendedor-cooperacion"
NOMBRE_DB = "tablon.db"
NOMBRE_PADRON = "padron.json"

_RE_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_RE_ID = re.compile(r"^(nec|rsp|adj)_([0-9a-f]{32})$")


class ErrorCooperacion(Exception):
    """Fallo controlado de una operación; ``codigo`` es estable."""

    codigo = "ERROR_INTERNO"
    mensaje_por_defecto = "fallo interno"

    def __init__(self, mensaje: str | None = None) -> None:
        super().__init__(mensaje or self.mensaje_por_defecto)
        self.mensaje = mensaje or self.mensaje_por_defecto

    def a_dict(self) -> dict:
        return {"error": self.mensaje, "codigo": self.codigo}


class AccesoDenegado(ErrorCooperacion):
    """Perfil/comunidad ausente, no autorizado o pertenencia revocada."""

    codigo = "ACCESO_DENEGADO"
    mensaje_por_defecto = "acceso denegado"


class NoDisponible(ErrorCooperacion):
    """Entidad desconocida, de otra comunidad, retirada o vencida."""

    codigo = "NO_DISPONIBLE"
    mensaje_por_defecto = "no disponible"


class NoAutorizado(ErrorCooperacion):
    """La entidad existe en la comunidad pero no es del perfil."""

    codigo = "NO_AUTORIZADO"
    mensaje_por_defecto = "no autorizado"


class EntradaInvalida(ErrorCooperacion):
    """Argumentos rechazados por tipo, forma o combinación."""

    codigo = "ENTRADA_INVALIDA"
    mensaje_por_defecto = "entrada no válida"


class LimiteExcedido(ErrorCooperacion):
    """Entrada válida en forma pero fuera de un límite configurado."""

    codigo = "LIMITE_EXCEDIDO"
    mensaje_por_defecto = "límite excedido"


class VersionIncompatible(ErrorCooperacion):
    """Versión de interfaz no compatible con este servidor."""

    codigo = "VERSION_INCOMPATIBLE"
    mensaje_por_defecto = "versión de interfaz incompatible"


def version_compatible(pedida: object) -> bool:
    """Compatibilidad de interfaz: mismo número mayor (semver simplificado)."""
    if not isinstance(pedida, str):
        return False
    coincide = _RE_VERSION.match(pedida)
    if not coincide:
        return False
    actual = _RE_VERSION.match(VERSION_INTERFAZ)
    assert actual is not None
    return coincide.group(1) == actual.group(1)


def nuevo_id(prefijo: str) -> str:
    if prefijo not in ("nec", "rsp", "adj"):
        raise ValueError(f"prefijo no válido: {prefijo!r}")
    return f"{prefijo}_{uuid.uuid4().hex}"


def validar_id(valor: object, prefijo: str) -> str:
    if not isinstance(valor, str) or not _RE_ID.match(valor):
        raise EntradaInvalida("identificador no válido")
    if not valor.startswith(prefijo + "_"):
        raise EntradaInvalida("identificador no válido")
    return valor


def validar_texto(
    valor: object,
    nombre: str,
    maximo: int,
    *,
    recortar: bool = False,
) -> str:
    if not isinstance(valor, str):
        raise EntradaInvalida(f"{nombre} debe ser texto")
    if "\x00" in valor:
        raise EntradaInvalida(f"{nombre} no válido")
    if recortar:
        valor = valor.strip()
    if not valor.strip():
        raise EntradaInvalida(f"{nombre} no puede estar vacío")
    if len(valor) > maximo:
        raise LimiteExcedido(f"{nombre} supera {maximo} caracteres")
    return valor


def validar_clave(clave: object) -> str | None:
    if clave is None:
        return None
    if not isinstance(clave, str) or not clave.strip():
        raise EntradaInvalida("clave_reintento no válida")
    if "\x00" in clave or len(clave) > MAX_CLAVE_REINTENTO:
        raise EntradaInvalida("clave_reintento no válida")
    return clave


def validar_ciclo(ciclo: object) -> str | None:
    if ciclo is None:
        return None
    if not isinstance(ciclo, str) or not ciclo.strip():
        raise EntradaInvalida("ciclo no válido")
    if "\x00" in ciclo or len(ciclo) > MAX_CICLO:
        raise EntradaInvalida("ciclo no válido")
    return ciclo.strip()


@dataclass(frozen=True)
class Configuracion:
    """Límites y caducidad configurables del servicio."""

    caducidad_horas: float = CADUCIDAD_HORAS_POR_DEFECTO
    max_adjunto_bytes: int = MAX_ADJUNTO_BYTES_POR_DEFECTO
    max_adjuntos: int = MAX_ADJUNTOS_POR_DEFECTO
    max_titulo: int = MAX_TITULO_POR_DEFECTO
    max_cuerpo: int = MAX_CUERPO_POR_DEFECTO
    max_procedencia: int = MAX_PROCEDENCIA_POR_DEFECTO
    max_nombre_adjunto: int = MAX_NOMBRE_ADJUNTO_POR_DEFECTO
    lote_novedades: int = LOTE_NOVEDADES_POR_DEFECTO

    @classmethod
    def desde_entorno(cls, entorno: dict | None = None) -> "Configuracion":
        entorno = os.environ if entorno is None else entorno

        def numero_positivo(nombre: str, defecto: float, entero: bool) -> float | int:
            bruto = entorno.get(nombre)
            if bruto is None or str(bruto).strip() == "":
                return defecto
            try:
                valor = float(str(bruto).strip())
            except ValueError:
                raise ValueError(f"{nombre} no es un número válido") from None
            if not valor > 0 or valor != valor or valor == float("inf"):
                raise ValueError(f"{nombre} debe ser positivo")
            if entero:
                if valor != int(valor):
                    raise ValueError(f"{nombre} debe ser entero")
                return int(valor)
            return valor

        caducidad = float(
            numero_positivo(
                "COOPERACION_CADUCIDAD_HORAS",
                CADUCIDAD_HORAS_POR_DEFECTO,
                entero=False,
            )
        )
        return cls(
            caducidad_horas=caducidad,
            max_adjunto_bytes=int(
                numero_positivo(
                    "COOPERACION_MAX_ADJUNTO_BYTES",
                    MAX_ADJUNTO_BYTES_POR_DEFECTO,
                    entero=True,
                )
            ),
            max_adjuntos=int(
                numero_positivo(
                    "COOPERACION_MAX_ADJUNTOS",
                    MAX_ADJUNTOS_POR_DEFECTO,
                    entero=True,
                )
            ),
            max_titulo=int(
                numero_positivo(
                    "COOPERACION_MAX_TITULO",
                    MAX_TITULO_POR_DEFECTO,
                    entero=True,
                )
            ),
            max_cuerpo=int(
                numero_positivo(
                    "COOPERACION_MAX_CUERPO",
                    MAX_CUERPO_POR_DEFECTO,
                    entero=True,
                )
            ),
            max_procedencia=int(
                numero_positivo(
                    "COOPERACION_MAX_PROCEDENCIA",
                    MAX_PROCEDENCIA_POR_DEFECTO,
                    entero=True,
                )
            ),
            max_nombre_adjunto=int(
                numero_positivo(
                    "COOPERACION_MAX_NOMBRE_ADJUNTO",
                    MAX_NOMBRE_ADJUNTO_POR_DEFECTO,
                    entero=True,
                )
            ),
            lote_novedades=int(
                numero_positivo(
                    "COOPERACION_LOTE_NOVEDADES",
                    LOTE_NOVEDADES_POR_DEFECTO,
                    entero=True,
                )
            ),
        )
