"""Regresión · migración de una base v1 (con datos) al esquema v2."""

from __future__ import annotations

import json
import sqlite3

from cooperacion.almacen import Almacen
from tests.apoyo import Reloj, adjunto, contar, filas, montar

ESQUEMA_V1 = """
CREATE TABLE necesidades (
    id TEXT PRIMARY KEY,
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    titulo TEXT NOT NULL,
    cuerpo TEXT NOT NULL,
    creada REAL NOT NULL,
    caduca REAL NOT NULL,
    actualizada REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX idx_necesidades_comunidad ON necesidades(comunidad, creada);

CREATE TABLE respuestas (
    id TEXT PRIMARY KEY,
    comunidad TEXT NOT NULL,
    necesidad_id TEXT NOT NULL REFERENCES necesidades(id) ON DELETE CASCADE,
    autor TEXT NOT NULL,
    cuerpo TEXT NOT NULL,
    creada REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX idx_respuestas_necesidad ON respuestas(necesidad_id, creada);

CREATE TABLE adjuntos (
    id TEXT PRIMARY KEY,
    comunidad TEXT NOT NULL,
    necesidad_id TEXT NOT NULL REFERENCES necesidades(id) ON DELETE CASCADE,
    origen_tipo TEXT NOT NULL CHECK (origen_tipo IN ('necesidad', 'respuesta')),
    origen_id TEXT NOT NULL,
    nombre TEXT NOT NULL,
    bytes BLOB NOT NULL,
    huella TEXT NOT NULL,
    autor TEXT NOT NULL,
    procedencia TEXT NOT NULL DEFAULT '',
    creado REAL NOT NULL
);
CREATE INDEX idx_adjuntos_origen ON adjuntos(origen_tipo, origen_id);
CREATE INDEX idx_adjuntos_necesidad ON adjuntos(necesidad_id);

CREATE TABLE eventos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comunidad TEXT NOT NULL,
    tipo TEXT NOT NULL,
    entidad_id TEXT NOT NULL,
    accion TEXT NOT NULL,
    version INTEGER NOT NULL,
    creado REAL NOT NULL
);
CREATE INDEX idx_eventos_comunidad ON eventos(comunidad, id);

CREATE TABLE claves_reintento (
    perfil TEXT NOT NULL,
    operacion TEXT NOT NULL,
    clave TEXT NOT NULL,
    resultado TEXT NOT NULL,
    creado REAL NOT NULL,
    PRIMARY KEY (perfil, operacion, clave)
);

CREATE TABLE boletines (
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    ciclo TEXT,
    novedades TEXT NOT NULL,
    version INTEGER NOT NULL,
    actualizado REAL NOT NULL,
    PRIMARY KEY (comunidad, autor)
);
CREATE INDEX idx_boletines_comunidad ON boletines(comunidad);

CREATE TABLE boletines_versiones (
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    ultima INTEGER NOT NULL,
    PRIMARY KEY (comunidad, autor)
);

CREATE TABLE boletines_claves (
    comunidad TEXT NOT NULL,
    autor TEXT NOT NULL,
    clave TEXT NOT NULL,
    creado REAL NOT NULL,
    PRIMARY KEY (comunidad, autor, clave)
);

PRAGMA user_version = 1;
"""


def _crear_base_v1(estado) -> None:
    estado.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(estado / "tablon.db"))
    try:
        con.executescript(ESQUEMA_V1)
        con.execute(
            """
            INSERT INTO necesidades
                (id, comunidad, autor, titulo, cuerpo, creada, caduca,
                 actualizada, version)
            VALUES ('nec_11111111111111111111111111111111', 'c1', 'ana', 'Necesidad previa', 'Cuerpo previo',
                    1000.0, 1000.0 + 24 * 3600, 1000.0, 1)
            """
        )
        con.execute(
            """
            INSERT INTO respuestas
                (id, comunidad, necesidad_id, autor, cuerpo, creada, version)
            VALUES ('rsp_22222222222222222222222222222222', 'c1', 'nec_11111111111111111111111111111111', 'beto', 'Respuesta previa',
                    1100.0, 1)
            """
        )
        con.execute(
            """
            INSERT INTO adjuntos
                (id, comunidad, necesidad_id, origen_tipo, origen_id, nombre,
                 bytes, huella, autor, procedencia, creado)
            VALUES ('adj_33333333333333333333333333333333', 'c1', 'nec_11111111111111111111111111111111', 'necesidad', 'nec_11111111111111111111111111111111', 'nota.txt',
                    ?, 'huella', 'ana', '', 1050.0)
            """,
            (b"contenido previo",),
        )
        con.execute(
            """
            INSERT INTO eventos
                (comunidad, tipo, entidad_id, accion, version, creado)
            VALUES ('c1', 'necesidad', 'nec_11111111111111111111111111111111', 'alta', 1, 1000.0)
            """
        )
        con.execute(
            """
            INSERT INTO boletines
                (comunidad, autor, ciclo, novedades, version, actualizado)
            VALUES ('c1', 'ana', '2026-01', ?, 1, 1200.0)
            """,
            (json.dumps(["titular guardado"]),),
        )
        con.execute(
            """
            INSERT INTO boletines_versiones (comunidad, autor, ultima)
            VALUES ('c1', 'ana', 1)
            """
        )
        con.execute(
            """
            INSERT INTO claves_reintento (perfil, operacion, clave, resultado, creado)
            VALUES ('ana', 'publicar_necesidad', 'k-antigua', ?, 1000.0)
            """,
            (
                json.dumps(
                    {
                        "id": "nec_11111111111111111111111111111111",
                        "autor": "ana",
                        "titulo": "Necesidad previa",
                        "cuerpo": "Cuerpo previo",
                        "creada": 1000.0,
                        "caduca": 1000.0 + 24 * 3600,
                        "actualizada": 1000.0,
                        "version": 1,
                        "adjuntos": [],
                        "reintento": False,
                    }
                ),
            ),
        )
        con.execute(
            """
            INSERT INTO claves_reintento (perfil, operacion, clave, resultado, creado)
            VALUES ('beto', 'responder_necesidad', 'k-resp-antigua', ?, 1100.0)
            """,
            (
                json.dumps(
                    {
                        "id": "rsp_22222222222222222222222222222222",
                        "necesidad_id": "nec_11111111111111111111111111111111",
                        "autor": "beto",
                        "cuerpo": "Respuesta previa",
                        "creada": 1100.0,
                        "version": 1,
                        "adjuntos": [],
                        "reintento": False,
                    }
                ),
            ),
        )
        con.commit()
    finally:
        con.close()


def test_base_v1_migra_conserva_datos_y_opera(tmp_path):
    estado = tmp_path / "estado"
    _crear_base_v1(estado)
    reloj = Reloj(1000.0)

    # Debe inicializar sin fallar por el índice de columnas nuevas.
    ana = montar(estado, "ana", "c1", reloj, comunidades={"c1": ["ana", "beto"]})
    beto = montar(estado, "beto", "c1", reloj)

    con = sqlite3.connect(str(estado / "tablon.db"))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
        columnas = {
            fila[1] for fila in con.execute("PRAGMA table_info(claves_reintento)")
        }
        assert {"comunidad", "perfil", "operacion", "clave", "entidad_id",
                "resultado", "creado", "caduca"} <= columnas
        indices = {
            fila[1] for fila in con.execute("PRAGMA index_list(claves_reintento)")
        }
        assert "idx_claves_reintento_entidad" in indices
    finally:
        con.close()

    # La caché de reintentos antigua de entidades vivas se conserva; el resto
    # de datos permanece.
    conteo = contar(estado)
    assert conteo["claves_reintento"] == 2
    assert conteo["necesidades"] == 1
    assert conteo["respuestas"] == 1
    assert conteo["adjuntos"] == 1
    assert conteo["eventos"] == 1
    assert conteo["boletines"] == 1
    assert conteo["respuestas_huerfanas"] == 0
    assert conteo["adjuntos_huerfanos"] == 0

    # Lectura de los datos heredados.
    consulta = beto.consultar_necesidad("nec_11111111111111111111111111111111")
    assert consulta["necesidad"]["titulo"] == "Necesidad previa"
    assert [r["id"] for r in consulta["respuestas"]] == ["rsp_22222222222222222222222222222222"]
    assert [a["nombre"] for a in consulta["necesidad"]["adjuntos"]] == ["nota.txt"]
    boletines = beto.consultar_boletines()["boletines"]
    assert boletines[0]["novedades"] == ["titular guardado"]
    assert boletines[0]["version"] == 1

    # Repetir en v2 un envío hecho en v1 no duplica ni recrea nada.
    reintento = ana.publicar_necesidad(
        "Nueva tras migrar", "Cuerpo", adjuntos=[adjunto("a.txt", b"uno")],
        clave_reintento="k-antigua",
    )
    assert reintento["reintento"] is True
    assert reintento["vigente"] is True
    assert reintento["id"] == "nec_11111111111111111111111111111111"
    assert reintento["cuerpo"] == "Cuerpo previo"
    assert contar(estado)["necesidades"] == 1
    assert contar(estado)["adjuntos"] == 1

    # La respuesta v1 también se reintenta sin duplicar.
    reintento_resp = beto.responder_necesidad(
        "nec_11111111111111111111111111111111", "Otra respuesta",
        clave_reintento="k-resp-antigua",
    )
    assert reintento_resp["reintento"] is True
    assert reintento_resp["vigente"] is True
    assert reintento_resp["id"] == "rsp_22222222222222222222222222222222"
    assert contar(estado)["respuestas"] == 1

    repetida = ana.publicar_necesidad(
        "Otra", "Otro", clave_reintento="k-nueva"
    )
    repetida2 = ana.publicar_necesidad(
        "Otra", "Otro", clave_reintento="k-nueva"
    )
    assert repetida2["id"] == repetida["id"]
    assert repetida2["reintento"] is True

    # Publicar boletín tras la migración continúa la versión heredada.
    actualizado = ana.publicar_boletin(["titular nuevo"], ciclo="2026-02",
                                       clave_reintento="b-1")
    assert actualizado["version"] == 2
    assert actualizado["aplicado"] is True
    assert filas(estado, "SELECT COUNT(*) AS n FROM claves_reintento")[0]["n"] >= 1


def test_migracion_v1_descarta_claves_de_entidades_vencidas(tmp_path):
    estado = tmp_path / "estado"
    _crear_base_v1(estado)
    con = sqlite3.connect(str(estado / "tablon.db"))
    try:
        # La entidad heredada vence justo en el instante de migrar.
        con.execute(
            "UPDATE necesidades SET caduca = 1000.0 WHERE id = ?",
            ("nec_11111111111111111111111111111111",),
        )
        con.execute(
            """
            INSERT INTO claves_reintento (perfil, operacion, clave, resultado, creado)
            VALUES ('ana', 'publicar_necesidad', 'k-ausente', ?, 1000.0)
            """,
            (json.dumps({"id": "nec_" + "9" * 32}),),
        )
        con.commit()
    finally:
        con.close()

    Almacen(estado / "tablon.db").inicializar(ahora=1000.0)

    con = sqlite3.connect(str(estado / "tablon.db"))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
        assert con.execute(
            "SELECT COUNT(*) FROM claves_reintento"
        ).fetchone()[0] == 0
    finally:
        con.close()