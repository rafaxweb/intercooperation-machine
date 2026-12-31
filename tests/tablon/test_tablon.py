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


def test_a04m_reintento_sobrevive_a_retirada_y_reinicio(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)

    primera = ana.publicar_necesidad(
        "t",
        "c",
        adjuntos=[adjunto("a.txt", b"uno")],
        clave_reintento="k-pub",
    )
    respuesta = beto.responder_necesidad(
        primera["id"],
        "respuesta",
        adjuntos=[adjunto("r.txt", b"dos")],
        clave_reintento="k-resp",
    )
    reloj.avanzar(3600)
    ana.retirar_necesidad(primera["id"])
    assert contar(estado)["necesidades"] == 0
    assert contar(estado)["respuestas"] == 0
    assert contar(estado)["adjuntos"] == 0

    # Reinicio real del servicio: la idempotencia no se pierde al retirar.
    ana_reiniciado = montar(estado, "ana", "c1", reloj)
    beto_reiniciado = montar(estado, "beto", "c1", reloj)
    repetida = ana_reiniciado.publicar_necesidad(
        "t",
        "c",
        adjuntos=[adjunto("otro.txt", b"tres")],
        clave_reintento="k-pub",
    )
    assert repetida["id"] == primera["id"]
    assert repetida["reintento"] is True
    assert repetida["vigente"] is False
    assert contar(estado)["necesidades"] == 0
    assert contar(estado)["adjuntos"] == 0
    assert ana_reiniciado.listar_necesidades()["necesidades"] == []

    # La idempotencia de la respuesta también se conserva y no recrea nada.
    repetida_r = beto_reiniciado.responder_necesidad(
        primera["id"],
        "otra",
        adjuntos=[adjunto("otro.txt", b"cuatro")],
        clave_reintento="k-resp",
    )
    assert repetida_r["id"] == respuesta["id"]
    assert repetida_r["reintento"] is True
    assert repetida_r["vigente"] is False
    assert contar(estado)["respuestas"] == 0
    assert contar(estado)["adjuntos"] == 0

    # Al vencer la caducidad original del contenido retirado, la caché se
    # purga y la clave puede reutilizarse para una publicación nueva.
    reloj.poner(primera["caduca"])
    nueva = ana_reiniciado.publicar_necesidad(
        "nueva", "contenido nuevo", clave_reintento="k-pub"
    )
    assert nueva["id"] != primera["id"]
    assert nueva["reintento"] is False
    assert "vigente" not in nueva


def test_reintento_tras_caducidad_no_devuelve_contenido_vencido(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)

    primera = ana.publicar_necesidad(
        "privada", "contenido vencido", clave_reintento="k-caduca"
    )
    respuesta = beto.responder_necesidad(
        primera["id"], "respuesta vencida", clave_reintento="rk-caduca"
    )
    assert contar(estado)["claves_reintento"] == 2

    reloj.poner(primera["caduca"])
    with pytest.raises(NoDisponible):
        ana.consultar_necesidad(primera["id"])
    # La limpieza de caducidad también purga la caché de reintentos.
    assert contar(estado)["claves_reintento"] == 0

    # Reintentar la clave caducada no devuelve el cuerpo viejo: se ejecuta de
    # nuevo como solicitud nueva y vigente.
    nueva = ana.publicar_necesidad(
        "nueva", "contenido nuevo", clave_reintento="k-caduca"
    )
    assert nueva["id"] != primera["id"]
    assert nueva["reintento"] is False
    assert nueva["cuerpo"] == "contenido nuevo"

    # Reintentar una respuesta vieja tras caducar tampoco devuelve su cuerpo.
    with pytest.raises(NoDisponible):
        beto.responder_necesidad(
            primera["id"], "otra", clave_reintento="rk-caduca"
        )
    assert respuesta["cuerpo"] == "respuesta vencida"
    assert contar(estado)["necesidades"] == 1
    assert contar(estado)["respuestas"] == 0


def test_reintento_aislado_por_comunidad(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    comunidades = {"c1": ["ana"], "c2": ["ana"]}
    en_c1 = montar(estado, "ana", "c1", reloj, comunidades=comunidades)
    publicada_c1 = en_c1.publicar_necesidad(
        "en c1", "texto de c1", clave_reintento="misma-clave"
    )

    # El mismo perfil se mueve a otra comunidad y repite la clave: debe
    # publicar en la comunidad nueva, no devolver el contenido de la anterior.
    en_c2 = montar(estado, "ana", "c2", reloj)
    publicada_c2 = en_c2.publicar_necesidad(
        "en c2", "texto de c2", clave_reintento="misma-clave"
    )
    assert publicada_c2["id"] != publicada_c1["id"]
    assert publicada_c2["reintento"] is False
    assert publicada_c2["cuerpo"] == "texto de c2"

    # Cada comunidad conserva su propio reintento.
    reintento_c1 = en_c1.publicar_necesidad(
        "otra vez", "otro texto", clave_reintento="misma-clave"
    )
    assert reintento_c1["id"] == publicada_c1["id"]
    assert reintento_c1["reintento"] is True
    assert reintento_c1["cuerpo"] == "texto de c1"
    reintento_c2 = en_c2.publicar_necesidad(
        "otra vez", "otro texto", clave_reintento="misma-clave"
    )
    assert reintento_c2["id"] == publicada_c2["id"]
    assert reintento_c2["reintento"] is True
    assert reintento_c2["cuerpo"] == "texto de c2"
    assert contar(estado)["necesidades"] == 2

    # No hay fuga entre comunidades al consultar.
    assert en_c1.listar_necesidades()["necesidades"][0]["id"] == publicada_c1["id"]
    assert en_c2.listar_necesidades()["necesidades"][0]["id"] == publicada_c2["id"]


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
