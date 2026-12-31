"""C06a · boletines: límites, comunidad, sustitución/retirada y reintentos."""

from __future__ import annotations

import pytest

from cooperacion.contrato import AccesoDenegado
from tests.apoyo import (
    Reloj,
    contar,
    filas,
    llamar,
    montar,
    montar_mcp,
)


def test_boletin_valido_limites_exactos_y_aislamiento(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    comunidades = {"c1": ["ana", "beto"], "c2": ["carla"]}
    ana = montar(estado, "ana", "c1", reloj, comunidades=comunidades)
    beto = montar(estado, "beto", "c1", reloj)
    carla = montar(estado, "carla", "c2", reloj)

    titulares = [str(i) * 150 for i in range(1, 6)]
    resultado = ana.publicar_boletin(titulares, ciclo="2026-01", clave_reintento="b1")
    assert resultado["aplicado"] is True
    assert resultado["retirado"] is False
    assert resultado["reintento"] is False
    assert resultado["version"] == 1
    assert resultado["boletin"]["autor"] == "ana"
    assert resultado["boletin"]["novedades"] == titulares
    assert resultado["boletin"]["ciclo"] == "2026-01"

    # Contenido por comunidad y lectura por cualquier miembro.
    vistos = beto.consultar_boletines()["boletines"]
    assert len(vistos) == 1
    assert vistos[0]["autor"] == "ana"
    assert vistos[0]["novedades"] == titulares
    assert carla.consultar_boletines()["boletines"] == []

    # La misma autora en otra comunidad no se mezcla: no pertenece a c2.
    ana_c2 = montar(estado, "ana", "c2", reloj, preparar=False)
    with pytest.raises(AccesoDenegado):
        ana_c2.publicar_boletin(["no permitido"])
    assert carla.consultar_boletines()["boletines"] == []


def test_a04n_rechazos_sin_mutacion_ni_clave_consumida(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    servidor = montar_mcp(
        estado,
        "ana",
        "c1",
        reloj,
        comunidades={"c1": ["ana", "beto"]},
    )
    antes = contar(estado)
    casos = [
        {"novedades": ["1", "2", "3", "4", "5", "6"], "clave_reintento": "mala"},
        {"novedades": ["x" * 151], "clave_reintento": "mala"},
        {"novedades": "no-es-lista", "clave_reintento": "mala"},
        {"novedades": [""], "clave_reintento": "mala"},
        {"novedades": [123], "clave_reintento": "mala"},
        {"novedades": ["ok"], "adjuntos": [{"nombre": "a", "contenido_base64": "MQ=="}], "clave_reintento": "mala"},
    ]
    for numero, argumentos in enumerate(casos):
        datos, es_error = llamar(servidor, "publicar_boletin", argumentos, identificador=numero + 1)
        assert es_error is True, datos
        assert datos["codigo"] in {"ENTRADA_INVALIDA", "LIMITE_EXCEDIDO"}
    despues = contar(estado)
    assert despues["boletines"] == antes["boletines"] == 0
    assert despues["boletines_claves"] == antes["boletines_claves"] == 0

    # La clave rechazada no se consumió: el siguiente uso válido funciona.
    datos, es_error = llamar(
        servidor,
        "publicar_boletin",
        {"novedades": ["titular válido"], "clave_reintento": "mala"},
    )
    assert not es_error
    assert datos["aplicado"] is True
    assert contar(estado)["boletines"] == 1


def test_a04n_sobrevive_24h_sustituye_y_retira_sin_historial(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(5000.0)
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad("t", "c")

    v1 = ana.publicar_boletin(["titular uno"], ciclo="2026-01", clave_reintento="k1")
    assert v1["version"] == 1

    # Pasan 24 h o más: la solicitud caduca, el boletín sigue visible.
    reloj.avanzar(25 * 3600)
    assert beto.consultar_boletines()["boletines"][0]["novedades"] == ["titular uno"]
    with pytest.raises(Exception) as exc_need:
        beto.consultar_necesidad(publicada["id"])
    assert getattr(exc_need.value, "codigo", None) == "NO_DISPONIBLE"

    # Segunda revisión: sustituye sin acumularse.
    v2 = ana.publicar_boletin(["titular dos", "titular tres"], ciclo="2026-02", clave_reintento="k2")
    assert v2["version"] == 2
    visibles = beto.consultar_boletines()["boletines"]
    assert len(visibles) == 1
    assert visibles[0]["novedades"] == ["titular dos", "titular tres"]
    assert visibles[0]["version"] == 2
    assert contar(estado)["boletines"] == 1

    # Reintento antiguo (misma clave de v1) no restaura el anterior.
    reintento = ana.publicar_boletin(["titular uno"], ciclo="2026-01", clave_reintento="k1")
    assert reintento["reintento"] is True
    assert reintento["aplicado"] is False
    assert reintento["boletin"]["version"] == 2
    assert reintento["boletin"]["novedades"] == ["titular dos", "titular tres"]
    assert beto.consultar_boletines()["boletines"][0]["version"] == 2

    # Revisión sin novedades: retirada silenciosa y sin acumulación.
    retirada = ana.publicar_boletin([], ciclo="2026-03", clave_reintento="k3")
    assert retirada["aplicado"] is True
    assert retirada["retirado"] is True
    assert retirada["boletin"] is None
    assert beto.consultar_boletines()["boletines"] == []
    assert contar(estado)["boletines"] == 0
    assert filas(estado, "SELECT autor FROM boletines") == []

    # Un reintento antiguo tampoco resucita el boletín retirado.
    reintento_viejo = ana.publicar_boletin(["titular dos"], ciclo="2026-02", clave_reintento="k2")
    assert reintento_viejo["reintento"] is True
    assert reintento_viejo["boletin"] is None
    assert beto.consultar_boletines()["boletines"] == []

    # Publicar de nuevo tras la retirada sigue incrementando la versión.
    v4 = ana.publicar_boletin(["titular cuatro"], clave_reintento="k4")
    assert v4["version"] == 4
    assert beto.consultar_boletines()["boletines"][0]["novedades"] == ["titular cuatro"]


def test_boletin_no_inicia_detalles_ni_genera_eventos(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    antes = contar(estado)
    ana.publicar_boletin(["novedad transferible"])
    beto.consultar_boletines()
    assert ana.consultar_novedades(cursor=0)["novedades"] == []
    despues = contar(estado)
    for tabla in ("necesidades", "respuestas", "adjuntos", "eventos"):
        assert despues[tabla] == antes[tabla] == 0
    # Solo una petición expresa inicia el intercambio de detalles.
    detalle = ana.publicar_necesidad("Detalles de la novedad", "Pido profundizar")
    assert contar(estado)["necesidades"] == 1
    assert beto.consultar_necesidad(detalle["id"])["necesidad"]["autor"] == "ana"
