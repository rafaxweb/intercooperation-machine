"""C08 · distribución local: instalar, actualizar, fallo, revertir y recuperar.

Comprobación E: instalar en limpio sin Aprendedor, reiniciar el servicio,
inducir un fallo de actualización y recuperar el servicio sin reactivar
contenido vencido.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.apoyo import RAIZ, adjunto, contar, escribir_padron


def _gestor(*argumentos: str, check: bool = True) -> tuple[subprocess.CompletedProcess, dict]:
    proceso = subprocess.run(
        [sys.executable, str(RAIZ / "distribucion" / "gestor.py"), *argumentos],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    try:
        datos = json.loads(proceso.stdout.strip().splitlines()[-1])
    except Exception:
        datos = {"ok": False, "salida": proceso.stdout, "error": proceso.stderr}
    if check:
        assert proceso.returncode == 0, (argumentos, proceso.stdout, proceso.stderr)
    return proceso, datos


def _materializar_010(destino: Path) -> Path:
    """Extrae de git el código real de 0.1.0 para una prueba de versión."""
    revision = "fed948e"
    try:
        comprobacion = subprocess.run(
            ["git", "-C", str(RAIZ), "cat-file", "-e", f"{revision}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("git no disponible para materializar 0.1.0")
    if comprobacion.returncode != 0:
        pytest.skip("el historial git no contiene la versión 0.1.0")
    listado = subprocess.run(
        [
            "git",
            "-C",
            str(RAIZ),
            "ls-tree",
            "-r",
            "--name-only",
            revision,
            "cooperacion",
            "VERSION",
            "pyproject.toml",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    destino.mkdir(parents=True)
    for relativa in listado.stdout.splitlines():
        if not relativa.strip():
            continue
        contenido = subprocess.run(
            ["git", "-C", str(RAIZ), "show", f"{revision}:{relativa}"],
            capture_output=True,
            check=True,
        ).stdout
        ruta = destino / relativa
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_bytes(contenido)
    assert (destino / "VERSION").read_text(encoding="utf-8").strip() == "0.1.0"
    return destino


def _copiar_fuente(destino: Path, version: str, interfaz: str | None = None) -> Path:
    destino.mkdir(parents=True)
    shutil.copytree(
        RAIZ / "cooperacion",
        destino / "cooperacion",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(RAIZ / "pyproject.toml", destino / "pyproject.toml")
    (destino / "VERSION").write_text(version + "\n", encoding="utf-8")
    if interfaz is not None:
        ruta = destino / "cooperacion" / "contrato.py"
        texto = ruta.read_text(encoding="utf-8")
        assert 'VERSION_INTERFAZ = "1.0.0"' in texto
        ruta.write_text(
            texto.replace(
                'VERSION_INTERFAZ = "1.0.0"', f'VERSION_INTERFAZ = "{interfaz}"'
            ),
            encoding="utf-8",
        )
    return destino


def _huella_estado(estado: Path) -> dict[str, str]:
    resultado: dict[str, str] = {}
    for ruta in sorted(estado.rglob("*")):
        if ruta.is_file():
            huella = hashlib.sha256(ruta.read_bytes()).hexdigest()
            resultado[ruta.relative_to(estado).as_posix()] = huella
    return resultado


class ServicioLanzado:
    """Arranca el lanzador instalado y habla MCP por stdio."""

    def __init__(
        self,
        lanzador: Path,
        estado: Path,
        perfil: str,
        comunidad: str,
        *,
        caducidad_horas: str = "0.0002",  # 0.72 s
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
                "COOPERACION_CADUCIDAD_HORAS": caducidad_horas,
            }
        )
        self.proc = subprocess.Popen(
            [str(lanzador)],
            cwd="/tmp",
            env=entorno,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.siguiente_id = 1

    def pedir(self, metodo: str, params: dict | None = None) -> dict:
        identificador = self.siguiente_id
        self.siguiente_id += 1
        mensaje = {"jsonrpc": "2.0", "id": identificador, "method": metodo}
        if params is not None:
            mensaje["params"] = params
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(mensaje, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        linea = self.proc.stdout.readline()
        assert linea, self.proc.stderr.read() if self.proc.stderr else ""
        respuesta = json.loads(linea)
        assert respuesta.get("id") == identificador
        return respuesta

    def initialize(self) -> None:
        respuesta = self.pedir("initialize", {"protocolVersion": "2025-11-25"})
        assert "result" in respuesta
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        self.proc.stdin.flush()

    def llamar(self, nombre: str, argumentos: dict | None = None) -> tuple[dict, bool]:
        respuesta = self.pedir(
            "tools/call", {"name": nombre, "arguments": argumentos or {}}
        )
        resultado = respuesta["result"]
        return json.loads(resultado["content"][0]["text"]), bool(resultado["isError"])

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


def test_c08_instalacion_actualizacion_fallo_reversion_y_recuperacion(tmp_path):
    estado = tmp_path / "estado"
    escribir_padron(estado, {"c1": ["ana"]})

    # 1. Empaquetar e instalar en limpio un 0.1.0 real, sin Aprendedor.
    fuente_010 = _materializar_010(tmp_path / "fuente-0.1.0")
    bundle_010 = tmp_path / "bundle-0.1.0"
    _, manifiesto = _gestor(
        "empaquetar", "--origen", str(fuente_010), "--salida", str(bundle_010)
    )
    assert manifiesto["ok"] is True
    assert manifiesto["version"] == "0.1.0"
    assert manifiesto["version_interfaz"] == "1.0.0"

    destino = tmp_path / "instalacion"
    _, instalado = _gestor(
        "instalar",
        "--bundle",
        str(bundle_010),
        "--destino",
        str(destino),
        "--estado",
        str(estado),
    )
    assert instalado["version_actual"] == "0.1.0"
    assert (destino / "actual").is_symlink()
    lanzador = destino / "bin" / "cooperacion-mcp"
    assert lanzador.is_file() and os.access(lanzador, os.X_OK)
    instalacion = json.loads((destino / "instalacion.json").read_text(encoding="utf-8"))
    assert instalacion["version_actual"] == "0.1.0"
    assert instalacion["historial"] == ["0.1.0"]
    assert instalacion["estado"] == str(estado.resolve())

    # 2. Arrancar el servicio instalado, publicar y dejar vencer una solicitud.
    servicio = ServicioLanzado(lanzador, estado, "ana", "c1")
    try:
        servicio.initialize()
        necesidad, error = servicio.llamar(
            "publicar_necesidad",
            {
                "titulo": "vencida antes de actualizar",
                "cuerpo": "no debe resucitar",
                "adjuntos": [adjunto("vieja.txt", b"datos vencidos")],
            },
        )
        assert not error
        boletin, error = servicio.llamar(
            "publicar_boletin", {"novedades": ["boletín vigente sin caducidad 24 h"]}
        )
        assert not error
    finally:
        servicio.cerrar()
    time.sleep(0.9)
    estado_antes = _huella_estado(estado)
    assert "tablon.db" in estado_antes

    # 3. Comprobar compatibilidad declarada.
    proceso, comprobado = _gestor(
        "comprobar", "--destino", str(destino), "--requiere", "1.0.0"
    )
    assert proceso.returncode == 0
    assert comprobado["ok"] is True and comprobado["compatible"] is True
    proceso, incompatible = _gestor(
        "comprobar", "--destino", str(destino), "--requiere", "2.0.0", check=False
    )
    assert proceso.returncode == 1
    assert incompatible["ok"] is False and incompatible["compatible"] is False

    # 4. Actualización válida al 0.2.0 actual; el estado no se toca.
    bundle_020 = tmp_path / "bundle-0.2.0"
    _, manifiesto_020 = _gestor(
        "empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020)
    )
    assert manifiesto_020["version"] == "0.2.0"
    _, actualizado = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_020)
    )
    assert actualizado["version_actual"] == "0.2.0"
    assert actualizado["historial"] == ["0.1.0", "0.2.0"]
    assert (destino / "actual").resolve() == (destino / "versiones" / "0.2.0").resolve()
    assert _huella_estado(estado) == estado_antes

    # 5. Fallo de actualización por paquete corrupto: no cambia la activa.
    bundle_malo = tmp_path / "bundle-0.3.0"
    shutil.copytree(bundle_020, bundle_malo)
    manifiesto_malo = json.loads(
        (bundle_malo / "MANIFIESTO.json").read_text(encoding="utf-8")
    )
    manifiesto_malo["version"] = "0.3.0"
    (bundle_malo / "MANIFIESTO.json").write_text(
        json.dumps(manifiesto_malo), encoding="utf-8"
    )
    # Se altera un fichero sin actualizar su huella: fallo inducido.
    with (bundle_malo / "cooperacion" / "contrato.py").open("a", encoding="utf-8") as f:
        f.write("\n# paquete corrupto\n")
    proceso, fallo = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_malo),
        check=False,
    )
    assert proceso.returncode == 1
    assert fallo["ok"] is False
    assert "huella" in fallo["error"] or "coincide" in fallo["error"]
    assert json.loads((destino / "instalacion.json").read_text(encoding="utf-8"))[
        "version_actual"
    ] == "0.2.0"
    assert (destino / "actual").resolve() == (destino / "versiones" / "0.2.0").resolve()
    assert _huella_estado(estado) == estado_antes

    # 6. Fallo de actualización por interfaz incompatible: tampoco muta.
    fuente_200 = _copiar_fuente(
        tmp_path / "fuente-2.0.0", "2.0.0", interfaz="2.0.0"
    )
    bundle_200 = tmp_path / "bundle-2.0.0"
    _gestor("empaquetar", "--origen", str(fuente_200), "--salida", str(bundle_200))
    proceso, incompatible_update = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_200),
        check=False,
    )
    assert proceso.returncode == 1
    assert incompatible_update["ok"] is False
    assert "incompatible" in incompatible_update["error"]
    assert json.loads((destino / "instalacion.json").read_text(encoding="utf-8"))[
        "version_actual"
    ] == "0.2.0"
    assert _huella_estado(estado) == estado_antes

    # 7. Reversión a 0.1.0 y recuperación del servicio sin resucitar vencidos.
    _, revertido = _gestor("revertir", "--destino", str(destino))
    assert revertido["version_actual"] == "0.1.0"
    assert revertido["historial"] == ["0.1.0"]
    assert (destino / "actual").resolve() == (destino / "versiones" / "0.1.0").resolve()
    assert _huella_estado(estado) == estado_antes
    proceso, comprobado = _gestor("comprobar", "--destino", str(destino))
    assert proceso.returncode == 0 and comprobado["ok"] is True

    recuperado = ServicioLanzado(lanzador, estado, "ana", "c1")
    try:
        recuperado.initialize()
        _, error = recuperado.llamar(
            "consultar_necesidad", {"necesidad_id": necesidad["id"]}
        )
        assert error
        novedades, error = recuperado.llamar("consultar_novedades", {"cursor": 0})
        assert not error
        assert all(n["id"] != necesidad["id"] for n in novedades["novedades"])
        boletines, error = recuperado.llamar("consultar_boletines")
        assert not error
        assert [b["novedades"] for b in boletines["boletines"]] == [
            ["boletín vigente sin caducidad 24 h"]
        ]
    finally:
        recuperado.cerrar()

    almacen = contar(estado)
    assert almacen["necesidades"] == 0
    assert almacen["respuestas"] == 0
    assert almacen["adjuntos"] == 0
    assert almacen["adjuntos_huerfanos"] == 0
    assert almacen["boletines"] == 1


def test_c08_actualizacion_y_reversion_reales_010_020_sin_error_interno(tmp_path):
    estado = tmp_path / "estado"
    escribir_padron(estado, {"c1": ["ana", "beto"]})

    fuente_010 = _materializar_010(tmp_path / "fuente-0.1.0")
    bundle_010 = tmp_path / "bundle-0.1.0"
    _gestor(
        "empaquetar", "--origen", str(fuente_010), "--salida", str(bundle_010)
    )
    destino = tmp_path / "instalacion"
    _gestor(
        "instalar",
        "--bundle",
        str(bundle_010),
        "--destino",
        str(destino),
        "--estado",
        str(estado),
    )
    lanzador = destino / "bin" / "cooperacion-mcp"

    # 0.1.0 con caducidad corta: una solicitud vence antes de actualizar.
    corto = ServicioLanzado(
        lanzador, estado, "ana", "c1", caducidad_horas="0.0002"
    )
    try:
        corto.initialize()
        vencida, error = corto.llamar(
            "publicar_necesidad",
            {
                "titulo": "vencida en 0.1.0",
                "cuerpo": "no debe resucitar",
                "adjuntos": [adjunto("vencida.txt", b"vieja")],
                "clave_reintento": "k-vencida",
            },
        )
        assert not error
        id_vencida = vencida["id"]
    finally:
        corto.cerrar()

    # 0.1.0 con caducidad amplia: datos vigentes con claves de reintento.
    largo = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        largo.initialize()
        v1, error = largo.llamar(
            "publicar_necesidad",
            {
                "titulo": "vigente en 0.1.0",
                "cuerpo": "datos v1",
                "adjuntos": [adjunto("v1.txt", b"v1")],
                "clave_reintento": "k-v1",
            },
        )
        assert not error
        respuesta_v1, error = largo.llamar(
            "responder_necesidad",
            {
                "necesidad_id": v1["id"],
                "cuerpo": "respuesta v1",
                "clave_reintento": "rk-v1",
            },
        )
        assert not error
        retirada_v1, error = largo.llamar(
            "publicar_necesidad",
            {
                "titulo": "retirada en 0.1.0",
                "cuerpo": "cuerpo retirado v1",
                "clave_reintento": "k-retirada",
            },
        )
        assert not error
        _, error = largo.llamar(
            "retirar_necesidad",
            {"necesidad_id": retirada_v1["id"], "clave_reintento": "kr-retirada"},
        )
        assert not error
        _, error = largo.llamar(
            "publicar_boletin", {"novedades": ["boletín vigente v1"]}
        )
        assert not error
    finally:
        largo.cerrar()
    time.sleep(0.9)

    con = sqlite3.connect(str(estado / "tablon.db"))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
        columnas = {
            fila[1] for fila in con.execute("PRAGMA table_info(claves_reintento)")
        }
        assert "comunidad" not in columnas
    finally:
        con.close()

    # Actualizar al 0.2.0 real.
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor(
        "empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020)
    )
    _, actualizado = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_020)
    )
    assert actualizado["version_actual"] == "0.2.0"
    assert actualizado["historial"] == ["0.1.0", "0.2.0"]

    # 0.2.0 migra v1→v2 al arrancar: conserva datos y claves vigentes, purga
    # lo vencido y permite reintentar envíos hechos en 0.1.0 sin duplicar.
    actual = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        actual.initialize()
        _, error = actual.llamar(
            "consultar_necesidad", {"necesidad_id": id_vencida}
        )
        assert error
        reintento_v1, error = actual.llamar(
            "publicar_necesidad",
            {
                "titulo": "vigente en 0.1.0",
                "cuerpo": "datos v1",
                "adjuntos": [adjunto("v1.txt", b"v1")],
                "clave_reintento": "k-v1",
            },
        )
        assert not error
        assert reintento_v1["reintento"] is True
        assert reintento_v1["id"] == v1["id"]
        assert reintento_v1["vigente"] is True
        reintento_r, error = actual.llamar(
            "responder_necesidad",
            {
                "necesidad_id": v1["id"],
                "cuerpo": "otra respuesta",
                "clave_reintento": "rk-v1",
            },
        )
        assert not error
        assert reintento_r["reintento"] is True
        assert reintento_r["id"] == respuesta_v1["id"]
        assert reintento_r["vigente"] is True
        reintento_retirada, error = actual.llamar(
            "publicar_necesidad",
            {
                "titulo": "retirada en 0.1.0",
                "cuerpo": "cuerpo retirado v1",
                "clave_reintento": "k-retirada",
            },
        )
        assert not error
        assert reintento_retirada["reintento"] is True
        assert reintento_retirada["id"] == retirada_v1["id"]
        assert reintento_retirada["vigente"] is False
        assert reintento_retirada["cuerpo"] == "cuerpo retirado v1"
        reintento_retirar, error = actual.llamar(
            "retirar_necesidad",
            {
                "necesidad_id": retirada_v1["id"],
                "clave_reintento": "kr-retirada",
            },
        )
        assert not error
        assert reintento_retirar["reintento"] is True
        assert reintento_retirar["retirada"] is True
        assert reintento_retirar["vigente"] is False

        v2, error = actual.llamar(
            "publicar_necesidad",
            {
                "titulo": "vigente en 0.2.0",
                "cuerpo": "datos v2",
                "adjuntos": [adjunto("v2.txt", b"v2")],
                "clave_reintento": "k-v2",
            },
        )
        assert not error
        assert v2["reintento"] is False
        listado, error = actual.llamar("listar_necesidades")
        assert not error
        assert {n["id"] for n in listado["necesidades"]} == {v1["id"], v2["id"]}
        boletines, error = actual.llamar("consultar_boletines")
        assert not error
        assert [b["novedades"] for b in boletines["boletines"]] == [
            ["boletín vigente v1"]
        ]
    finally:
        actual.cerrar()

    con = sqlite3.connect(str(estado / "tablon.db"))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
        claves = {
            fila[0]
            for fila in con.execute("SELECT clave FROM claves_reintento")
        }
        assert {"k-v1", "rk-v1", "k-v2", "k-retirada", "kr-retirada"} <= claves
        assert "k-vencida" not in claves
    finally:
        con.close()
    estado_020 = _huella_estado(estado)

    # Revertir a 0.1.0 no toca el estado y permite operar sobre la base v2
    # sin ERROR_INTERNO ni perder datos vigentes ni resucitar vencidos.
    _, revertido = _gestor("revertir", "--destino", str(destino))
    assert revertido["version_actual"] == "0.1.0"
    assert revertido["historial"] == ["0.1.0"]
    assert _huella_estado(estado) == estado_020

    antiguo = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        antiguo.initialize()
        consulta_v1, error = antiguo.llamar(
            "consultar_necesidad", {"necesidad_id": v1["id"]}
        )
        assert not error
        assert consulta_v1["necesidad"]["titulo"] == "vigente en 0.1.0"
        consulta_v2, error = antiguo.llamar(
            "consultar_necesidad", {"necesidad_id": v2["id"]}
        )
        assert not error
        assert consulta_v2["necesidad"]["titulo"] == "vigente en 0.2.0"
        _, error = antiguo.llamar(
            "consultar_necesidad", {"necesidad_id": id_vencida}
        )
        assert error

        nueva, error = antiguo.llamar(
            "publicar_necesidad",
            {
                "titulo": "publicada tras revertir",
                "cuerpo": "0.1.0 sobre base v2",
                "adjuntos": [adjunto("revertida.txt", b"ok")],
                "clave_reintento": "k-revert",
            },
        )
        assert not error
        assert nueva["reintento"] is False
        repetida, error = antiguo.llamar(
            "publicar_necesidad",
            {
                "titulo": "publicada tras revertir",
                "cuerpo": "0.1.0 sobre base v2",
                "clave_reintento": "k-revert",
            },
        )
        assert not error
        assert repetida["reintento"] is True
        assert repetida["id"] == nueva["id"]
        _, error = antiguo.llamar(
            "responder_necesidad",
            {
                "necesidad_id": nueva["id"],
                "cuerpo": "respuesta tras revertir",
                "clave_reintento": "rk-revert",
            },
        )
        assert not error
        boletines, error = antiguo.llamar("consultar_boletines")
        assert not error
        assert [b["novedades"] for b in boletines["boletines"]] == [
            ["boletín vigente v1"]
        ]
    finally:
        antiguo.cerrar()

    almacen = contar(estado)
    assert almacen["necesidades"] == 3
    assert almacen["adjuntos"] == 3

    # Reactualizar al 0.2.0 ya instalado (inactivo) reactiva la versión y
    # encuentra las claves que escribió 0.1.0 sobre la base v2.
    _, reactualizado = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_020)
    )
    assert reactualizado["version_actual"] == "0.2.0"
    assert reactualizado["historial"] == ["0.1.0", "0.2.0"]
    moderno = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        moderno.initialize()
        reintento = moderno.llamar(
            "publicar_necesidad",
            {
                "titulo": "publicada tras revertir",
                "cuerpo": "0.1.0 sobre base v2",
                "clave_reintento": "k-revert",
            },
        )[0]
        assert reintento["reintento"] is True
        assert reintento["id"] == nueva["id"]
        assert reintento["vigente"] is True
    finally:
        moderno.cerrar()


def _instalar_010_y_actualizar_020(tmp_path):
    estado = tmp_path / "estado"
    escribir_padron(estado, {"c1": ["ana"], "c2": ["ana"]})
    fuente_010 = _materializar_010(tmp_path / "fuente-0.1.0")
    bundle_010 = tmp_path / "bundle-0.1.0"
    _gestor(
        "empaquetar", "--origen", str(fuente_010), "--salida", str(bundle_010)
    )
    destino = tmp_path / "instalacion"
    _gestor(
        "instalar",
        "--bundle",
        str(bundle_010),
        "--destino",
        str(destino),
        "--estado",
        str(estado),
    )
    lanzador = destino / "bin" / "cooperacion-mcp"
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor("empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020))
    _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_020)
    )
    return estado, destino, lanzador, bundle_020


def test_c08_reversion_010_retira_con_clave_sin_error_interno(tmp_path):
    estado, destino, lanzador, _ = _instalar_010_y_actualizar_020(tmp_path)
    moderno = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        moderno.initialize()
        para_retirar, error = moderno.llamar(
            "publicar_necesidad",
            {
                "titulo": "se retira tras revertir",
                "cuerpo": "0.2.0",
                "clave_reintento": "k-ret-v2",
            },
        )
        assert not error
    finally:
        moderno.cerrar()

    _, revertido = _gestor("revertir", "--destino", str(destino))
    assert revertido["version_actual"] == "0.1.0"

    antiguo = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        antiguo.initialize()
        # B2: 0.1.0 retira con clave sobre base v2 sin ERROR_INTERNO y sin
        # dejar la solicitud visible; el reintento es idempotente.
        retirada, error = antiguo.llamar(
            "retirar_necesidad",
            {"necesidad_id": para_retirar["id"], "clave_reintento": "ret-v2"},
        )
        assert not error, retirada
        assert retirada["retirada"] is True
        _, error = antiguo.llamar(
            "consultar_necesidad", {"necesidad_id": para_retirar["id"]}
        )
        assert error
        listado, error = antiguo.llamar("listar_necesidades")
        assert not error
        assert para_retirar["id"] not in {n["id"] for n in listado["necesidades"]}
        repetida, error = antiguo.llamar(
            "retirar_necesidad",
            {"necesidad_id": para_retirar["id"], "clave_reintento": "ret-v2"},
        )
        assert not error, repetida
        assert repetida["reintento"] is True
        assert repetida["vigente"] is False
    finally:
        antiguo.cerrar()


def test_c08_reversion_010_no_filtra_vencido_ni_comunidad(tmp_path):
    estado, destino, lanzador, bundle_020 = _instalar_010_y_actualizar_020(tmp_path)

    moderno = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        moderno.initialize()
        solo_c1, error = moderno.llamar(
            "publicar_necesidad",
            {
                "titulo": "solo en c1",
                "cuerpo": "contenido privado de c1",
                "clave_reintento": "k-comunidad",
            },
        )
        assert not error
    finally:
        moderno.cerrar()

    # Otra publicación de 0.2.0 con caducidad corta queda vencida antes de
    # revertir, con su clave aún en la base.
    corto = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="0.0002")
    try:
        corto.initialize()
        vencida, error = corto.llamar(
            "publicar_necesidad",
            {
                "titulo": "vencida en 0.2.0",
                "cuerpo": "cuerpo vencido privado",
                "clave_reintento": "k-vencida-02",
            },
        )
        assert not error
    finally:
        corto.cerrar()
    time.sleep(0.9)

    _, revertido = _gestor("revertir", "--destino", str(destino))
    assert revertido["version_actual"] == "0.1.0"

    antiguo_c1 = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        antiguo_c1.initialize()
        # B3: el lector antiguo no devuelve el cuerpo de la publicación
        # vencida (ya purgada): publica de nuevo, sin reintento ni cuerpo viejo.
        nueva, error = antiguo_c1.llamar(
            "publicar_necesidad",
            {
                "titulo": "nueva tras vencer",
                "cuerpo": "cuerpo nuevo",
                "clave_reintento": "k-vencida-02",
            },
        )
        assert not error, nueva
        assert nueva["reintento"] is False
        assert nueva["id"] != vencida["id"]
        assert nueva["cuerpo"] == "cuerpo nuevo"
        assert "vigente" not in nueva
        _, error = antiguo_c1.llamar(
            "consultar_necesidad", {"necesidad_id": vencida["id"]}
        )
        assert error
    finally:
        antiguo_c1.cerrar()

    # B3: el mismo perfil en c2 no recibe ID ni cuerpo de la publicación de c1.
    antiguo_c2 = ServicioLanzado(lanzador, estado, "ana", "c2", caducidad_horas="24")
    try:
        antiguo_c2.initialize()
        en_c2, error = antiguo_c2.llamar(
            "publicar_necesidad",
            {
                "titulo": "en c2",
                "cuerpo": "texto de c2",
                "clave_reintento": "k-comunidad",
            },
        )
        assert not error, en_c2
        assert en_c2["reintento"] is False
        assert en_c2["id"] != solo_c1["id"]
        assert en_c2["cuerpo"] == "texto de c2"
        listado, error = antiguo_c2.llamar("listar_necesidades")
        assert not error
        assert {n["id"] for n in listado["necesidades"]} == {en_c2["id"]}
        assert solo_c1["id"] not in {n["id"] for n in listado["necesidades"]}
    finally:
        antiguo_c2.cerrar()

    # Volver a 0.2.0 normaliza las claves escritas por 0.1.0 y conserva la
    # idempotencia de la publicación de c2.
    _, reactualizado = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_020)
    )
    assert reactualizado["version_actual"] == "0.2.0"
    moderno_c2 = ServicioLanzado(lanzador, estado, "ana", "c2", caducidad_horas="24")
    try:
        moderno_c2.initialize()
        reintento, error = moderno_c2.llamar(
            "publicar_necesidad",
            {
                "titulo": "en c2",
                "cuerpo": "texto de c2",
                "clave_reintento": "k-comunidad",
            },
        )
        assert not error, reintento
        assert reintento["reintento"] is True
        assert reintento["id"] == en_c2["id"]
        assert reintento["vigente"] is True
    finally:
        moderno_c2.cerrar()


def test_revertir_fallo_al_persistir_no_deja_estado_divergente(tmp_path):
    from distribucion import gestor

    destino = tmp_path / "instalacion"

    fuente_010 = _materializar_010(tmp_path / "fuente-0.1.0")
    bundle_010 = tmp_path / "bundle-0.1.0"
    _gestor(
        "empaquetar", "--origen", str(fuente_010), "--salida", str(bundle_010)
    )
    _gestor(
        "instalar",
        "--bundle",
        str(bundle_010),
        "--destino",
        str(destino),
    )

    fuente_020 = _copiar_fuente(tmp_path / "fuente-0.2.0", "0.2.0")
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor(
        "empaquetar", "--origen", str(fuente_020), "--salida", str(bundle_020)
    )
    _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_020)
    )

    enlace_antes = (destino / "actual").resolve()
    manifiesto_antes = (destino / "instalacion.json").read_text(encoding="utf-8")

    original = gestor._escribir_json

    def _fallo_al_persistir(ruta, datos):
        if Path(ruta).name == gestor.NOMBRE_INSTALACION:
            raise OSError("disco lleno")
        return original(ruta, datos)

    gestor._escribir_json = _fallo_al_persistir
    try:
        with pytest.raises(gestor.GestorError):
            gestor.revertir(destino)
    finally:
        gestor._escribir_json = original

    # Enlace y manifiesto siguen apuntando ambos a 0.2.0.
    assert (destino / "actual").resolve() == enlace_antes
    assert (destino / "actual").resolve() == (
        destino / "versiones" / "0.2.0"
    ).resolve()
    assert (
        destino / "instalacion.json"
    ).read_text(encoding="utf-8") == manifiesto_antes
    proceso, comprobado = _gestor("comprobar", "--destino", str(destino))
    assert proceso.returncode == 0
    assert comprobado["ok"] is True
    assert comprobado["version_actual"] == "0.2.0"
