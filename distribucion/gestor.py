#!/usr/bin/env python3
"""Gestor de distribución local del MCP de cooperación (solo stdlib).

Instala sin depender del Aprendedor ni de un perfil vivo: copia un paquete
versionado en ``<destino>/versiones/<version>``, mantiene un enlace ``actual``
y un lanzador ``bin/cooperacion-mcp``. El estado (``tablon.db`` y
``padron.json``) vive fuera de las versiones y nunca se toca al actualizar,
fallar una actualización o revertir. Un fallo de actualización deja intacta la
versión actual; ``revertir`` solo acepta versiones cuyo esquema máximo
soportado cubra el esquema ya activo (el esquema v2 exige ≥0.2.0), y el
arranque del servicio purga la caducidad.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

NOMBRE_MANIFIESTO = "MANIFIESTO.json"
NOMBRE_INSTALACION = "instalacion.json"
ESTADO_POR_DEFECTO = "~/.local/state/aprendedor-cooperacion"
_RE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RE_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class GestorError(Exception):
    """Error controlado del gestor de distribución."""


def _hash_fichero(ruta: Path) -> str:
    huella = hashlib.sha256()
    with ruta.open("rb") as fichero:
        for bloque in iter(lambda: fichero.read(65536), b""):
            huella.update(bloque)
    return huella.hexdigest()


def _ignorar_pycache(directorio: str, nombres: list[str]) -> set[str]:
    ignorados = set()
    for nombre in nombres:
        if nombre == "__pycache__" or nombre.endswith(".pyc"):
            ignorados.add(nombre)
    return ignorados


def _version_interfaz_en(directorio: Path) -> str:
    """Importa el paquete en un subproceso aislado y devuelve VERSION_INTERFAZ."""
    entorno = os.environ.copy()
    entorno["PYTHONPATH"] = str(directorio.resolve())
    entorno["PYTHONDONTWRITEBYTECODE"] = "1"
    resultado = subprocess.run(
        [
            sys.executable,
            "-c",
            "import cooperacion.mcp as m; print(m.VERSION_INTERFAZ)",
        ],
        cwd=str(directorio.resolve()),
        env=entorno,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if resultado.returncode != 0:
        detalle = (resultado.stderr or "").strip().splitlines()
        raise GestorError(
            "no se pudo importar el paquete: "
            + (detalle[-1] if detalle else "error desconocido")
        )
    version = resultado.stdout.strip()
    if not _RE_SEMVER.match(version):
        raise GestorError(f"VERSION_INTERFAZ no válida: {version!r}")
    return version


def _esquema_en(directorio: Path) -> int:
    """Importa el paquete y devuelve su esquema máximo soportado.

    Los paquetes anteriores a la declaración del esquema (0.1.0) no exponen
    ``VERSION_ESQUEMA`` y se consideran esquema 1.
    """
    entorno = os.environ.copy()
    entorno["PYTHONPATH"] = str(directorio.resolve())
    entorno["PYTHONDONTWRITEBYTECODE"] = "1"
    resultado = subprocess.run(
        [
            sys.executable,
            "-c",
            "import cooperacion.contrato as c; "
            "print(getattr(c, 'VERSION_ESQUEMA', 1))",
        ],
        cwd=str(directorio.resolve()),
        env=entorno,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if resultado.returncode != 0:
        detalle = (resultado.stderr or "").strip().splitlines()
        raise GestorError(
            "no se pudo importar el paquete: "
            + (detalle[-1] if detalle else "error desconocido")
        )
    texto = resultado.stdout.strip()
    try:
        esquema = int(texto)
    except ValueError:
        raise GestorError(f"VERSION_ESQUEMA no válida: {texto!r}") from None
    if esquema < 1:
        raise GestorError(f"VERSION_ESQUEMA no válida: {texto!r}")
    return esquema


def _esquema_manifiesto(manifiesto: dict) -> int:
    esquema = manifiesto.get("esquema", 1)
    if isinstance(esquema, bool) or not isinstance(esquema, int) or esquema < 1:
        raise GestorError(f"esquema del paquete no válido: {esquema!r}")
    return esquema


def _esquema_instalado(destino: Path, version: str) -> int:
    version_dir = destino / "versiones" / version
    ruta = version_dir / NOMBRE_MANIFIESTO
    if ruta.is_file():
        return _esquema_manifiesto(_leer_json(ruta))
    return _esquema_en(version_dir)


def _resolver_estado(
    estado: str | os.PathLike | None = None,
    *,
    por_defecto: str | os.PathLike | None = None,
) -> Path:
    """Resuelve el directorio de estado como el lanzador y el servicio.

    Prioridad: argumento explícito, ``COOPERACION_ESTADO`` del entorno y,
    si no hay ninguno, el de la instalación o el valor por defecto del
    servicio (``~/.local/state/aprendedor-cooperacion``).
    """
    if estado is not None and str(estado).strip():
        return Path(estado).expanduser().resolve()
    entorno = os.environ.get("COOPERACION_ESTADO", "").strip()
    if entorno:
        return Path(entorno).expanduser().resolve()
    if por_defecto is not None and str(por_defecto).strip():
        return Path(por_defecto).expanduser().resolve()
    return Path(ESTADO_POR_DEFECTO).expanduser().resolve()


def _esquema_estado(estado: str | os.PathLike | None) -> int:
    """Lee ``PRAGMA user_version`` del tablon.db del estado sin mutarlo.

    Una base ausente se considera desconocida/virgen (esquema 0). Una base
    presente se abre en solo lectura real (``mode=ro``) y el esquema se lee
    dentro de una transacción de lectura: en WAL eso da la instantánea
    coherente de lo confirmado (incluidos los frames de ``-wal``) sin
    checkpoint, sin copiar ficheros y sin borrar ``-wal``/``-shm``. Si la
    lectura devuelve BUSY/LOCKED/IOERR, o la base es ilegible o corrupta,
    falla en cerrado con ``GestorError``.
    """
    if not estado:
        return 0
    ruta = Path(estado).expanduser() / "tablon.db"
    if not ruta.exists():
        return 0
    if not ruta.is_file():
        raise GestorError(
            f"la base de estado {ruta} está presente pero no se puede leer"
        )
    uri = ruta.resolve().as_uri() + "?" + _parametros_uri_lectura(ruta)
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.0)
    except sqlite3.OperationalError as exc:
        if _es_error_bloqueo(exc):
            raise GestorError(
                f"la base de estado {ruta} está bloqueada y no se puede "
                "determinar su esquema; operación rechazada"
            ) from None
        raise GestorError(
            f"la base de estado {ruta} es ilegible o está corrupta: {exc}"
        ) from None
    except sqlite3.Error as exc:
        raise GestorError(
            f"la base de estado {ruta} es ilegible o está corrupta: {exc}"
        ) from None
    try:
        con.execute("BEGIN")
        try:
            fila = con.execute("PRAGMA user_version").fetchone()
        finally:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
    except sqlite3.Error as exc:
        if _es_error_bloqueo(exc):
            raise GestorError(
                f"la base de estado {ruta} está bloqueada y no se puede "
                "determinar su esquema; operación rechazada"
            ) from None
        raise GestorError(
            f"la base de estado {ruta} es ilegible o está corrupta: {exc}"
        ) from None
    finally:
        con.close()
    if fila is None or not isinstance(fila[0], int) or fila[0] < 0:
        raise GestorError(
            f"no se pudo leer el esquema de la base de estado {ruta}"
        )
    return int(fila[0])


def _parametros_uri_lectura(ruta: Path) -> str:
    """Elige parámetros de solo lectura sin crear auxiliares ni tocar el WAL.

    Con ``-wal`` presente se lee la base viva con ``mode=ro`` (instantánea
    coherente de lo confirmado, incluidos los frames del WAL). Una base en
    modo WAL sin ``-wal`` tiene todo lo confirmado en el fichero principal:
    abrirla con ``mode=ro`` crearía ``-wal``/``-shm`` vacíos, así que se lee
    con ``immutable=1``, que no crea ni modifica ficheros auxiliares. En
    cualquier otro modo (journal clásico) ``mode=ro`` respeta los bloqueos
    y no crea auxiliares.
    """
    wal = Path(str(ruta) + "-wal")
    if wal.exists():
        return "mode=ro"
    try:
        with ruta.open("rb") as fichero:
            cabecera = fichero.read(100)
    except OSError as exc:
        raise GestorError(
            f"no se pudo leer la base de estado {ruta}: {exc}"
        ) from None
    es_wal = len(cabecera) >= 20 and cabecera[18:20] == b"\x02\x02"
    if es_wal:
        return "mode=ro&immutable=1"
    return "mode=ro"


def _es_error_bloqueo(exc: sqlite3.Error) -> bool:
    texto = str(exc).lower()
    return any(marca in texto for marca in ("locked", "busy", "bloquead"))


def _comprobar_esquema(
    *,
    destino_version: str,
    esquema_destino: int,
    esquema_actual: int,
    esquema_bd: int,
) -> None:
    maximo = max(int(esquema_actual), int(esquema_bd))
    if int(esquema_destino) >= maximo:
        return
    raise GestorError(
        f"esquema incompatible: la versión {destino_version} soporta como "
        f"máximo el esquema {esquema_destino}, pero la instalación usa el "
        f"esquema {maximo}; se requiere una versión con esquema >= {maximo}"
    )


def _mayor(version: str) -> str:
    coincide = _RE_SEMVER.match(version or "")
    if not coincide:
        raise GestorError(f"versión no válida: {version!r}")
    return coincide.group(1)


def _escribir_json(ruta: Path, datos: dict) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_name(ruta.name + f".tmp-{os.getpid()}")
    with temporal.open("w", encoding="utf-8") as fichero:
        json.dump(datos, fichero, ensure_ascii=False, indent=2, sort_keys=True)
        fichero.write("\n")
        fichero.flush()
        os.fsync(fichero.fileno())
    os.replace(temporal, ruta)


def _leer_json(ruta: Path) -> dict:
    try:
        with ruta.open("r", encoding="utf-8") as fichero:
            datos = json.load(fichero)
    except Exception as exc:
        raise GestorError(f"no se pudo leer {ruta}: {exc}") from None
    if not isinstance(datos, dict):
        raise GestorError(f"{ruta} no contiene un objeto JSON")
    return datos


def _version_fuente(origen: Path) -> str:
    fichero = origen / "VERSION"
    if not fichero.is_file():
        raise GestorError("el origen no tiene fichero VERSION")
    version = fichero.read_text(encoding="utf-8").strip()
    if not _RE_VERSION.match(version):
        raise GestorError(f"versión de origen no válida: {version!r}")
    return version


def empaquetar(origen: str | os.PathLike, salida: str | os.PathLike) -> dict:
    origen = Path(origen).resolve()
    salida = Path(salida).resolve()
    if not (origen / "cooperacion").is_dir():
        raise GestorError("el origen no contiene el paquete cooperacion/")
    if salida.exists():
        if not salida.is_dir() or any(salida.iterdir()):
            raise GestorError("la salida de empaquetado ya existe y no está vacía")
    try:
        version = _version_fuente(origen)
        salida.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            origen / "cooperacion",
            salida / "cooperacion",
            ignore=_ignorar_pycache,
        )
        for nombre in ("VERSION", "pyproject.toml"):
            origen_fichero = origen / nombre
            if origen_fichero.is_file():
                shutil.copy2(origen_fichero, salida / nombre)
        version_interfaz = _version_interfaz_en(salida)
        esquema = _esquema_en(salida)
        ficheros: dict[str, str] = {}
        for ruta in sorted(salida.rglob("*")):
            if not ruta.is_file() or ruta.name == NOMBRE_MANIFIESTO:
                continue
            relativa = ruta.relative_to(salida).as_posix()
            ficheros[relativa] = _hash_fichero(ruta)
        manifiesto = {
            "nombre": "cooperacion-mcp",
            "version": version,
            "version_interfaz": version_interfaz,
            "esquema": esquema,
            "ficheros": ficheros,
            "creado": time.time(),
        }
        _escribir_json(salida / NOMBRE_MANIFIESTO, manifiesto)
        return manifiesto
    except Exception:
        if salida.exists() and (salida / NOMBRE_MANIFIESTO).exists():
            pass
        raise


def verificar_bundle(bundle: str | os.PathLike) -> dict:
    bundle = Path(bundle).resolve()
    ruta_manifiesto = bundle / NOMBRE_MANIFIESTO
    if not ruta_manifiesto.is_file():
        raise GestorError("el paquete no tiene MANIFIESTO.json")
    manifiesto = _leer_json(ruta_manifiesto)
    try:
        version = manifiesto["version"]
        version_interfaz = manifiesto["version_interfaz"]
        ficheros = manifiesto["ficheros"]
    except KeyError as exc:
        raise GestorError(f"manifiesto incompleto: falta {exc}") from None
    if not isinstance(version, str) or not _RE_VERSION.match(version):
        raise GestorError("versión del paquete no válida")
    if not isinstance(version_interfaz, str) or not _RE_SEMVER.match(version_interfaz):
        raise GestorError("versión de interfaz del paquete no válida")
    manifiesto["esquema"] = _esquema_manifiesto(manifiesto)
    if not isinstance(ficheros, dict) or not ficheros:
        raise GestorError("manifiesto sin ficheros")
    for relativa, huella in ficheros.items():
        if not isinstance(relativa, str) or not isinstance(huella, str):
            raise GestorError("manifiesto no válido")
        posix = Path(relativa)
        if posix.is_absolute() or ".." in posix.parts:
            raise GestorError("ruta no válida en el manifiesto")
        ruta = bundle / posix
        if not ruta.is_file():
            raise GestorError(f"falta el fichero {relativa}")
        if _hash_fichero(ruta) != huella:
            raise GestorError(f"huella no coincide para {relativa}")
    return manifiesto


def _copiar_bundle(bundle: Path, destino: Path) -> None:
    destino.mkdir(parents=False, exist_ok=False)
    shutil.copytree(bundle, destino, dirs_exist_ok=True, ignore=_ignorar_pycache)


def _cambiar_actual(destino: Path, version: str) -> None:
    version_dir = destino / "versiones" / version
    if not (version_dir / "cooperacion").is_dir():
        raise GestorError(f"la versión {version} no está instalada")
    enlace = destino / "actual"
    temporal = destino / f".actual.tmp-{os.getpid()}"
    try:
        if temporal.exists() or temporal.is_symlink():
            temporal.unlink()
        os.symlink(os.path.join("versiones", version), temporal)
        os.replace(temporal, enlace)
    except OSError as exc:
        raise GestorError(f"no se pudo cambiar la versión activa: {exc}") from None


def _leer_instalacion(destino: Path) -> dict:
    ruta = destino / NOMBRE_INSTALACION
    if not ruta.is_file():
        raise GestorError("el destino no tiene una instalación de cooperacion-mcp")
    instalacion = _leer_json(ruta)
    if not isinstance(instalacion.get("version_actual"), str):
        raise GestorError("instalación sin version_actual")
    if not isinstance(instalacion.get("historial"), list):
        raise GestorError("instalación sin historial")
    return instalacion


def _escribir_lanzador(destino: Path, estado: Path) -> Path:
    bin_dir = destino / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lanzador = bin_dir / "cooperacion-mcp"
    # Ruta al enlace, no al destino resuelto: así una actualización o
    # reversión cambia la versión que arranca el lanzador.
    actual = destino / "actual"
    script = (
        "#!/bin/sh\n"
        'if [ -z "${COOPERACION_ESTADO:-}" ]; then\n'
        f"  COOPERACION_ESTADO={_cita_shell(str(estado))}\n"
        "  export COOPERACION_ESTADO\n"
        "fi\n"
        f"PYTHONPATH={_cita_shell(str(actual))} exec {_cita_shell(sys.executable)} "
        '-m cooperacion.mcp "$@"\n'
    )
    lanzador.write_text(script, encoding="utf-8")
    lanzador.chmod(0o755)
    return lanzador


def _cita_shell(texto: str) -> str:
    return "'" + texto.replace("'", "'\"'\"'") + "'"


def instalar(
    bundle: str | os.PathLike,
    destino: str | os.PathLike,
    estado: str | os.PathLike | None = None,
) -> dict:
    bundle = Path(bundle).resolve()
    destino = Path(destino).resolve()
    if destino.exists() and (not destino.is_dir() or any(destino.iterdir())):
        raise GestorError("el destino debe estar vacío o no existir")
    manifiesto = verificar_bundle(bundle)
    version = manifiesto["version"]
    version_interfaz = manifiesto["version_interfaz"]
    esquema = manifiesto["esquema"]
    estado_path = _resolver_estado(estado)
    _comprobar_esquema(
        destino_version=version,
        esquema_destino=esquema,
        esquema_actual=0,
        esquema_bd=_esquema_estado(estado_path),
    )
    version_dir = destino / "versiones" / version
    try:
        destino.mkdir(parents=True, exist_ok=True)
        (destino / "versiones").mkdir(parents=True, exist_ok=True)
        _copiar_bundle(bundle, version_dir)
        interfaz_importada = _version_interfaz_en(version_dir)
        if interfaz_importada != version_interfaz:
            raise GestorError(
                "la interfaz importada no coincide con el manifiesto"
            )
        esquema_importado = _esquema_en(version_dir)
        if esquema_importado != esquema:
            raise GestorError(
                "el esquema importado no coincide con el manifiesto"
            )
        estado_path.mkdir(parents=True, exist_ok=True)
        _cambiar_actual(destino, version)
        # Re-verificación tras activar: cierra la ventana entre la primera
        # comprobación y la activación (una migración puede confirmarse).
        _comprobar_esquema(
            destino_version=version,
            esquema_destino=esquema,
            esquema_actual=esquema,
            esquema_bd=_esquema_estado(estado_path),
        )
        lanzador = _escribir_lanzador(destino, estado_path)
        instalacion = {
            "nombre": "cooperacion-mcp",
            "version_actual": version,
            "version_interfaz": version_interfaz,
            "esquema": esquema,
            "historial": [version],
            "estado": str(estado_path),
            "instalado": time.time(),
        }
        _escribir_json(destino / NOMBRE_INSTALACION, instalacion)
        return {
            "ok": True,
            "version_actual": version,
            "version_interfaz": version_interfaz,
            "esquema": esquema,
            "destino": str(destino),
            "actual": str((destino / "actual").resolve()),
            "lanzador": str(lanzador),
            "estado": str(estado_path),
        }
    except Exception:
        # Instalación limpia fallida: no dejar una instalación a medias.
        if destino.exists() and not (destino / NOMBRE_INSTALACION).exists():
            shutil.rmtree(destino, ignore_errors=True)
        raise


def actualizar(destino: str | os.PathLike, bundle: str | os.PathLike) -> dict:
    destino = Path(destino).resolve()
    bundle = Path(bundle).resolve()
    instalacion = _leer_instalacion(destino)
    version_actual = instalacion["version_actual"]
    actual_dir = destino / "versiones" / version_actual
    if not (actual_dir / "cooperacion").is_dir():
        raise GestorError("la versión actual no está presente en versiones/")
    manifiesto = verificar_bundle(bundle)
    nueva_version = manifiesto["version"]
    nueva_interfaz = manifiesto["version_interfaz"]
    nueva_esquema = manifiesto["esquema"]
    if _mayor(nueva_interfaz) != _mayor(instalacion["version_interfaz"]):
        raise GestorError(
            "versión de interfaz incompatible: "
            f"{instalacion['version_interfaz']} -> {nueva_interfaz}"
        )
    _comprobar_esquema(
        destino_version=nueva_version,
        esquema_destino=nueva_esquema,
        esquema_actual=_esquema_instalado(destino, version_actual),
        esquema_bd=_esquema_estado(
            _resolver_estado(None, por_defecto=instalacion.get("estado"))
        ),
    )
    version_dir = destino / "versiones" / nueva_version
    reutilizar = version_dir.exists()
    if reutilizar:
        if nueva_version == version_actual:
            raise GestorError(f"la versión {nueva_version} ya está instalada")
        existente = verificar_bundle(version_dir)
        interfaz_existente = _version_interfaz_en(version_dir)
        if (
            existente["version"] != nueva_version
            or existente["version_interfaz"] != nueva_interfaz
            or existente["esquema"] != nueva_esquema
            or interfaz_existente != nueva_interfaz
            or _esquema_en(version_dir) != nueva_esquema
            or existente["ficheros"] != manifiesto["ficheros"]
        ):
            raise GestorError(
                f"la versión {nueva_version} instalada no coincide con el paquete"
            )
    staging = destino / "versiones" / f".staging-{nueva_version}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    instalado = None
    try:
        if not reutilizar:
            _copiar_bundle(bundle, staging)
            interfaz_importada = _version_interfaz_en(staging)
            if interfaz_importada != nueva_interfaz:
                raise GestorError(
                    "la interfaz importada no coincide con el manifiesto"
                )
            if _esquema_en(staging) != nueva_esquema:
                raise GestorError(
                    "el esquema importado no coincide con el manifiesto"
                )
            os.replace(staging, version_dir)
            instalado = version_dir
        _cambiar_actual(destino, nueva_version)
        estado_path = _resolver_estado(None, por_defecto=instalacion.get("estado"))
        try:
            _comprobar_esquema(
                destino_version=nueva_version,
                esquema_destino=nueva_esquema,
                esquema_actual=nueva_esquema,
                esquema_bd=_esquema_estado(estado_path),
            )
        except GestorError as exc:
            try:
                _cambiar_actual(destino, version_actual)
            except GestorError as exc_restauracion:
                raise GestorError(
                    "el esquema dejó de ser compatible tras activar y no se "
                    "pudo restaurar la versión anterior"
                ) from exc_restauracion
            raise GestorError(
                f"{exc}; se restauró la versión {version_actual}"
            ) from exc
        historia = list(instalacion["historial"])
        historia.append(nueva_version)
        nueva_instalacion = dict(instalacion)
        nueva_instalacion.update(
            {
                "version_actual": nueva_version,
                "version_interfaz": nueva_interfaz,
                "esquema": nueva_esquema,
                "historial": historia,
            }
        )
        try:
            _escribir_json(destino / NOMBRE_INSTALACION, nueva_instalacion)
        except Exception:
            _cambiar_actual(destino, version_actual)
            raise
        return {
            "ok": True,
            "version_anterior": version_actual,
            "version_actual": nueva_version,
            "version_interfaz": nueva_interfaz,
            "esquema": nueva_esquema,
            "historial": historia,
            "estado": instalacion.get("estado"),
        }
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if instalado is not None and instalado.exists():
            shutil.rmtree(instalado, ignore_errors=True)
        raise


def revertir(
    destino: str | os.PathLike, a: str | None = None
) -> dict:
    destino = Path(destino).resolve()
    instalacion = _leer_instalacion(destino)
    version_actual = instalacion["version_actual"]
    historia = list(instalacion["historial"])
    if a is None:
        if len(historia) < 2:
            raise GestorError("no hay versión anterior a la que revertir")
        objetivo = historia[-2]
        nueva_historia = historia[:-1]
    else:
        if not _RE_VERSION.match(a):
            raise GestorError("versión de reversión no válida")
        if not (destino / "versiones" / a / "cooperacion").is_dir():
            raise GestorError(f"la versión {a} no está instalada")
        objetivo = a
        if a in historia:
            nueva_historia = historia[: historia.index(a) + 1]
        else:
            nueva_historia = historia + [a]
    objetivo_dir = destino / "versiones" / objetivo
    manifiesto = verificar_bundle(objetivo_dir)
    interfaz = _version_interfaz_en(objetivo_dir)
    esquema = _esquema_en(objetivo_dir)
    if (
        interfaz != manifiesto["version_interfaz"]
        or esquema != manifiesto["esquema"]
    ):
        raise GestorError("la versión a la que se revierte no es coherente")
    _comprobar_esquema(
        destino_version=objetivo,
        esquema_destino=esquema,
        esquema_actual=_esquema_instalado(destino, version_actual),
        esquema_bd=_esquema_estado(
            _resolver_estado(None, por_defecto=instalacion.get("estado"))
        ),
    )
    _cambiar_actual(destino, objetivo)
    estado_path = _resolver_estado(None, por_defecto=instalacion.get("estado"))
    try:
        _comprobar_esquema(
            destino_version=objetivo,
            esquema_destino=esquema,
            esquema_actual=esquema,
            esquema_bd=_esquema_estado(estado_path),
        )
    except GestorError as exc:
        try:
            _cambiar_actual(destino, version_actual)
        except GestorError as exc_restauracion:
            raise GestorError(
                "el esquema dejó de ser compatible tras activar y no se "
                "pudo restaurar la versión anterior"
            ) from exc_restauracion
        raise GestorError(
            f"{exc}; se restauró la versión {version_actual}"
        ) from exc
    nueva_instalacion = dict(instalacion)
    nueva_instalacion.update(
        {
            "version_actual": objetivo,
            "version_interfaz": interfaz,
            "esquema": esquema,
            "historial": nueva_historia,
        }
    )
    try:
        _escribir_json(destino / NOMBRE_INSTALACION, nueva_instalacion)
    except Exception as exc:
        # Compensación: si el manifiesto no se persiste, el enlace vuelve a la
        # versión anterior para no dejar enlace y manifiesto divergentes.
        try:
            _cambiar_actual(destino, version_actual)
        except Exception as exc_restauracion:
            raise GestorError(
                "no se pudo persistir la reversión ni restaurar la versión activa"
            ) from exc_restauracion
        raise GestorError(f"no se pudo persistir la reversión: {exc}") from exc
    return {
        "ok": True,
        "version_anterior": version_actual,
        "version_actual": objetivo,
        "version_interfaz": interfaz,
        "esquema": esquema,
        "historial": nueva_historia,
        "estado": instalacion.get("estado"),
    }


def comprobar(
    destino: str | os.PathLike, requiere: str | None = None
) -> dict:
    destino = Path(destino).resolve()
    instalacion = _leer_instalacion(destino)
    actual = destino / "actual"
    if not actual.exists():
        raise GestorError("no existe el enlace actual")
    actual_dir = actual.resolve()
    manifiesto = verificar_bundle(actual_dir)
    version_importada_interfaz = _version_interfaz_en(actual_dir)
    if version_importada_interfaz != manifiesto["version_interfaz"]:
        raise GestorError("la interfaz instalada no coincide con su manifiesto")
    if _esquema_en(actual_dir) != manifiesto["esquema"]:
        raise GestorError("el esquema instalado no coincide con su manifiesto")
    if instalacion["version_actual"] != manifiesto["version"]:
        raise GestorError("el enlace actual no coincide con instalacion.json")
    compatible = True
    if requiere is not None:
        if not _RE_SEMVER.match(requiere):
            raise GestorError("versión requerida no válida")
        compatible = _mayor(requiere) == _mayor(version_importada_interfaz)
    return {
        "ok": bool(compatible),
        "compatible": bool(compatible),
        "version_actual": manifiesto["version"],
        "version_interfaz": version_importada_interfaz,
        "version_esquema": manifiesto["esquema"],
        "esquema": manifiesto["esquema"],
        "requiere": requiere,
        "actual": str(actual_dir),
        "estado": instalacion.get("estado"),
    }


def main(argv: list[str] | None = None) -> int:
    analizador = argparse.ArgumentParser(
        description="Gestor local de distribución de cooperacion-mcp"
    )
    ordenes = analizador.add_subparsers(dest="orden", required=True)

    empaquetar_p = ordenes.add_parser("empaquetar")
    empaquetar_p.add_argument("--origen", required=True)
    empaquetar_p.add_argument("--salida", required=True)

    instalar_p = ordenes.add_parser("instalar")
    instalar_p.add_argument("--bundle", required=True)
    instalar_p.add_argument("--destino", required=True)
    instalar_p.add_argument("--estado")

    actualizar_p = ordenes.add_parser("actualizar")
    actualizar_p.add_argument("--destino", required=True)
    actualizar_p.add_argument("--bundle", required=True)

    revertir_p = ordenes.add_parser("revertir")
    revertir_p.add_argument("--destino", required=True)
    revertir_p.add_argument("--a")

    comprobar_p = ordenes.add_parser("comprobar")
    comprobar_p.add_argument("--destino", required=True)
    comprobar_p.add_argument("--requiere")

    argumentos = analizador.parse_args(argv)
    try:
        if argumentos.orden == "empaquetar":
            resultado = empaquetar(argumentos.origen, argumentos.salida)
            resultado = {"ok": True, **resultado}
        elif argumentos.orden == "instalar":
            resultado = instalar(
                argumentos.bundle, argumentos.destino, argumentos.estado
            )
        elif argumentos.orden == "actualizar":
            resultado = actualizar(argumentos.destino, argumentos.bundle)
        elif argumentos.orden == "revertir":
            resultado = revertir(argumentos.destino, argumentos.a)
        elif argumentos.orden == "comprobar":
            resultado = comprobar(argumentos.destino, argumentos.requiere)
        else:  # pragma: no cover - argparse lo impide
            raise GestorError("orden desconocida")
        print(json.dumps(resultado, ensure_ascii=False, sort_keys=True))
        return 0 if resultado.get("ok", True) else 1
    except GestorError as exc:
        print(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, sort_keys=True)
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
