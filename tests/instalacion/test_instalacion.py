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


def _gestor(
    *argumentos: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess, dict]:
    entorno = None
    if env is not None:
        entorno = os.environ.copy()
        entorno.update(env)
    proceso = subprocess.run(
        [sys.executable, str(RAIZ / "distribucion" / "gestor.py"), *argumentos],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=entorno,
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
            relativa = ruta.relative_to(estado).as_posix()
            if ruta.name.endswith("-shm"):
                # SQLite actualiza las marcas de lectura del wal-index (-shm)
                # en cualquier lectura de una base WAL; su contenido es
                # transitorio. Se comprueba su presencia, no sus bytes.
                resultado[relativa] = "shm-presente"
                continue
            huella = hashlib.sha256(ruta.read_bytes()).hexdigest()
            resultado[relativa] = huella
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
    assert manifiesto["esquema"] == 1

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
    assert manifiesto_020["esquema"] == 2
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

    # 7. Frontera de esquema: revertir a 0.1.0 (esquema 1) sobre 0.2.0
    # (esquema 2) se rechaza sin tocar nada y deja 0.2.0 operativo.
    proceso, rechazo = _gestor(
        "revertir", "--destino", str(destino), check=False
    )
    assert proceso.returncode == 1
    assert rechazo["ok"] is False
    assert "esquema" in rechazo["error"] and "incompatible" in rechazo["error"]
    assert json.loads((destino / "instalacion.json").read_text(encoding="utf-8"))[
        "version_actual"
    ] == "0.2.0"
    assert (destino / "actual").resolve() == (destino / "versiones" / "0.2.0").resolve()
    assert _huella_estado(estado) == estado_antes
    proceso, comprobado = _gestor("comprobar", "--destino", str(destino))
    assert proceso.returncode == 0 and comprobado["ok"] is True
    assert comprobado["version_actual"] == "0.2.0"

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

    # Revertir a 0.1.0 (esquema 1) sobre la base v2 se rechaza limpiamente:
    # no cambia enlace, manifiesto ni estado, y 0.2.0 sigue operativo.
    proceso, rechazo = _gestor(
        "revertir", "--destino", str(destino), check=False
    )
    assert proceso.returncode == 1
    assert rechazo["ok"] is False
    assert "esquema" in rechazo["error"] and "incompatible" in rechazo["error"]
    assert json.loads((destino / "instalacion.json").read_text(encoding="utf-8"))[
        "version_actual"
    ] == "0.2.0"
    assert json.loads((destino / "instalacion.json").read_text(encoding="utf-8"))[
        "historial"
    ] == ["0.1.0", "0.2.0"]
    assert (destino / "actual").resolve() == (destino / "versiones" / "0.2.0").resolve()
    assert _huella_estado(estado) == estado_020

    moderno = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        moderno.initialize()
        consulta_v1, error = moderno.llamar(
            "consultar_necesidad", {"necesidad_id": v1["id"]}
        )
        assert not error
        assert consulta_v1["necesidad"]["titulo"] == "vigente en 0.1.0"
        consulta_v2, error = moderno.llamar(
            "consultar_necesidad", {"necesidad_id": v2["id"]}
        )
        assert not error
        assert consulta_v2["necesidad"]["titulo"] == "vigente en 0.2.0"
        _, error = moderno.llamar(
            "consultar_necesidad", {"necesidad_id": id_vencida}
        )
        assert error
        repetida, error = moderno.llamar(
            "publicar_necesidad",
            {
                "titulo": "vigente en 0.2.0",
                "cuerpo": "datos v2",
                "clave_reintento": "k-v2",
            },
        )
        assert not error
        assert repetida["reintento"] is True
        assert repetida["id"] == v2["id"]
        assert repetida["vigente"] is True
        boletines, error = moderno.llamar("consultar_boletines")
        assert not error
        assert [b["novedades"] for b in boletines["boletines"]] == [
            ["boletín vigente v1"]
        ]
    finally:
        moderno.cerrar()

    almacen = contar(estado)
    assert almacen["necesidades"] == 2
    assert almacen["adjuntos"] == 2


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


def test_c08_reversion_entre_versiones_compatibles_020_021(tmp_path):
    estado, destino, lanzador, _ = _instalar_010_y_actualizar_020(tmp_path)

    moderno = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        moderno.initialize()
        publicada, error = moderno.llamar(
            "publicar_necesidad",
            {
                "titulo": "compatible 0.2.0",
                "cuerpo": "contenido 0.2.0",
                "clave_reintento": "k-compat",
            },
        )
        assert not error
        _, error = moderno.llamar(
            "publicar_boletin", {"novedades": ["boletín compatible"]}
        )
        assert not error
    finally:
        moderno.cerrar()

    # Actualizar a un 0.2.1 sintético con el mismo esquema 2.
    fuente_021 = _copiar_fuente(tmp_path / "fuente-0.2.1", "0.2.1")
    bundle_021 = tmp_path / "bundle-0.2.1"
    _, manifiesto_021 = _gestor(
        "empaquetar", "--origen", str(fuente_021), "--salida", str(bundle_021)
    )
    assert manifiesto_021["version"] == "0.2.1"
    assert manifiesto_021["esquema"] == 2
    estado_antes = _huella_estado(estado)
    _, actualizado = _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_021)
    )
    assert actualizado["version_actual"] == "0.2.1"
    assert actualizado["esquema"] == 2
    assert actualizado["historial"] == ["0.1.0", "0.2.0", "0.2.1"]
    assert _huella_estado(estado) == estado_antes

    en_021 = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        en_021.initialize()
        reintento, error = en_021.llamar(
            "publicar_necesidad",
            {
                "titulo": "compatible 0.2.0",
                "cuerpo": "contenido 0.2.0",
                "clave_reintento": "k-compat",
            },
        )
        assert not error
        assert reintento["reintento"] is True
        assert reintento["id"] == publicada["id"]
        segunda, error = en_021.llamar(
            "publicar_necesidad",
            {
                "titulo": "compatible 0.2.1",
                "cuerpo": "contenido 0.2.1",
                "clave_reintento": "k-compat-021",
            },
        )
        assert not error
        assert segunda["reintento"] is False
    finally:
        en_021.cerrar()
    estado_021 = _huella_estado(estado)

    # Revertir entre dos versiones compatibles sí funciona y no toca el estado.
    _, revertido = _gestor("revertir", "--destino", str(destino))
    assert revertido["version_actual"] == "0.2.0"
    assert revertido["esquema"] == 2
    assert revertido["historial"] == ["0.1.0", "0.2.0"]
    assert (destino / "actual").resolve() == (destino / "versiones" / "0.2.0").resolve()
    assert _huella_estado(estado) == estado_021
    proceso, comprobado = _gestor("comprobar", "--destino", str(destino))
    assert proceso.returncode == 0 and comprobado["version_actual"] == "0.2.0"
    assert comprobado["esquema"] == 2

    en_020 = ServicioLanzado(lanzador, estado, "ana", "c1", caducidad_horas="24")
    try:
        en_020.initialize()
        listado, error = en_020.llamar("listar_necesidades")
        assert not error
        assert {n["id"] for n in listado["necesidades"]} == {
            publicada["id"],
            segunda["id"],
        }
        reintento_021, error = en_020.llamar(
            "publicar_necesidad",
            {
                "titulo": "compatible 0.2.1",
                "cuerpo": "contenido 0.2.1",
                "clave_reintento": "k-compat-021",
            },
        )
        assert not error
        assert reintento_021["reintento"] is True
        assert reintento_021["id"] == segunda["id"]
        boletines, error = en_020.llamar("consultar_boletines")
        assert not error
        assert [b["novedades"] for b in boletines["boletines"]] == [
            ["boletín compatible"]
        ]
    finally:
        en_020.cerrar()


def test_revertir_fallo_al_persistir_no_deja_estado_divergente(tmp_path):
    from distribucion import gestor

    destino = tmp_path / "instalacion"

    fuente_020 = _copiar_fuente(tmp_path / "fuente-0.2.0", "0.2.0")
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor(
        "empaquetar", "--origen", str(fuente_020), "--salida", str(bundle_020)
    )
    _gestor(
        "instalar",
        "--bundle",
        str(bundle_020),
        "--destino",
        str(destino),
        "--estado",
        str(tmp_path / "estado"),
    )

    fuente_021 = _copiar_fuente(tmp_path / "fuente-0.2.1", "0.2.1")
    bundle_021 = tmp_path / "bundle-0.2.1"
    _gestor(
        "empaquetar", "--origen", str(fuente_021), "--salida", str(bundle_021)
    )
    _gestor(
        "actualizar", "--destino", str(destino), "--bundle", str(bundle_021)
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

    # Enlace y manifiesto siguen apuntando ambos a 0.2.1.
    assert (destino / "actual").resolve() == enlace_antes
    assert (destino / "actual").resolve() == (
        destino / "versiones" / "0.2.1"
    ).resolve()
    assert (
        destino / "instalacion.json"
    ).read_text(encoding="utf-8") == manifiesto_antes
    proceso, comprobado = _gestor("comprobar", "--destino", str(destino))
    assert proceso.returncode == 0
    assert comprobado["ok"] is True
    assert comprobado["version_actual"] == "0.2.1"


def _crear_base_esquema(estado: Path, version: int) -> Path:
    estado.mkdir(parents=True, exist_ok=True)
    ruta = estado / "tablon.db"
    con = sqlite3.connect(str(ruta))
    try:
        con.execute(f"PRAGMA user_version={int(version)}")
        con.execute("CREATE TABLE t(x)")
        con.commit()
    finally:
        con.close()
    return ruta


def _empaquetar_010(tmp_path: Path) -> Path:
    fuente = _materializar_010(tmp_path / "fuente-0.1.0")
    bundle = tmp_path / "bundle-0.1.0"
    _gestor("empaquetar", "--origen", str(fuente), "--salida", str(bundle))
    return bundle


def test_instalar_con_base_bloqueada_falla_en_cerrado(tmp_path):
    estado = tmp_path / "estado"
    ruta_db = _crear_base_esquema(estado, 2)
    bundle_010 = _empaquetar_010(tmp_path)
    destino = tmp_path / "instalacion"

    guion = (
        "import sqlite3, sys, time\n"
        "con = sqlite3.connect(sys.argv[1])\n"
        "con.execute('BEGIN EXCLUSIVE')\n"
        "con.execute('INSERT INTO t VALUES (1)')\n"
        "print('READY', flush=True)\n"
        "time.sleep(30)\n"
    )
    bloqueo = subprocess.Popen(
        [sys.executable, "-c", guion, str(ruta_db)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert bloqueo.stdout is not None
        assert bloqueo.stdout.readline().strip() == "READY"
        proceso, datos = _gestor(
            "instalar",
            "--bundle",
            str(bundle_010),
            "--destino",
            str(destino),
            "--estado",
            str(estado),
            check=False,
        )
    finally:
        bloqueo.kill()
        bloqueo.wait(timeout=5)
        for flujo in (bloqueo.stdout, bloqueo.stderr):
            if flujo is not None and not flujo.closed:
                flujo.close()

    assert proceso.returncode == 1
    assert datos["ok"] is False
    assert "bloqueada" in datos["error"]
    assert not (destino / "instalacion.json").exists()


def test_instalar_con_base_corrupta_falla_en_cerrado(tmp_path):
    estado = tmp_path / "estado"
    estado.mkdir()
    (estado / "tablon.db").write_bytes(b"esto no es una base sqlite valida")
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor("empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020))
    destino = tmp_path / "instalacion"

    proceso, datos = _gestor(
        "instalar",
        "--bundle",
        str(bundle_020),
        "--destino",
        str(destino),
        "--estado",
        str(estado),
        check=False,
    )
    assert proceso.returncode == 1
    assert datos["ok"] is False
    assert "ilegible" in datos["error"] or "corrupta" in datos["error"]
    assert not (destino / "instalacion.json").exists()


def test_instalar_sin_estado_respeta_cooperacion_estado(tmp_path):
    estado = tmp_path / "estado-entorno"
    _crear_base_esquema(estado, 2)
    bundle_010 = _empaquetar_010(tmp_path)
    destino = tmp_path / "instalacion"
    entorno = {"COOPERACION_ESTADO": str(estado)}

    proceso, datos = _gestor(
        "instalar",
        "--bundle",
        str(bundle_010),
        "--destino",
        str(destino),
        check=False,
        env=entorno,
    )
    assert proceso.returncode == 1
    assert datos["ok"] is False
    assert "esquema" in datos["error"] and "incompatible" in datos["error"]
    assert not (destino / "instalacion.json").exists()

    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor("empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020))
    _, instalado = _gestor(
        "instalar",
        "--bundle",
        str(bundle_020),
        "--destino",
        str(destino),
        env=entorno,
    )
    esperado = str(estado.resolve())
    assert instalado["estado"] == esperado
    instalacion = json.loads(
        (destino / "instalacion.json").read_text(encoding="utf-8")
    )
    assert instalacion["estado"] == esperado
    lanzador = (destino / "bin" / "cooperacion-mcp").read_text(encoding="utf-8")
    assert esperado in lanzador


def test_instalar_sin_estado_usa_defecto_del_servicio(tmp_path):
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor("empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020))
    destino = tmp_path / "instalacion"
    identidad = {
        "COOPERACION_ESTADO": "",
        "HOME": str(tmp_path / "home"),
    }
    _, instalado = _gestor(
        "instalar",
        "--bundle",
        str(bundle_020),
        "--destino",
        str(destino),
        env=identidad,
    )
    esperado = (
        tmp_path / "home" / ".local" / "state" / "aprendedor-cooperacion"
    ).resolve()
    assert instalado["estado"] == str(esperado)
    assert esperado.is_dir()


def test_revertir_rechazado_con_wal_pendiente_no_toca_el_estado(tmp_path):
    estado, destino, _, _ = _instalar_010_y_actualizar_020(tmp_path)
    ruta_db = estado / "tablon.db"
    guion = (
        "import os, sqlite3, sys\n"
        "con = sqlite3.connect(sys.argv[1])\n"
        "con.execute('PRAGMA journal_mode=WAL')\n"
        "con.execute('PRAGMA user_version=2')\n"
        "con.execute('CREATE TABLE t(x)')\n"
        "con.execute('INSERT INTO t VALUES (1)')\n"
        "con.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run(
        [sys.executable, "-c", guion, str(ruta_db)],
        check=True,
        timeout=30,
    )
    assert (estado / "tablon.db-wal").is_file()
    assert (estado / "tablon.db-shm").is_file()
    antes = _huella_estado(estado)

    proceso, datos = _gestor(
        "revertir",
        "--destino",
        str(destino),
        check=False,
        env={"COOPERACION_ESTADO": ""},
    )
    assert proceso.returncode == 1
    assert datos["ok"] is False
    assert "esquema" in datos["error"] and "incompatible" in datos["error"]
    assert _huella_estado(estado) == antes
    assert (estado / "tablon.db-wal").is_file()
    assert (estado / "tablon.db-shm").is_file()


def test_instalar_010_rechaza_migracion_pendiente_en_wal_con_exclusivo(tmp_path):
    """Astra 1: migración 1→2 sin confirmar en WAL con BEGIN EXCLUSIVE.

    El gestor no debe instalar 0.1.0 (esquema 1) mientras hay una migración
    pendiente: la lectura directa en solo lectura da BUSY/LOCKED y falla en
    cerrado sin tocar el estado ni dejar una instalación incompatible activa.
    """
    estado = tmp_path / "estado"
    ruta_db = _crear_base_esquema(estado, 1)
    bundle_010 = _empaquetar_010(tmp_path)
    destino = tmp_path / "instalacion"

    guion = (
        "import sqlite3, sys\n"
        "con = sqlite3.connect(sys.argv[1])\n"
        "con.execute('PRAGMA journal_mode=WAL')\n"
        "con.execute('PRAGMA locking_mode=EXCLUSIVE')\n"
        "con.execute('BEGIN EXCLUSIVE')\n"
        "con.execute('PRAGMA user_version=2')\n"
        "con.execute('INSERT INTO t VALUES (1)')\n"
        "print('READY', flush=True)\n"
        "sys.stdin.readline()\n"
        "con.commit()\n"
        "con.close()\n"
        "print('COMMITTED', flush=True)\n"
    )
    bloqueo = subprocess.Popen(
        [sys.executable, "-c", guion, str(ruta_db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert bloqueo.stdout is not None and bloqueo.stdin is not None
        assert bloqueo.stdout.readline().strip() == "READY"
        assert (estado / "tablon.db-wal").is_file()
        antes = _huella_estado(estado)

        proceso, datos = _gestor(
            "instalar",
            "--bundle",
            str(bundle_010),
            "--destino",
            str(destino),
            "--estado",
            str(estado),
            check=False,
        )

        # Rechazo en cerrado y estado intacto (base y WAL sin tocar).
        assert proceso.returncode == 1
        assert datos["ok"] is False
        assert "bloqueada" in datos["error"]
        assert not (destino / "instalacion.json").exists()
        assert _huella_estado(estado) == antes
        assert (estado / "tablon.db-wal").is_file()

        # Al confirmar la migración, el esquema queda en 2 y no hay 0.1.0
        # instalada que quede activa e incompatible.
        bloqueo.stdin.write("commit\n")
        bloqueo.stdin.flush()
        assert bloqueo.stdout.readline().strip() == "COMMITTED"
        bloqueo.wait(timeout=10)
    finally:
        if bloqueo.poll() is None:
            bloqueo.kill()
        bloqueo.wait(timeout=5)
        for flujo in (bloqueo.stdin, bloqueo.stdout, bloqueo.stderr):
            if flujo is not None and not flujo.closed:
                try:
                    flujo.close()
                except OSError:
                    pass

    con = sqlite3.connect(str(ruta_db))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        con.close()
    assert not (destino / "instalacion.json").exists()
    assert not (destino / "actual").exists() and not (destino / "actual").is_symlink()


def test_instalar_010_rechaza_esquema_2_tras_checkpoint_durante_comprobacion(
    tmp_path,
):
    """Astra 2: la última conexión se cierra y hace checkpoint durante la
    comprobación simulada.

    Con la copia secuencial de db/-wal/-shm se podía capturar la cabecera
    antigua (esquema 1) y perder el WAL ya fusionado. La lectura directa en
    solo lectura ve el esquema 2 confirmado tras el checkpoint y rechaza.
    """
    from distribucion import gestor

    estado = tmp_path / "estado"
    estado.mkdir()
    ruta_db = estado / "tablon.db"
    escritor = sqlite3.connect(str(ruta_db))
    try:
        escritor.execute("PRAGMA journal_mode=WAL")
        escritor.execute("CREATE TABLE t(x)")
        escritor.execute("PRAGMA user_version=1")
        escritor.commit()
        escritor.execute("PRAGMA user_version=2")
        escritor.commit()
        assert (estado / "tablon.db-wal").is_file()

        bundle_010 = _empaquetar_010(tmp_path)
        destino = tmp_path / "instalacion"
        real_connect = sqlite3.connect
        cerrado = {"hecho": False}

        def connect_con_checkpoint(*args, **kwargs):
            # Simula que la última conexión se cierra justo durante la
            # comprobación: su close ejecuta el checkpoint y retira el WAL.
            if not cerrado["hecho"]:
                cerrado["hecho"] = True
                escritor.close()
            return real_connect(*args, **kwargs)

        gestor.sqlite3.connect = connect_con_checkpoint
        try:
            with pytest.raises(gestor.GestorError) as excinfo:
                gestor.instalar(
                    bundle_010,
                    destino,
                    estado,
                )
        finally:
            gestor.sqlite3.connect = real_connect
        assert cerrado["hecho"] is True
        assert "esquema" in str(excinfo.value)
        assert "incompatible" in str(excinfo.value)
        assert not (destino / "instalacion.json").exists()
        assert not (destino / "actual").exists() and not (destino / "actual").is_symlink()
    finally:
        try:
            escritor.close()
        except sqlite3.Error:
            pass


def test_toctou_esquema_tras_activar_restaura_version_anterior(tmp_path):
    """Si el esquema cambia entre la comprobación y la activación, el gestor
    deshace el cambio: el enlace y el manifiesto vuelven a la versión previa."""
    from distribucion import gestor

    estado = tmp_path / "estado"
    _crear_base_esquema(estado, 1)
    bundle_010 = _empaquetar_010(tmp_path)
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
    bundle_020 = tmp_path / "bundle-0.2.0"
    _gestor("empaquetar", "--origen", str(RAIZ), "--salida", str(bundle_020))

    enlace_antes = (destino / "actual").resolve()
    manifiesto_antes = (destino / "instalacion.json").read_text(encoding="utf-8")
    original = gestor._cambiar_actual

    def _cambiar_actual_con_migracion(ruta, version):
        original(ruta, version)
        if version == "0.2.0":
            con = sqlite3.connect(str(estado / "tablon.db"))
            try:
                con.execute("PRAGMA user_version=3")
                con.commit()
            finally:
                con.close()

    gestor._cambiar_actual = _cambiar_actual_con_migracion
    try:
        with pytest.raises(gestor.GestorError) as excinfo:
            gestor.actualizar(destino, bundle_020)
    finally:
        gestor._cambiar_actual = original

    assert "esquema" in str(excinfo.value)
    assert "incompatible" in str(excinfo.value)
    assert (destino / "actual").resolve() == enlace_antes
    assert (
        destino / "instalacion.json"
    ).read_text(encoding="utf-8") == manifiesto_antes
    assert not (destino / "versiones" / "0.2.0").exists()
    proceso, comprobado = _gestor("comprobar", "--destino", str(destino))
    assert proceso.returncode == 0
    assert comprobado["ok"] is True
    assert comprobado["version_actual"] == "0.1.0"
