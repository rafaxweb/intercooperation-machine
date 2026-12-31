"""Servicio autenticado: resuelve identidad y pertenencia en cada operación.

El perfil y la comunidad provienen del host (``COOPERACION_PERFIL`` y
``COOPERACION_COMUNIDAD``) al construir el servicio. Ningún método público
acepta autor ni comunidad del cliente; si el perfil o la comunidad faltan,
si el padrón no se puede leer o el perfil ya no pertenece a la comunidad, la
operación se deniega con :class:`AccesoDenegado` antes de tocar la base.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable

from .contrato import (
    AccesoDenegado,
    Configuracion,
    ESTADO_POR_DEFECTO,
    NOMBRE_DB,
    NOMBRE_PADRON,
)
from .identidad import Identidad
from .tablon import Tablon


class ServicioCooperacion:
    def __init__(
        self,
        perfil: str | None,
        comunidad: str | None,
        estado: str | Path | None = None,
        *,
        config: Configuracion | None = None,
        reloj: Callable[[], float] = time.time,
    ) -> None:
        ruta_estado = (
            Path(os.path.expanduser(str(estado)))
            if estado is not None
            else Path(os.path.expanduser(ESTADO_POR_DEFECTO))
        )
        self.config = config if config is not None else Configuracion()
        self.identidad = Identidad(
            perfil=perfil.strip()
            if isinstance(perfil, str) and perfil.strip()
            else None,
            comunidad=comunidad.strip()
            if isinstance(comunidad, str) and comunidad.strip()
            else None,
            estado=ruta_estado,
            config=self.config,
        )
        self.padron = self.identidad.estado / NOMBRE_PADRON
        self.tablon = Tablon(
            self.identidad.estado / NOMBRE_DB, self.config, reloj=reloj
        )
        self._listo = False

    @classmethod
    def desde_entorno(
        cls,
        entorno: dict | None = None,
        *,
        config: Configuracion | None = None,
        reloj: Callable[[], float] = time.time,
    ) -> "ServicioCooperacion":
        entorno = os.environ if entorno is None else entorno
        config = config if config is not None else Configuracion()
        return cls(
            entorno.get("COOPERACION_PERFIL"),
            entorno.get("COOPERACION_COMUNIDAD"),
            entorno.get("COOPERACION_ESTADO") or ESTADO_POR_DEFECTO,
            config=config,
            reloj=reloj,
        )

    def _autorizar(self) -> tuple[str, str]:
        """Comprueba identidad y padrón frescos en cada operación."""
        if not self.identidad.valida:
            raise AccesoDenegado()
        assert self.identidad.comunidad is not None
        assert self.identidad.perfil is not None
        from .identidad import Padron  # local para no cachear instancias en pruebas

        padron = Padron(Path(self.padron))
        if not padron.contiene(self.identidad.comunidad, self.identidad.perfil):
            raise AccesoDenegado()
        if not self._listo:
            self.tablon.asegurar_inicializado()
            self._listo = True
        return self.identidad.comunidad, self.identidad.perfil

    def preparar(self) -> dict:
        """Arranque: verifica acceso y ejecuta la limpieza inicial sin modelo."""
        comunidad, perfil = self._autorizar()
        return {"comunidad": comunidad, "perfil": perfil, "listo": True}

    def mantenimiento(self) -> dict:
        self._autorizar()
        return self.tablon.mantener()

    # --- Operaciones ----------------------------------------------------

    def publicar_necesidad(
        self,
        titulo: object,
        cuerpo: object,
        adjuntos: object = None,
        clave_reintento: object = None,
    ) -> dict:
        comunidad, perfil = self._autorizar()
        return self.tablon.publicar_necesidad(
            comunidad,
            perfil,
            titulo,
            cuerpo,
            adjuntos=adjuntos,
            clave_reintento=clave_reintento,
        )

    def editar_necesidad(
        self,
        necesidad_id: object,
        titulo: object = None,
        cuerpo: object = None,
        clave_reintento: object = None,
    ) -> dict:
        comunidad, perfil = self._autorizar()
        return self.tablon.editar_necesidad(
            comunidad,
            perfil,
            necesidad_id,
            titulo=titulo,
            cuerpo=cuerpo,
            clave_reintento=clave_reintento,
        )

    def retirar_necesidad(
        self,
        necesidad_id: object,
        clave_reintento: object = None,
    ) -> dict:
        comunidad, perfil = self._autorizar()
        return self.tablon.retirar_necesidad(
            comunidad,
            perfil,
            necesidad_id,
            clave_reintento=clave_reintento,
        )

    def responder_necesidad(
        self,
        necesidad_id: object,
        cuerpo: object,
        adjuntos: object = None,
        clave_reintento: object = None,
    ) -> dict:
        comunidad, perfil = self._autorizar()
        return self.tablon.responder_necesidad(
            comunidad,
            perfil,
            necesidad_id,
            cuerpo,
            adjuntos=adjuntos,
            clave_reintento=clave_reintento,
        )

    def consultar_necesidad(self, necesidad_id: object) -> dict:
        comunidad, _ = self._autorizar()
        return self.tablon.consultar_necesidad(comunidad, necesidad_id)

    def listar_necesidades(self) -> dict:
        comunidad, _ = self._autorizar()
        return self.tablon.listar_necesidades(comunidad)

    def descargar_adjunto(self, adjunto_id: object) -> dict:
        comunidad, _ = self._autorizar()
        return self.tablon.descargar_adjunto(comunidad, adjunto_id)

    def consultar_novedades(
        self,
        cursor: object = 0,
        lote: object = None,
    ) -> dict:
        comunidad, _ = self._autorizar()
        return self.tablon.consultar_novedades(
            comunidad, cursor=cursor, lote=lote
        )

    def publicar_boletin(
        self,
        novedades: object,
        ciclo: object = None,
        clave_reintento: object = None,
    ) -> dict:
        comunidad, perfil = self._autorizar()
        return self.tablon.publicar_boletin(
            comunidad,
            perfil,
            novedades,
            ciclo=ciclo,
            clave_reintento=clave_reintento,
        )

    def consultar_boletines(self) -> dict:
        comunidad, _ = self._autorizar()
        return self.tablon.consultar_boletines(comunidad)
