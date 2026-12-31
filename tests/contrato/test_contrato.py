"""C01 · contrato: versión, operaciones, identificadores, errores y límites.

Fija las comprobaciones U: rechazar versión incompatible y entradas fuera de
límites sin mutación, y deja documentados los casos de A04j–A04n.
"""

from __future__ import annotations

import tomllib

import pytest

from cooperacion import contrato
from cooperacion.contrato import (
    AccesoDenegado,
    Configuracion,
    EntradaInvalida,
    LimiteExcedido,
    NoAutorizado,
    NoDisponible,
    VersionIncompatible,
    version_compatible,
)
from cooperacion.mcp import (
    HERRAMIENTAS,
    NOMBRE_SERVIDOR,
    VERSION_INTERFAZ,
    VERSIONES_PROTOCOLO,
)
from tests.apoyo import (
    RAIZ,
    Reloj,
    adjunto,
    contar,
    inicializar,
    llamar,
    montar_mcp,
)

OPERACIONES = {
    "publicar_necesidad",
    "editar_necesidad",
    "retirar_necesidad",
    "responder_necesidad",
    "consultar_necesidad",
    "listar_necesidades",
    "consultar_novedades",
    "descargar_adjunto",
    "publicar_boletin",
    "consultar_boletines",
}


def test_constantes_y_pyproject():
    assert VERSION_INTERFAZ == "1.0.0"
    assert NOMBRE_SERVIDOR == "cooperacion"
    assert contrato.VERSION_APLICACION == "0.2.0"
    assert "2025-11-25" in VERSIONES_PROTOCOLO
    datos = tomllib.loads((RAIZ / "pyproject.toml").read_text(encoding="utf-8"))
    assert datos["project"]["name"] == "cooperacion-mcp"
    assert datos["project"]["dependencies"] == []
    assert datos["tool"]["cooperacion-mcp"]["interfaz"] == VERSION_INTERFAZ
    assert (RAIZ / "contrato.md").is_file()
    assert (RAIZ / "README.md").is_file()


def test_esquemas_herramientas():
    nombres = [h["name"] for h in HERRAMIENTAS]
    assert len(nombres) == len(set(nombres))
    assert set(nombres) == OPERACIONES
    for herramienta in HERRAMIENTAS:
        assert isinstance(herramienta["description"], str)
        assert herramienta["description"].strip()
        esquema = herramienta["inputSchema"]
        assert esquema["type"] == "object"
        assert esquema["additionalProperties"] is False
        propiedades = set(esquema.get("properties", {}))
        # Nunca se aceptan autor ni comunidad desde el cliente.
        assert "autor" not in propiedades
        assert "comunidad" not in propiedades
        for requerida in esquema.get("required", []):
            assert requerida in propiedades
        for propiedad in esquema.get("properties", {}).values():
            if propiedad.get("type") == "array":
                # Los adjuntos solo existen en publicar/responder; boletines
                # son lista de cadenas y no aceptan archivos.
                if herramienta["name"] == "publicar_boletin":
                    assert propiedad["items"]["type"] == "string"
                else:
                    assert propiedad["items"]["additionalProperties"] is False
    # publicar_boletin y responder no admiten adjuntos colados por esquema.
    boletin = next(h for h in HERRAMIENTAS if h["name"] == "publicar_boletin")
    assert "adjuntos" not in boletin["inputSchema"]["properties"]


def test_version_interfaz_compatible_e_incompatible(tmp_path):
    assert version_compatible("1.0.0")
    assert version_compatible("1.4.9")
    assert not version_compatible("2.0.0")
    assert not version_compatible("0.9.0")
    assert not version_compatible("1.0")
    assert not version_compatible(None)

    reloj = Reloj()
    servidor = montar_mcp(
        tmp_path / "estado",
        "ana",
        "c1",
        reloj,
        comunidades={"c1": ["ana"]},
    )
    ok = inicializar(servidor, version_interfaz="1.2.0")
    assert "result" in ok
    assert ok["result"]["serverInfo"]["name"] == "cooperacion"
    assert ok["result"]["serverInfo"]["version"] == "1.0.0"
    assert ok["result"]["versionInterfaz"] == "1.0.0"

    malo = inicializar(servidor, version_interfaz="2.0.0", identificador=2)
    assert "error" in malo
    assert malo["error"]["code"] == -32602
    assert malo["error"]["data"]["codigo"] == "VERSION_INCOMPATIBLE"
    # Sin versión declarada, el handshake sigue funcionando.
    sin_version = inicializar(servidor, identificador=3)
    assert "result" in sin_version


def test_codigos_errores_estables():
    assert AccesoDenegado().a_dict() == {
        "error": "acceso denegado",
        "codigo": "ACCESO_DENEGADO",
    }
    assert NoDisponible().a_dict()["codigo"] == "NO_DISPONIBLE"
    assert NoAutorizado().a_dict()["codigo"] == "NO_AUTORIZADO"
    assert EntradaInvalida().a_dict()["codigo"] == "ENTRADA_INVALIDA"
    assert LimiteExcedido().a_dict()["codigo"] == "LIMITE_EXCEDIDO"
    assert VersionIncompatible().a_dict()["codigo"] == "VERSION_INCOMPATIBLE"
    assert VersionIncompatible().a_dict()["error"] == "versión de interfaz incompatible"


def test_configuracion_entorno_y_limites():
    defecto = Configuracion.desde_entorno({})
    assert defecto.caducidad_horas == 24.0
    assert defecto.max_adjunto_bytes == 256 * 1024
    assert defecto.max_adjuntos == 8
    assert defecto.lote_novedades == 50
    personalizada = Configuracion.desde_entorno(
        {
            "COOPERACION_CADUCIDAD_HORAS": "0.5",
            "COOPERACION_MAX_ADJUNTO_BYTES": "16",
            "COOPERACION_MAX_ADJUNTOS": "2",
            "COOPERACION_MAX_TITULO": "12",
            "COOPERACION_MAX_CUERPO": "30",
            "COOPERACION_MAX_PROCEDENCIA": "40",
            "COOPERACION_MAX_NOMBRE_ADJUNTO": "10",
            "COOPERACION_LOTE_NOVEDADES": "3",
        }
    )
    assert personalizada.caducidad_horas == 0.5
    assert personalizada.max_adjunto_bytes == 16
    assert personalizada.max_adjuntos == 2
    assert personalizada.max_titulo == 12
    assert personalizada.max_cuerpo == 30
    assert personalizada.max_procedencia == 40
    assert personalizada.max_nombre_adjunto == 10
    assert personalizada.lote_novedades == 3
    with pytest.raises(ValueError):
        Configuracion.desde_entorno({"COOPERACION_CADUCIDAD_HORAS": "-1"})
    with pytest.raises(ValueError):
        Configuracion.desde_entorno({"COOPERACION_MAX_ADJUNTOS": "1.5"})


def test_entradas_fuera_de_limites_sin_mutacion(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    config = Configuracion(
        max_titulo=5,
        max_cuerpo=10,
        max_adjuntos=1,
        max_adjunto_bytes=4,
        max_nombre_adjunto=8,
        max_procedencia=12,
        lote_novedades=2,
    )
    servidor = montar_mcp(
        estado,
        "ana",
        "c1",
        reloj,
        config=config,
        comunidades={"c1": ["ana", "beto"]},
    )
    casos = [
        ("publicar_necesidad", {"titulo": "123456", "cuerpo": "ok"}),
        ("publicar_necesidad", {"titulo": "ok", "cuerpo": "12345678901"}),
        ("publicar_necesidad", {"titulo": "", "cuerpo": "ok"}),
        ("publicar_necesidad", {"titulo": 3, "cuerpo": "ok"}),
        (
            "publicar_necesidad",
            {
                "titulo": "ok",
                "cuerpo": "ok",
                "adjuntos": [
                    adjunto("a", b"1234"),
                    adjunto("b", b"1234"),
                ],
            },
        ),
        (
            "publicar_necesidad",
            {"titulo": "ok", "cuerpo": "ok", "adjuntos": [adjunto("a", b"12345")]},
        ),
        (
            "publicar_necesidad",
            {
                "titulo": "ok",
                "cuerpo": "ok",
                "adjuntos": [{"nombre": "a", "contenido_base64": "***"}],
            },
        ),
        (
            "publicar_necesidad",
            {
                "titulo": "ok",
                "cuerpo": "ok",
                "adjuntos": [adjunto("../a", b"1")],
            },
        ),
        (
            "publicar_necesidad",
            {"titulo": "ok", "cuerpo": "ok", "adjuntos": [adjunto("a", b"1", procedencia="x" * 13)]},
        ),
        # Autor/comunidad declarados por el cliente: rechazo sin aceptar.
        ("publicar_necesidad", {"titulo": "ok", "cuerpo": "ok", "autor": "beto"}),
        ("publicar_necesidad", {"titulo": "ok", "cuerpo": "ok", "comunidad": "otra"}),
        ("publicar_boletin", {"novedades": ["1", "2", "3", "4", "5", "6"]}),
        ("publicar_boletin", {"novedades": ["x" * 151]}),
        ("publicar_boletin", {"novedades": [""]}),
        ("publicar_boletin", {"novedades": ["ok"], "adjuntos": [adjunto("a", b"1")]}),
        ("consultar_novedades", {"lote": 3}),
        ("consultar_novedades", {"cursor": -1}),
        ("consultar_necesidad", {"necesidad_id": "no-es-id"}),
        ("descargar_adjunto", {"adjunto_id": "adj_0000"}),
    ]
    for numero, (nombre, argumentos) in enumerate(casos):
        datos, es_error = llamar(servidor, nombre, argumentos, identificador=numero + 10)
        assert es_error is True, (nombre, argumentos, datos)
        assert datos.get("codigo") in {
            "ENTRADA_INVALIDA",
            "LIMITE_EXCEDIDO",
            "NO_DISPONIBLE",
        }, (nombre, datos)
    estado_almacen = contar(estado)
    for tabla in (
        "necesidades",
        "respuestas",
        "adjuntos",
        "eventos",
        "claves_reintento",
        "boletines",
        "boletines_claves",
    ):
        assert estado_almacen[tabla] == 0, tabla


def test_identificadores_versionados(tmp_path):
    estado = tmp_path / "estado"
    reloj = Reloj()
    servidor = montar_mcp(
        estado,
        "ana",
        "c1",
        reloj,
        comunidades={"c1": ["ana", "beto"]},
    )
    datos, error = llamar(
        servidor,
        "publicar_necesidad",
        {
            "titulo": "T",
            "cuerpo": "C",
            "adjuntos": [adjunto("a.txt", b"x", procedencia="ruta/commit")],
        },
    )
    assert not error
    assert contrato._RE_ID.match(datos["id"])
    assert datos["id"].startswith("nec_")
    assert datos["adjuntos"][0]["id"].startswith("adj_")
    beto = montar_mcp(
        estado, "beto", "c1", reloj, comunidades={"c1": ["ana", "beto"]}
    )
    respuesta, error = llamar(
        beto,
        "responder_necesidad",
        {"necesidad_id": datos["id"], "cuerpo": "R"},
    )
    assert not error
    assert respuesta["id"].startswith("rsp_")
    assert contrato._RE_ID.match(respuesta["id"])
