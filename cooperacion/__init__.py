"""MCP de cooperación entre Aprendedores: paquete de solo biblioteca estándar."""

from .contrato import NOMBRE_SERVIDOR, VERSION_APLICACION, VERSION_ESQUEMA, VERSION_INTERFAZ

__all__ = [
    "NOMBRE_SERVIDOR",
    "VERSION_APLICACION",
    "VERSION_ESQUEMA",
    "VERSION_INTERFAZ",
    "__version__",
]
__version__ = VERSION_APLICACION
