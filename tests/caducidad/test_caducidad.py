"""C05 · caducidad fija de 24 h, retirada del dueño y purga en cascada."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import sqlite3
import time

import pytest

from cooperacion.contrato import Configuracion, NoAutorizado, NoDisponible
from cooperacion.servidor import ServicioCooperacion
from tests.apoyo import (
    Reloj,
    adjunto,
    contar,
    montar,
)


def test_caducidad_fija_24h_bloquea_y_purga_en_cascada(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad(
        "t", "c", adjuntos=[adjunto("a.txt", b"ana")]
    )
    necesidad_id = publicada["id"]
    assert publicada["caduca"] == 1000.0 + 24 * 3600
    beto.responder_necesidad(
        necesidad_id,
        "respuesta",
        adjuntos=[adjunto("r.txt", b"beto")],
    )
    assert contar(estado)["adjuntos"] == 2

    # Editar y responder no prorrogan la caducidad.
    reloj.avanzar(3600)
    ana.editar_necesidad(necesidad_id, cuerpo="editado")
    reloj.avanzar(3600)
    beto.responder_necesidad(necesidad_id, "otra respuesta")
    consulta = ana.consultar_necesidad(necesidad_id)
    assert consulta["necesidad"]["caduca"] == 1000.0 + 24 * 3600
    assert len(consulta["respuestas"]) == 2

    # Un segundo antes sigue vigente.
    reloj.poner(1000.0 + 24 * 3600 - 1)
    assert ana.consultar_necesidad(necesidad_id)["necesidad"]["id"] == necesidad_id

    # Al cumplir 24 h queda bloqueada y la limpieza determinista la borra
    # con respuestas y adjuntos.
    reloj.poner(1000.0 + 24 * 3600)
    with pytest.raises(NoDisponible):
        ana.consultar_necesidad(necesidad_id)
    with pytest.raises(NoDisponible):
        beto.responder_necesidad(necesidad_id, "fuera de plazo")
    almacen = contar(estado)
    assert almacen["necesidades"] == 0
    assert almacen["respuestas"] == 0
    assert almacen["adjuntos"] == 0
    assert almacen["respuestas_huerfanas"] == 0
    assert almacen["adjuntos_huerfanos"] == 0


def test_caducidad_configurable_y_arranque_purga(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(2000.0)
    config = Configuracion(caducidad_horas=0.5)
    ana = montar(
        estado,
        "ana",
        "c1",
        reloj,
        config=config,
        comunidades={"c1": ["ana", "beto"]},
    )
    beto = montar(estado, "beto", "c1", reloj, config=config)
    publicada = ana.publicar_necesidad("t", "c", adjuntos=[adjunto("a", b"1")])
    assert publicada["caduca"] == 2000.0 + 1800.0
    beto.responder_necesidad(
        publicada["id"], "r", adjuntos=[adjunto("b", b"2")]
    )

    # Reinicio del servicio pasadas 24 h (o su equivalente configurado):
    # el arranque purga antes de atender ninguna consulta.
    reloj.avanzar(24 * 3600)
    reiniciado = ServicioCooperacion("ana", "c1", estado, config=config, reloj=reloj)
    reiniciado.preparar()
    almacen = contar(estado)
    assert almacen["necesidades"] == 0
    assert almacen["respuestas"] == 0
    assert almacen["adjuntos"] == 0
    assert almacen["adjuntos_huerfanos"] == 0


def test_respuesta_esperando_bloqueo_no_se_acepta_tras_vencer(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    comunidades = {"c1": ["ana", "beto"]}
    ana = montar(estado, "ana", "c1", reloj, comunidades=comunidades)
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad("t", "c")

    # Otra conexión retiene BEGIN IMMEDIATE: la respuesta queda esperando el
    # bloqueo mientras el reloj cruza la caducidad. La vigencia debe medirse
    # con el reloj efectivo dentro de la transacción, no antes de esperar.
    con = sqlite3.connect(
        str(estado / "tablon.db"), timeout=10, isolation_level=None
    )
    con.execute("BEGIN IMMEDIATE")
    try:
        with ThreadPoolExecutor(max_workers=1) as ejecutor:
            futuro = ejecutor.submit(
                beto.responder_necesidad,
                publicada["id"],
                "respuesta tardía",
                clave_reintento="r-bloqueo",
            )
            limite = time.monotonic() + 2.0
            while not futuro.running() and time.monotonic() < limite:
                time.sleep(0.01)
            time.sleep(0.4)
            assert not futuro.done()
            reloj.poner(publicada["caduca"])
            con.execute("COMMIT")
            with pytest.raises(NoDisponible):
                futuro.result(timeout=10)
    finally:
        con.close()

    almacen = contar(estado)
    assert almacen["necesidades"] == 0
    assert almacen["respuestas"] == 0
    assert almacen["adjuntos"] == 0
    assert almacen["claves_reintento"] == 0


def test_retirada_propietario_cascada_y_ajena(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad("t", "c", adjuntos=[adjunto("a", b"1")])
    beto.responder_necesidad(publicada["id"], "r", adjuntos=[adjunto("b", b"2")])

    with pytest.raises(NoAutorizado):
        beto.retirar_necesidad(publicada["id"])
    assert contar(estado)["necesidades"] == 1
    assert contar(estado)["respuestas"] == 1
    assert contar(estado)["adjuntos"] == 2

    retirada = ana.retirar_necesidad(publicada["id"], clave_reintento="ret-1")
    assert retirada["retirada"] is True
    almacen = contar(estado)
    assert almacen["necesidades"] == 0
    assert almacen["respuestas"] == 0
    assert almacen["adjuntos"] == 0
    assert almacen["respuestas_huerfanas"] == 0
    assert almacen["adjuntos_huerfanos"] == 0

    # Reintento de la retirada no falla ni resucita la solicitud.
    repetida = ana.retirar_necesidad(publicada["id"], clave_reintento="ret-1")
    assert repetida["reintento"] is True
    assert repetida["vigente"] is False
    assert contar(estado)["necesidades"] == 0
    with pytest.raises(NoDisponible):
        beto.consultar_necesidad(publicada["id"])


def test_a04m_retirada_concurrente_con_respuesta_sin_huerfanos(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    comunidades = {"c1": ["ana", "beto"]}
    ana = montar(estado, "ana", "c1", reloj, comunidades=comunidades)
    beto = montar(estado, "beto", "c1", reloj)
    publicada = ana.publicar_necesidad("t", "c")
    necesidad_id = publicada["id"]

    barrera = Barrier(2)

    def retirar():
        barrera.wait()
        try:
            return ana.retirar_necesidad(necesidad_id, clave_reintento="ret-concurrente")
        except Exception as exc:  # noqa: BLE001 - se comprueba el código abajo
            return exc

    def responder():
        barrera.wait()
        try:
            return beto.responder_necesidad(
                necesidad_id,
                "respuesta concurrente",
                adjuntos=[adjunto("concurrente.txt", b"datos")],
                clave_reintento="resp-concurrente",
            )
        except Exception as exc:  # noqa: BLE001
            return exc

    with ThreadPoolExecutor(max_workers=2) as ejecutor:
        futuro_ret = ejecutor.submit(retirar)
        futuro_resp = ejecutor.submit(responder)
        resultado_ret = futuro_ret.result()
        resultado_resp = futuro_resp.result()

    if isinstance(resultado_ret, Exception):
        assert getattr(resultado_ret, "codigo", None) == "NO_DISPONIBLE"
    else:
        assert resultado_ret["retirada"] is True
    if isinstance(resultado_resp, Exception):
        assert getattr(resultado_resp, "codigo", None) == "NO_DISPONIBLE"
    else:
        assert resultado_resp["id"].startswith("rsp_")

    # En cualquier orden: la solicitud no existe, no hay respuestas ni
    # adjuntos huérfanos y las novedades no resucitan la solicitud retirada.
    almacen = contar(estado)
    assert almacen["necesidades"] == 0
    assert almacen["respuestas"] == 0
    assert almacen["adjuntos"] == 0
    assert almacen["respuestas_huerfanas"] == 0
    assert almacen["adjuntos_huerfanos"] == 0
    novedades = ana.consultar_novedades(cursor=0, lote=50)
    assert all(n["id"] != necesidad_id for n in novedades["novedades"])
    assert all(
        n.get("necesidad_id") != necesidad_id for n in novedades["novedades"]
    )
