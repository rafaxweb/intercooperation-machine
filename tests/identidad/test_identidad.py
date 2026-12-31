"""C02 · identidad y pertenencia resueltas por el host en cada operación."""

from __future__ import annotations

import pytest

from cooperacion.contrato import AccesoDenegado, NoDisponible
from cooperacion.identidad import Padron
from cooperacion.servidor import ServicioCooperacion
from tests.apoyo import (
    Reloj,
    adjunto,
    escribir_padron,
    llamar,
    montar,
    montar_mcp,
)


def test_sin_perfil_comunidad_o_padron_deniega_sin_datos(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    escribir_padron(estado, {"c1": ["ana"]})
    for perfil, comunidad in ((None, "c1"), ("ana", None), ("", "c1"), ("ana", "")):
        servicio = ServicioCooperacion(perfil, comunidad, estado, reloj=reloj)
        with pytest.raises(AccesoDenegado) as exc:
            servicio.consultar_novedades()
        assert exc.value.codigo == "ACCESO_DENEGADO"
        assert str(exc.value) == "acceso denegado"
        with pytest.raises(AccesoDenegado):
            servicio.publicar_necesidad("t", "c")
        assert not (estado / "tablon.db").exists()
    servicio_sin_padron = ServicioCooperacion(
        "ana", "c1", tmp_path / "sin-padron", reloj=reloj
    )
    with pytest.raises(AccesoDenegado):
        servicio_sin_padron.consultar_boletines()
    assert not (tmp_path / "sin-padron" / "tablon.db").exists()


def test_padron_ilegible_o_perfil_de_otra_comunidad_deniega(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    (estado / "padron.json").write_text("{no es json", encoding="utf-8")
    reloj = Reloj()
    servicio = ServicioCooperacion("ana", "c1", estado, reloj=reloj)
    with pytest.raises(AccesoDenegado):
        servicio.consultar_novedades()

    escribir_padron(estado, {"c1": ["ana"], "c2": ["carla"]})
    carla = montar(estado, "carla", "c1", reloj, preparar=False)
    with pytest.raises(AccesoDenegado):
        carla.consultar_novedades()
    dora = montar(estado, "dora", "c1", reloj, preparar=False)
    with pytest.raises(AccesoDenegado):
        dora.publicar_necesidad("t", "c")


def test_a04j_revocacion_en_sesion_y_acceso_directo(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    comunidades = {"comun-wiki": ["ana", "beto"], "comun-otra": ["carla"]}
    ana = montar(estado, "ana", "comun-wiki", reloj, comunidades=comunidades)
    beto = montar(estado, "beto", "comun-wiki", reloj)
    carla = montar(estado, "carla", "comun-otra", reloj)

    publicada = ana.publicar_necesidad(
        "Necesidad compartida",
        "Detalle",
        adjuntos=[adjunto("skill.md", b"contenido")],
        clave_reintento="pub-1",
    )
    necesidad_id = publicada["id"]
    adjunto_id = publicada["adjuntos"][0]["id"]

    # Dos perfiles de la misma comunidad cooperan sin alta adicional.
    consulta = beto.consultar_necesidad(necesidad_id)
    assert consulta["necesidad"]["autor"] == "ana"
    respuesta = beto.responder_necesidad(necesidad_id, "Alternativa de beto")
    assert respuesta["autor"] == "beto"
    assert len(ana.consultar_necesidad(necesidad_id)["respuestas"]) == 1

    # El tercero de otra comunidad no puede leer ni responder ni descargar.
    for llamada in (
        lambda: carla.consultar_necesidad(necesidad_id),
        lambda: carla.responder_necesidad(necesidad_id, "intrusión"),
        lambda: carla.descargar_adjunto(adjunto_id),
    ):
        with pytest.raises(NoDisponible):
            llamada()
    assert carla.listar_necesidades() == {"necesidades": []}
    assert len(ana.consultar_necesidad(necesidad_id)["respuestas"]) == 1

    # Otro miembro lee pero no puede editar la solicitud ajena.
    with pytest.raises(Exception) as exc_ajena:
        beto.editar_necesidad(necesidad_id, cuerpo="edición ajena")
    assert getattr(exc_ajena.value, "codigo", None) == "NO_AUTORIZADO"
    assert ana.consultar_necesidad(necesidad_id)["necesidad"]["cuerpo"] == "Detalle"

    # Revocar a beto en el padrón degrada al siguiente uso, en la misma sesión.
    comunidades["comun-wiki"] = ["ana"]
    escribir_padron(estado, comunidades)
    for llamada in (
        lambda: beto.consultar_necesidad(necesidad_id),
        lambda: beto.responder_necesidad(necesidad_id, "y otra"),
        lambda: beto.consultar_novedades(),
        lambda: beto.publicar_necesidad("t", "c"),
        lambda: beto.consultar_boletines(),
    ):
        with pytest.raises(AccesoDenegado):
            llamada()
    # Ana sigue operando y no aparecen respuestas duplicadas ni edición ajena.
    assert len(ana.consultar_necesidad(necesidad_id)["respuestas"]) == 1
    assert ana.consultar_necesidad(necesidad_id)["necesidad"]["cuerpo"] == "Detalle"

    # Al devolverlo al padrón recupera el acceso (misma wiki por pertenencia).
    comunidades["comun-wiki"] = ["ana", "beto"]
    escribir_padron(estado, comunidades)
    assert beto.consultar_necesidad(necesidad_id)["necesidad"]["id"] == necesidad_id


def test_autor_comunidad_del_cliente_se_rechazan(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    servidor_ana = montar_mcp(
        estado,
        "ana",
        "c1",
        reloj,
        comunidades={"c1": ["ana", "beto"]},
    )
    datos, es_error = llamar(
        servidor_ana,
        "publicar_necesidad",
        {"titulo": "t", "cuerpo": "c", "autor": "beto"},
    )
    assert es_error and datos["codigo"] == "ENTRADA_INVALIDA"
    datos, es_error = llamar(
        servidor_ana,
        "publicar_necesidad",
        {"titulo": "t", "cuerpo": "c", "comunidad": "c2"},
    )
    assert es_error and datos["codigo"] == "ENTRADA_INVALIDA"

    # La autoría sale del host, nunca del cliente.
    datos, es_error = llamar(
        servidor_ana,
        "publicar_necesidad",
        {"titulo": "t", "cuerpo": "c"},
    )
    assert not es_error
    assert datos["autor"] == "ana"

    servidor_beto = montar_mcp(estado, "beto", "c1", reloj)
    datos, es_error = llamar(
        servidor_beto,
        "responder_necesidad",
        {"necesidad_id": datos["id"], "cuerpo": "r", "autor": "carla"},
    )
    assert es_error and datos["codigo"] == "ENTRADA_INVALIDA"


def test_servicio_desde_entorno_ignora_identidad_no_autorizada(tmp_path):
    estado = tmp_path / "estado"
    escribir_padron(estado, {"c1": ["ana"]})
    servicio = ServicioCooperacion.desde_entorno(
        {
            "COOPERACION_PERFIL": "beto",
            "COOPERACION_COMUNIDAD": "c1",
            "COOPERACION_ESTADO": str(estado),
        }
    )
    with pytest.raises(AccesoDenegado):
        servicio.preparar()
    # Padron no caduca en memoria: si se concede después, el servicio lo ve.
    Padron(estado / "padron.json").escribir({"c1": ["ana", "beto"]})
    assert servicio.preparar()["perfil"] == "beto"
