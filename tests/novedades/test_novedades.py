"""C06 · novedades por lotes, cursor estable y versión de evento."""

from __future__ import annotations

import pytest

from cooperacion.contrato import Configuracion, EntradaInvalida, LimiteExcedido
from cooperacion.servidor import ServicioCooperacion
from tests.apoyo import (
    Reloj,
    contar,
    montar,
)


def test_lotes_cursor_estable_y_lectura_sin_consumo(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    a = ana.publicar_necesidad("A", "cuerpo A")
    b = beto.publicar_necesidad("B", "cuerpo B")
    r = ana.responder_necesidad(a["id"], "respuesta a A")

    antes = contar(estado)
    pagina1 = ana.consultar_novedades(cursor=0, lote=2)
    assert [n["id"] for n in pagina1["novedades"]] == [a["id"], b["id"]]
    assert pagina1["cursor"] == 2
    assert pagina1["hay_mas"] is True
    assert [n["evento_id"] for n in pagina1["novedades"]] == [1, 2]
    assert [n["version"] for n in pagina1["novedades"]] == [1, 1]
    assert pagina1["novedades"][0]["autor"] == "ana"
    assert pagina1["novedades"][1]["autor"] == "beto"

    # Repetir la página con el mismo cursor devuelve lo mismo: leer no confirma.
    repetida = ana.consultar_novedades(cursor=0, lote=2)
    assert repetida == pagina1
    despues = contar(estado)
    assert despues["eventos"] == antes["eventos"]
    assert despues["necesidades"] == antes["necesidades"]
    assert despues["respuestas"] == antes["respuestas"]

    # Reanudar tras reiniciar el servicio conserva el cursor.
    reiniciado = ServicioCooperacion("ana", "c1", estado, reloj=reloj)
    reiniciado.preparar()
    pagina2 = reiniciado.consultar_novedades(cursor=pagina1["cursor"], lote=2)
    assert [n["id"] for n in pagina2["novedades"]] == [r["id"]]
    assert pagina2["novedades"][0]["tipo"] == "respuesta"
    assert pagina2["novedades"][0]["autor"] == "ana"
    assert pagina2["novedades"][0]["necesidad_id"] == a["id"]
    assert pagina2["cursor"] == 3
    assert pagina2["hay_mas"] is False


def test_altas_y_bajas_entre_paginas_sin_saltar_vigentes(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)
    a = ana.publicar_necesidad("A", "cuerpo A")
    b = ana.publicar_necesidad("B", "cuerpo B")
    c = ana.publicar_necesidad("C", "cuerpo C")

    pagina1 = beto.consultar_novedades(cursor=0, lote=2)
    assert [n["id"] for n in pagina1["novedades"]] == [a["id"], b["id"]]
    assert pagina1["cursor"] == 2

    # Entre páginas: se retira B (baja) y se publica D (alta).
    ana.retirar_necesidad(b["id"])
    d = ana.publicar_necesidad("D", "cuerpo D")

    pagina2 = beto.consultar_novedades(cursor=pagina1["cursor"], lote=2)
    ids = [n["id"] for n in pagina2["novedades"]]
    assert ids == [c["id"], d["id"]]
    assert b["id"] not in ids
    assert a["id"] not in ids  # no se repite la página anterior
    assert pagina2["cursor"] == 5
    assert pagina2["hay_mas"] is False

    # Una página truncada (lote 1) tampoco pierde ni duplica.
    p = beto.consultar_novedades(cursor=pagina1["cursor"], lote=1)
    assert [n["id"] for n in p["novedades"]] == [c["id"]]
    p2 = beto.consultar_novedades(cursor=p["cursor"], lote=1)
    assert [n["id"] for n in p2["novedades"]] == [d["id"]]


def test_alta_nueva_ve_solo_contenido_vigente_y_version_actual(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    comunidades = {"c1": ["ana", "beto"]}
    ana = montar(estado, "ana", "c1", reloj, comunidades=comunidades)
    beto = montar(estado, "beto", "c1", reloj)
    a = ana.publicar_necesidad("A", "v1")
    b = ana.publicar_necesidad("B", "se retira")
    c = beto.publicar_necesidad("C", "vigente")
    ana.retirar_necesidad(b["id"])
    anna_editada = ana.editar_necesidad(a["id"], cuerpo="v2")
    assert anna_editada["version"] == 2

    # Alta nueva (dora) se añade a la comunidad y lee desde cursor 0.
    comunidades["c1"].append("dora")
    from tests.apoyo import escribir_padron

    escribir_padron(estado, comunidades)
    dora = montar(estado, "dora", "c1", reloj, preparar=False)
    dora.preparar()
    lectura = dora.consultar_novedades(cursor=0, lote=50)
    items = lectura["novedades"]
    ids = [n["id"] for n in items]
    assert sorted(ids) == sorted([a["id"], c["id"]])
    assert b["id"] not in ids
    assert ids.count(a["id"]) == 1
    de_a = next(n for n in items if n["id"] == a["id"])
    assert de_a["version"] == 2
    assert de_a["cuerpo"] == "v2"


def test_caducidad_desaparece_de_novedades_y_limites(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj(1000.0)
    config = Configuracion(lote_novedades=2)
    ana = montar(
        estado,
        "ana",
        "c1",
        reloj,
        config=config,
        comunidades={"c1": ["ana", "beto"]},
    )
    a = ana.publicar_necesidad("A", "caduca")
    reloj.avanzar(24 * 3600)
    lectura = ana.consultar_novedades(cursor=0, lote=2)
    assert lectura["novedades"] == []
    assert lectura["hay_mas"] is False
    assert contar(estado)["necesidades"] == 0
    assert a["id"] not in [n["id"] for n in lectura["novedades"]]

    with pytest.raises(LimiteExcedido):
        ana.consultar_novedades(lote=3)
    with pytest.raises(EntradaInvalida):
        ana.consultar_novedades(cursor=-1)
    with pytest.raises(EntradaInvalida):
        ana.consultar_novedades(cursor=True)
    with pytest.raises(EntradaInvalida):
        ana.consultar_novedades(lote=0)
    vacia = ana.consultar_novedades(cursor=999, lote=2)
    assert vacia["novedades"] == []
    assert vacia["cursor"] == 999
    assert vacia["hay_mas"] is False
