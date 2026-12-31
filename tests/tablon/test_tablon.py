"""C03 · tablón: autoría visible, edición del dueño, idempotencia y concurrencia."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from cooperacion.contrato import NoAutorizado, NoDisponible
from tests.apoyo import (
    Reloj,
    adjunto,
    contar,
    filas,
    montar,
)


def test_publicar_consultar_y_listar_con_autoria(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)

    publicada = ana.publicar_necesidad("Título", "Cuerpo de la necesidad")
    assert publicada["autor"] == "ana"
    assert publicada["version"] == 1
    assert publicada["caduca"] == 1000.0 + 24 * 3600
    assert publicada["reintento"] is False

    # Cualquier miembro lee sin haber respondido antes; autoría visible.
    consulta = beto.consultar_necesidad(publicada["id"])
    assert consulta["necesidad"]["autor"] == "ana"
    assert consulta["necesidad"]["titulo"] == "Título"
    assert consulta["respuestas"] == []

    listado = beto.listar_necesidades()["necesidades"]
    assert [n["id"] for n in listado] == [publicada["id"]]
    assert listado[0]["autor"] == "ana"
    assert listado[0]["respuestas"] == 0
    assert listado[0]["adjuntos"] == 0


def test_reintento_no_duplica_y_clave_es_por_perfil(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)

    primera = ana.publicar_necesidad(
        "t", "c", adjuntos=[adjunto("a.txt", b"uno")], clave_reintento="k1"
    )
    repetida = ana.publicar_necesidad(
        "otro título", "otro cuerpo", clave_reintento="k1"
    )
    assert repetida["id"] == primera["id"]
    assert repetida["reintento"] is True
    assert repetida["vigente"] is True
    assert contar(estado)["necesidades"] == 1
    assert contar(estado)["adjuntos"] == 1
    assert contar(estado)["eventos"] == 1

    # La misma clave en otro perfil no colisiona.
    de_beto = beto.publicar_necesidad("t", "c", clave_reintento="k1")
    assert de_beto["id"] != primera["id"]
    assert contar(estado)["necesidades"] == 2

    # Responder con clave repetida tampoco duplica.
    respuesta = beto.responder_necesidad(
        primera["id"], "solución", clave_reintento="rk"
    )
    repetida_r = beto.responder_necesidad(
        primera["id"], "solución distinta", clave_reintento="rk"
    )
    assert repetida_r["id"] == respuesta["id"]
    assert repetida_r["reintento"] is True
    assert contar(estado)["respuestas"] == 1

    # Editar con clave repetida no vuelve a incrementar la versión.
    editada = ana.editar_necesidad(
        primera["id"], cuerpo="cuerpo editado", clave_reintento="ek"
    )
    repetida_e = ana.editar_necesidad(
        primera["id"], cuerpo="otra cosa", clave_reintento="ek"
    )
    assert repetida_e["version"] == editada["version"] == 2
    assert repetida_e["reintento"] is True
    assert filas(estado, "SELECT cuerpo FROM necesidades WHERE id = ?", (primera["id"],))[0][
        "cuerpo"
    ] == "cuerpo editado"


def test_edicion_propietario_y_ajena(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(500.0)
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad("Original", "Cuerpo original")
    caduca_original = publicada["caduca"]

    with pytest.raises(NoAutorizado):
        beto.editar_necesidad(publicada["id"], titulo="Ajeno")
    with pytest.raises(NoAutorizado):
        beto.retirar_necesidad(publicada["id"])
    assert ana.consultar_necesidad(publicada["id"])["necesidad"]["titulo"] == "Original"

    reloj.avanzar(3600)
    editada = ana.editar_necesidad(publicada["id"], titulo="Nuevo", cuerpo="Cuerpo nuevo")
    assert editada["version"] == 2
    assert editada["caduca"] == caduca_original  # editar no prorroga
    consulta = beto.consultar_necesidad(publicada["id"])
    assert consulta["necesidad"]["titulo"] == "Nuevo"
    assert consulta["necesidad"]["version"] == 2

    # Responder tampoco prorroga la caducidad de la solicitud.
    reloj.avanzar(3600)
    beto.responder_necesidad(publicada["id"], "respuesta")
    assert ana.consultar_necesidad(publicada["id"])["necesidad"]["caduca"] == caduca_original


def test_dos_autores_responden_a_la_vez(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(
        estado,
        "ana",
        "c1",
        reloj,
        comunidades={"c1": ["ana", "beto", "carla"]},
    )
    beto = montar(estado, "beto", "c1", reloj)
    carla = montar(estado, "carla", "c1", reloj)
    publicada = ana.publicar_necesidad("¿Cómo?", "Necesito dos alternativas")

    with ThreadPoolExecutor(max_workers=2) as ejecutor:
        f1 = ejecutor.submit(
            beto.responder_necesidad,
            publicada["id"],
            "alternativa de beto",
            clave_reintento="b",
        )
        f2 = ejecutor.submit(
            carla.responder_necesidad,
            publicada["id"],
            "alternativa de carla",
            adjuntos=[adjunto("carla.txt", b"carla")],
            clave_reintento="c",
        )
        r1 = f1.result()
        r2 = f2.result()

    assert r1["id"] != r2["id"]
    assert {r1["autor"], r2["autor"]} == {"beto", "carla"}
    almacen = contar(estado)
    assert almacen["respuestas"] == 2
    assert almacen["adjuntos"] == 1
    assert almacen["respuestas_huerfanas"] == 0
    consulta = ana.consultar_necesidad(publicada["id"])
    assert len(consulta["respuestas"]) == 2
    assert {r["autor"] for r in consulta["respuestas"]} == {"beto", "carla"}


def test_responder_a_retirada_o_inexistente(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad("t", "c")
    ana.retirar_necesidad(publicada["id"])
    with pytest.raises(NoDisponible):
        beto.responder_necesidad(publicada["id"], "tarde")
    with pytest.raises(NoDisponible):
        beto.consultar_necesidad("nec_" + "0" * 32)
