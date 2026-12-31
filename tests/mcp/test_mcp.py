"""C07 · servidor MCP real (stdio): A04j, A04m y A04n con varios clientes."""

from __future__ import annotations

import base64
import json
import os
import select
import subprocess
import sys
import time
from threading import Barrier, Thread

import pytest

from cooperacion.mcp import HERRAMIENTAS, ServidorMCP
from tests.apoyo import (
    RAIZ,
    Reloj,
    adjunto,
    contar,
    inicializar,
    llamar,
    montar_mcp,
)


class ClienteMCP:
    """Cliente stdio mínimo para el servidor real."""

    def __init__(
        self,
        estado,
        perfil: str,
        comunidad: str,
        *,
        extra_env: dict | None = None,
    ) -> None:
        entorno = os.environ.copy()
        for clave in list(entorno):
            if clave.startswith("COOPERACION_"):
                del entorno[clave]
        entorno.update(
            {
                "COOPERACION_PERFIL": perfil,
                "COOPERACION_COMUNIDAD": comunidad,
                "COOPERACION_ESTADO": str(estado),
            }
        )
        if extra_env:
            entorno.update(extra_env)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "cooperacion.mcp"],
            cwd=str(RAIZ),
            env=entorno,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.siguiente_id = 1

    def _enviar(self, mensaje: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(mensaje, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _leer(self, timeout: float = 5.0) -> dict:
        assert self.proc.stdout is not None
        listo, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not listo:
            error = ""
            if self.proc.poll() is not None and self.proc.stderr is not None:
                error = self.proc.stderr.read()
            raise TimeoutError(f"sin respuesta del servidor MCP; stderr={error!r}")
        linea = self.proc.stdout.readline()
        if not linea:
            error = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"servidor cerrado; stderr={error!r}")
        return json.loads(linea)

    def pedir(self, metodo: str, params: dict | None = None) -> dict:
        identificador = self.siguiente_id
        self.siguiente_id += 1
        mensaje = {"jsonrpc": "2.0", "id": identificador, "method": metodo}
        if params is not None:
            mensaje["params"] = params
        self._enviar(mensaje)
        respuesta = self._leer()
        assert respuesta.get("id") == identificador
        return respuesta

    def initialize(self) -> dict:
        respuesta = self.pedir(
            "initialize", {"protocolVersion": "2025-11-25"}
        )
        assert "result" in respuesta
        self._enviar({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return respuesta

    def llamar(self, nombre: str, argumentos: dict | None = None) -> tuple[dict, bool]:
        respuesta = self.pedir(
            "tools/call", {"name": nombre, "arguments": argumentos or {}}
        )
        resultado = respuesta["result"]
        datos = json.loads(resultado["content"][0]["text"])
        return datos, bool(resultado["isError"])

    def hay_linea_extra(self, timeout: float = 0.25) -> str | None:
        assert self.proc.stdout is not None
        listo, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not listo:
            return None
        return self.proc.stdout.readline()

    def cerrar(self) -> None:
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        for flujo in (self.proc.stdout, self.proc.stderr):
            if flujo is not None and not flujo.closed:
                try:
                    flujo.close()
                except OSError:
                    pass


def test_protocolo_mcp_y_errores_estables(tmp_path):
    reloj = Reloj()
    servidor = montar_mcp(
        tmp_path / "estado",
        "ana",
        "c1",
        reloj,
        comunidades={"c1": ["ana"]},
    )
    assert "result" in inicializar(servidor)
    ping = servidor.manejar({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping["result"] == {}
    lista = servidor.manejar({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert {h["name"] for h in lista["result"]["tools"]} == {
        h["name"] for h in HERRAMIENTAS
    }
    desconocido = servidor.manejar(
        {"jsonrpc": "2.0", "id": 4, "method": "no/existe"}
    )
    assert desconocido["error"]["code"] == -32601
    herramienta_mala = servidor.manejar(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "no_existe", "arguments": {}},
        }
    )
    assert herramienta_mala["error"]["code"] == -32602
    # Notificación: no hay respuesta (no abre turnos).
    assert (
        servidor.manejar(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        is None
    )
    assert ServidorMCP(servidor._servicio).procesar_linea("{mal") is not None
    assert json.loads(servidor.procesar_linea("{mal"))["error"]["code"] == -32700
    datos, es_error = llamar(servidor, "publicar_necesidad", {"titulo": "t"})
    assert es_error and datos["codigo"] == "ENTRADA_INVALIDA"
    datos, es_error = llamar(
        servidor, "publicar_necesidad", {"titulo": "t", "cuerpo": "c", "autor": "beto"}
    )
    assert es_error and datos["codigo"] == "ENTRADA_INVALIDA"


def test_a04j_mcp_real_revocacion_aislamiento_y_retirada(tmp_path):
    estado = tmp_path / "estado"
    (estado).mkdir()
    from tests.apoyo import escribir_padron

    escribir_padron(estado, {"c1": ["ana", "beto"], "c2": ["carla"]})
    ana = ClienteMCP(estado, "ana", "c1")
    beto = ClienteMCP(estado, "beto", "c1")
    carla = ClienteMCP(estado, "carla", "c2")
    try:
        for cliente in (ana, beto, carla):
            cliente.initialize()

        publicada, error = ana.llamar(
            "publicar_necesidad",
            {
                "titulo": "A04j",
                "cuerpo": "cooperación real",
                "adjuntos": [adjunto("a.txt", b"ana")],
                "clave_reintento": "a04j-1",
            },
        )
        assert not error
        necesidad_id = publicada["id"]
        adjunto_id = publicada["adjuntos"][0]["id"]

        consulta, error = beto.llamar("consultar_necesidad", {"necesidad_id": necesidad_id})
        assert not error
        assert consulta["necesidad"]["autor"] == "ana"
        respuesta, error = beto.llamar(
            "responder_necesidad",
            {
                "necesidad_id": necesidad_id,
                "cuerpo": "respuesta de beto",
                "adjuntos": [adjunto("b.txt", b"beto")],
            },
        )
        assert not error
        assert respuesta["autor"] == "beto"

        # Sin edición ajena.
        ajeno, error = beto.llamar(
            "editar_necesidad", {"necesidad_id": necesidad_id, "cuerpo": "ajeno"}
        )
        assert error and ajeno["codigo"] == "NO_AUTORIZADO"
        # Tercero de otra comunidad no lee ni responde.
        _, error = carla.llamar("consultar_necesidad", {"necesidad_id": necesidad_id})
        assert error
        _, error = carla.llamar(
            "responder_necesidad", {"necesidad_id": necesidad_id, "cuerpo": "intrusión"}
        )
        assert error

        # Revocar a beto con su proceso abierto: siguiente uso denegado.
        escribir_padron(estado, {"c1": ["ana"], "c2": ["carla"]})
        denegado, error = beto.llamar(
            "consultar_necesidad", {"necesidad_id": necesidad_id}
        )
        assert error and denegado["codigo"] == "ACCESO_DENEGADO"
        denegado2, error = beto.llamar(
            "descargar_adjunto", {"adjunto_id": adjunto_id}
        )
        assert error and denegado2["codigo"] == "ACCESO_DENEGADO"

        # Sin novedades duplicadas: la respuesta aparece una sola vez.
        novedades, error = ana.llamar("consultar_novedades", {"cursor": 0})
        assert not error
        ids = [n["id"] for n in novedades["novedades"]]
        assert ids.count(respuesta["id"]) == 1
        assert ids.count(necesidad_id) == 1

        # Retirada del propietario: elimina respuestas y adjuntos.
        retirada, error = ana.llamar(
            "retirar_necesidad", {"necesidad_id": necesidad_id}
        )
        assert not error and retirada["retirada"] is True
        _, error = ana.llamar("consultar_necesidad", {"necesidad_id": necesidad_id})
        assert error
        _, error = ana.llamar("descargar_adjunto", {"adjunto_id": adjunto_id})
        assert error
        almacen = contar(estado)
        assert almacen["necesidades"] == 0
        assert almacen["respuestas"] == 0
        assert almacen["adjuntos"] == 0

        # Ningún proceso recibió notificaciones ni despertares extra.
        for cliente in (ana, beto, carla):
            assert cliente.hay_linea_extra() is None
    finally:
        for cliente in (ana, beto, carla):
            cliente.cerrar()


def test_a04j_mcp_caducidad_por_vencimiento(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    from tests.apoyo import escribir_padron

    escribir_padron(estado, {"c1": ["ana"]})
    ana = ClienteMCP(
        estado,
        "ana",
        "c1",
        extra_env={"COOPERACION_CADUCIDAD_HORAS": "0.0002"},  # 0.72 s
    )
    try:
        ana.initialize()
        publicada, error = ana.llamar(
            "publicar_necesidad",
            {
                "titulo": "vence",
                "cuerpo": "c",
                "adjuntos": [adjunto("a.txt", b"x")],
            },
        )
        assert not error
        time.sleep(0.9)
        _, error = ana.llamar(
            "consultar_necesidad", {"necesidad_id": publicada["id"]}
        )
        assert error
        almacen = contar(estado)
        assert almacen["necesidades"] == 0
        assert almacen["respuestas"] == 0
        assert almacen["adjuntos"] == 0
        assert almacen["adjuntos_huerfanos"] == 0
        assert ana.hay_linea_extra() is None
    finally:
        ana.cerrar()


def test_a04m_mcp_confirmacion_perdida_reinicio_y_concurrencia(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    from tests.apoyo import escribir_padron

    escribir_padron(estado, {"c1": ["ana", "beto"]})
    ana = ClienteMCP(estado, "ana", "c1")
    beto = ClienteMCP(estado, "beto", "c1")
    try:
        ana.initialize()
        beto.initialize()

        # Confirmación perdida: se reenvía la misma clave y no duplica.
        argumentos_publicacion = {
            "titulo": "A04m",
            "cuerpo": "necesidad persistente",
            "clave_reintento": "pub-a04m",
        }
        primera, error = ana.llamar("publicar_necesidad", argumentos_publicacion)
        assert not error
        reenvio, error = ana.llamar("publicar_necesidad", argumentos_publicacion)
        assert not error
        assert reenvio["id"] == primera["id"]
        assert reenvio["reintento"] is True
        necesidad_id = primera["id"]

        respuesta, error = beto.llamar(
            "responder_necesidad",
            {"necesidad_id": necesidad_id, "cuerpo": "respuesta", "clave_reintento": "r-a04m"},
        )
        assert not error
        respuesta_reenvio, error = beto.llamar(
            "responder_necesidad",
            {"necesidad_id": necesidad_id, "cuerpo": "otra", "clave_reintento": "r-a04m"},
        )
        assert not error
        assert respuesta_reenvio["id"] == respuesta["id"]
        almacen = contar(estado)
        assert almacen["necesidades"] == 1
        assert almacen["respuestas"] == 1

        # Cursor antes del reinicio: primera página de tamaño 1.
        pagina1, error = ana.llamar("consultar_novedades", {"cursor": 0, "lote": 1})
        assert not error
        assert [n["id"] for n in pagina1["novedades"]] == [necesidad_id]
        assert pagina1["cursor"] == 1 and pagina1["hay_mas"] is True
        repetida, error = ana.llamar("consultar_novedades", {"cursor": 0, "lote": 1})
        assert not error and repetida == pagina1

        # Reinicio real del servicio: el cursor continúa sin duplicar ni perder.
        ana.cerrar()
        ana = ClienteMCP(estado, "ana", "c1")
        ana.initialize()
        pagina2, error = ana.llamar(
            "consultar_novedades", {"cursor": pagina1["cursor"], "lote": 10}
        )
        assert not error
        assert [n["id"] for n in pagina2["novedades"]] == [respuesta["id"]]
        assert pagina2["cursor"] == 2
        assert pagina2["hay_mas"] is False

        # Retirada concurrente con una nueva respuesta y su adjunto.
        nueva, error = ana.llamar(
            "publicar_necesidad",
            {"titulo": "carrera", "cuerpo": "retirar mientras llega respuesta"},
        )
        assert not error
        id_carrera = nueva["id"]
        barrera = Barrier(2)
        resultados: dict[str, tuple[dict, bool] | Exception] = {}

        def lanzar_retirada():
            barrera.wait()
            try:
                resultados["retirada"] = ana.llamar(
                    "retirar_necesidad",
                    {"necesidad_id": id_carrera, "clave_reintento": "ret-a04m"},
                )
            except Exception as exc:  # noqa: BLE001
                resultados["retirada"] = exc

        def lanzar_respuesta():
            barrera.wait()
            try:
                resultados["respuesta"] = beto.llamar(
                    "responder_necesidad",
                    {
                        "necesidad_id": id_carrera,
                        "cuerpo": "respuesta tardía",
                        "adjuntos": [adjunto("tarde.txt", b"datos")],
                        "clave_reintento": "resp-a04m",
                    },
                )
            except Exception as exc:  # noqa: BLE001
                resultados["respuesta"] = exc

        hilos = [Thread(target=lanzar_retirada), Thread(target=lanzar_respuesta)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout=10)

        ret = resultados["retirada"]
        resp = resultados["respuesta"]
        if isinstance(ret, Exception):
            raise ret
        assert ret[1] is False and ret[0]["retirada"] is True
        if not isinstance(resp, Exception):
            datos_resp, error_resp = resp
            if error_resp:
                assert datos_resp["codigo"] == "NO_DISPONIBLE"
            else:
                assert datos_resp["id"].startswith("rsp_")

        almacen = contar(estado)
        assert almacen["necesidades"] == 1  # solo la necesidad persistente inicial
        assert almacen["respuestas"] == 1
        assert almacen["adjuntos"] == 0
        assert almacen["respuestas_huerfanas"] == 0
        assert almacen["adjuntos_huerfanos"] == 0
        from tests.apoyo import filas

        assert (
            filas(
                estado,
                "SELECT COUNT(*) AS n FROM necesidades WHERE id = ?",
                (id_carrera,),
            )[0]["n"]
            == 0
        )
        assert (
            filas(
                estado,
                "SELECT COUNT(*) AS n FROM respuestas WHERE necesidad_id = ?",
                (id_carrera,),
            )[0]["n"]
            == 0
        )
        novedades, error = ana.llamar("consultar_novedades", {"cursor": 0, "lote": 50})
        assert not error
        assert all(n["id"] != id_carrera for n in novedades["novedades"])
        assert all(
            n.get("necesidad_id") != id_carrera for n in novedades["novedades"]
        )
        # Sin despertares extra: cada petición recibió solo su respuesta.
        assert ana.hay_linea_extra() is None
        assert beto.hay_linea_extra() is None
    finally:
        ana.cerrar()
        beto.cerrar()


def test_a04n_mcp_boletin_limites_aislamiento_y_despertares(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    from tests.apoyo import escribir_padron

    escribir_padron(estado, {"c1": ["ana", "beto"], "c2": ["carla"]})
    ana = ClienteMCP(estado, "ana", "c1")
    beto = ClienteMCP(estado, "beto", "c1")
    carla = ClienteMCP(estado, "carla", "c2")
    try:
        for cliente in (ana, beto, carla):
            cliente.initialize()

        validas = [f"titular {i} ".ljust(150, "x") for i in range(5)]
        assert all(len(t) == 150 for t in validas)
        publicado, error = ana.llamar(
            "publicar_boletin",
            {"novedades": validas, "ciclo": "2026-01", "clave_reintento": "b-1"},
        )
        assert not error and publicado["version"] == 1

        # Rechazos por la interfaz real sin mutar el almacén.
        for argumentos in (
            {"novedades": ["a", "b", "c", "d", "e", "f"]},
            {"novedades": ["y" * 151]},
            {
                "novedades": ["ok"],
                "adjuntos": [adjunto("a.txt", b"x")],
            },
        ):
            datos, es_error = ana.llamar("publicar_boletin", argumentos)
            assert es_error and datos["codigo"] in {
                "ENTRADA_INVALIDA",
                "LIMITE_EXCEDIDO",
            }
        almacen = contar(estado)
        assert almacen["boletines"] == 1
        assert almacen["boletines_claves"] == 1

        # Lectura por comunidad: beto ve, carla (otra comunidad) no.
        vistos, error = beto.llamar("consultar_boletines")
        assert not error and vistos["boletines"][0]["novedades"] == validas
        ajenos, error = carla.llamar("consultar_boletines")
        assert not error and ajenos["boletines"] == []

        # Sustitución y reintento antiguo: no restaura ni acumula.
        v2, error = ana.llamar(
            "publicar_boletin",
            {"novedades": ["nueva revisión"], "ciclo": "2026-02", "clave_reintento": "b-2"},
        )
        assert not error and v2["version"] == 2
        reintento, error = ana.llamar(
            "publicar_boletin",
            {"novedades": validas, "ciclo": "2026-01", "clave_reintento": "b-1"},
        )
        assert not error and reintento["reintento"] is True
        vistos, error = beto.llamar("consultar_boletines")
        assert len(vistos["boletines"]) == 1
        assert vistos["boletines"][0]["novedades"] == ["nueva revisión"]

        # Retirada con lista vacía y sin resurrección por reintento antiguo.
        retirado, error = ana.llamar(
            "publicar_boletin",
            {"novedades": [], "ciclo": "2026-03", "clave_reintento": "b-3"},
        )
        assert not error and retirado["retirado"] is True
        vistos, error = beto.llamar("consultar_boletines")
        assert not error and vistos["boletines"] == []

        # El boletín no inicia intercambio de detalles ni eventos.
        almacen = contar(estado)
        assert almacen["necesidades"] == 0
        assert almacen["eventos"] == 0
        assert ana.hay_linea_extra() is None
        assert beto.hay_linea_extra() is None
        assert carla.hay_linea_extra() is None

        # Solo una petición expresa inicia el intercambio.
        peticion, error = ana.llamar(
            "publicar_necesidad", {"titulo": "detalle", "cuerpo": "pido profundizar"}
        )
        assert not error and peticion["id"].startswith("nec_")
        assert contar(estado)["necesidades"] == 1
    finally:
        for cliente in (ana, beto, carla):
            cliente.cerrar()


def test_a04n_boletin_sobrevive_al_vencimiento_configurado(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    from tests.apoyo import escribir_padron

    escribir_padron(estado, {"c1": ["ana"]})
    # El mismo reloj configurado que vence una solicitud en 0.72 s no afecta
    # al boletín: no tiene caducidad de 24 h.
    ana = ClienteMCP(
        estado,
        "ana",
        "c1",
        extra_env={"COOPERACION_CADUCIDAD_HORAS": "0.0002"},
    )
    try:
        ana.initialize()
        boletin, error = ana.llamar(
            "publicar_boletin", {"novedades": ["sigue tras el vencimiento"]}
        )
        assert not error
        solicitud, error = ana.llamar(
            "publicar_necesidad",
            {
                "titulo": "vence",
                "cuerpo": "c",
                "adjuntos": [adjunto("a.txt", b"x")],
            },
        )
        assert not error
        time.sleep(0.9)
        vistos, error = ana.llamar("consultar_boletines")
        assert not error
        assert vistos["boletines"][0]["novedades"] == ["sigue tras el vencimiento"]
        _, error = ana.llamar(
            "consultar_necesidad", {"necesidad_id": solicitud["id"]}
        )
        assert error
        almacen = contar(estado)
        assert almacen["necesidades"] == 0
        assert almacen["adjuntos"] == 0
        assert almacen["boletines"] == 1
        assert ana.hay_linea_extra() is None
    finally:
        ana.cerrar()


def test_mcp_comunidad_con_ruta_funciona_y_aisla_de_otra_comunidad(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    from tests.apoyo import escribir_padron

    wiki = "/home/forja/wiki-comun.git"
    remoto = "github.com/rafaxweb/wiki-comun"
    escribir_padron(estado, {wiki: ["ana"], remoto: ["carla"]})
    ana = ClienteMCP(estado, "ana", wiki)
    carla = ClienteMCP(estado, "carla", remoto)
    try:
        for cliente in (ana, carla):
            cliente.initialize()
        publicada, error = ana.llamar(
            "publicar_necesidad", {"titulo": "ruta", "cuerpo": "desde wiki local"}
        )
        assert not error, publicada
        assert publicada["autor"] == "ana"
        necesidad_id = publicada["id"]

        # La comunidad con ruta opera con normalidad y su vecina queda aislada.
        consulta, error = ana.llamar(
            "consultar_necesidad", {"necesidad_id": necesidad_id}
        )
        assert not error and consulta["necesidad"]["autor"] == "ana"
        anotada, error = carla.llamar(
            "consultar_necesidad", {"necesidad_id": necesidad_id}
        )
        assert error and anotada["codigo"] == "NO_DISPONIBLE"
        lista, error = carla.llamar("listar_necesidades")
        assert not error and lista == {"necesidades": []}
    finally:
        for cliente in (ana, carla):
            cliente.cerrar()


def test_mcp_comunidad_invalida_deniega(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    from tests.apoyo import escribir_padron

    for comunidad in ("/home/forja/con espacio", "a" * 257, "/home/forja/x\n"):
        escribir_padron(estado, {comunidad: ["ana"]})
        cliente = ClienteMCP(estado, "ana", comunidad)
        try:
            cliente.initialize()
            datos, error = cliente.llamar("consultar_novedades")
            assert error and datos["codigo"] == "ACCESO_DENEGADO"
        finally:
            cliente.cerrar()
