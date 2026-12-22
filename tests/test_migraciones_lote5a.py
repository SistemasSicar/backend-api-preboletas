"""
Migraciones 0008 (estructura) y 0009 (datos) de `DB Core\\sql`, con datos viejos de cada caso, y sus reversas.

Cada prueba usa su propia base temporal. El esquema del repositorio ya trae las dos migraciones, así que primero se
deja como estaba antes (con las mismas reversas), se siembran los datos y se aplican. Se omite si no está `DB Core`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from tests.conftest import ADMIN_URL, ESQUEMA, LIMON, YUC, _url_de

SQL = Path(__file__).resolve().parents[3] / "DB Core" / "sql"
M8, M9 = "0008_cancelar_y_marca", "0009_estados_viejos"
R8, R9 = f"{M8}_reversa", f"{M9}_reversa"
ADMIN, COMPRADOR = 1, 2
OMISION = "Cerrada a mano sin cajas; migración 0009"
TABLAS = ("preboletas", "incidencias", "propuestas_precio")

pytestmark = pytest.mark.skipif(not (SQL / f"{M8}.sql").exists(), reason="No está la carpeta DB Core.")


class Base:
    """Base temporal con la estructura de antes de la 0008."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.con: psycopg.Connection[Any] = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        self.estructura_del_repo = self.estructura()
        # Como si la 0009 no hubiera encontrado datos: así se puede deshacer.
        self.con.execute(
            "CREATE TABLE public.respaldo_0009 (tabla TEXT, id BIGINT, datos JSONB, guardado_at TIMESTAMPTZ)"
        )
        self.migrar(R9)
        self.con.execute("DROP TABLE public.respaldo_0009_revertido")
        self.migrar(R8)
        self._sembrar()

    def migrar(self, nombre: str) -> None:
        """Como en pgAdmin: el script completo en una transacción."""
        with psycopg.connect(self.url) as c:
            c.execute((SQL / f"{nombre}.sql").read_text(encoding="utf-8"))

    def todos(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return [dict(f) for f in self.con.execute(sql, params).fetchall()]

    def estructura(self) -> dict[str, str]:
        """Columnas, CHECK y vista: lo que cambian las dos migraciones."""
        filas = self.todos(
            """
            SELECT 'columna ' || attname AS k, format_type(atttypid, atttypmod) AS v FROM pg_attribute
             WHERE attrelid = 'preboletas.preboletas'::regclass AND attnum > 0 AND NOT attisdropped
            UNION ALL
            SELECT 'columna de la vista ' || attname, attnum || ' ' || format_type(atttypid, atttypmod)
              FROM pg_attribute WHERE attrelid = 'preboletas.v_preboletas'::regclass AND attnum > 0
            UNION ALL
            SELECT 'vista', pg_get_viewdef('preboletas.v_preboletas'::regclass)
            UNION ALL
            SELECT 'check ' || conname, pg_get_constraintdef(oid) FROM pg_constraint
             WHERE conrelid = 'preboletas.preboletas'::regclass AND contype = 'c'
            UNION ALL
            SELECT 'permisos de la vista', relacl::text FROM pg_class WHERE oid = 'preboletas.v_preboletas'::regclass
            """
        )
        # pg_dump escribe las listas de texto con otras conversiones de tipo: significan lo mismo.
        sobra = ("::character varying", "::text[]", "::text", "(", ")", " ", "\n")
        limpio = {}
        for f in filas:
            v = str(f["v"])
            for s in sobra if f["k"] == "vista" or f["k"].startswith("check") else ():
                v = v.replace(s, "")
            limpio[str(f["k"])] = v
        return limpio

    def datos(self) -> dict[str, Any]:
        """Todas las filas que puede tocar la 0009, sin la hora de actualización ni la columna nueva."""
        return {
            t: self.todos(f"SELECT to_jsonb(x) - 'actualizado_at' - 'motivo_cancelacion' AS f FROM preboletas.{t} x "
                          "ORDER BY id")
            for t in TABLAS
        }  # fmt: skip

    # ---------------------------- datos ----------------------------
    def _sembrar(self) -> None:
        self.con.execute("INSERT INTO core.unidades_negocio (id, nombre) VALUES (%s, 'Yucatán')", (YUC,))
        for correo in ("admin@sicar.com.mx", "comprador@sicar.com.mx"):
            self.con.execute(
                "INSERT INTO core.colaboradores (nombre, correo, unidad_negocio_id) VALUES ('Persona', %s, %s)",
                (correo, YUC),
            )
        self.con.execute("INSERT INTO preboletas.tipos_caja (nombre, kg_por_caja) VALUES ('Caja', 18)")
        self.con.execute(
            "INSERT INTO preboletas.tipos_caja_productos (tipo_caja_id, producto_codigo, producto_nombre) "
            "VALUES (1, %s, 'LIMON MEXICANO')",
            (LIMON,),
        )

    def preboleta(self, resultado: str | None = None, *, a_mano: bool = False) -> int:
        fila = self.con.execute(
            "INSERT INTO preboletas.preboletas (unidad_negocio_id, proveedor_cuenta, proveedor_nombre, comprador_id, "
            "creado_por_id, fecha_llegada, tipo_negociacion, tipo_caja_id, kg_por_caja, cajas_negociadas, "
            "tolerancia_pct, producto_codigo, producto_nombre, cerrada_at, cerrada_por_id, resultado_cierre) "
            "VALUES (%s, 'MP2520', 'CITRICOS', %s, %s, '2026-12-01', 'cajas', 1, 18, 100, 10, %s, 'LIMON MEXICANO', "
            "CASE WHEN %s::text IS NOT NULL THEN '2026-12-02 10:00-06'::timestamptz END, %s, %s) RETURNING id",
            (YUC, COMPRADOR, COMPRADOR, LIMON, resultado, COMPRADOR if a_mano else None, resultado),
        ).fetchone()
        assert fila is not None
        return int(fila["id"])

    def incidencia(self, pb: int, tipo: str, estado: str, comentario: str | None = None) -> None:
        cajas = (None, None, None) if tipo == "cierre_manual" else (0, 90, 90)
        resuelta = (None, None) if estado == "pendiente" else (COMPRADOR, "2026-12-02 10:00-06")
        self.con.execute(
            "INSERT INTO preboletas.incidencias (tipo, unidad_negocio_id, preboleta_id, estado, comentario, "
            "cajas_acumuladas, cajas_limite, cajas_diferencia, resuelto_por_id, resuelto_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (tipo, YUC, pb, estado, comentario, *cajas, *resuelta),
        )

    def carga(self, pb: int, *, cancelada: bool = False) -> int:
        fila = self.con.execute(
            "INSERT INTO preboletas.recepciones (preboleta_id, unidad_negocio_id, cajas_declaradas, via, "
            "basculista_id, cancelada_at, motivo_cancelacion) "
            "VALUES (%s, %s, 50, 'manual', %s, CASE WHEN %s THEN now() END, %s) RETURNING id",
            (pb, YUC, ADMIN, cancelada, "Se fue" if cancelada else None),
        ).fetchone()
        assert fila is not None
        return int(fila["id"])

    def cerrada_sin_cajas(self, observacion: str | None = "No vino") -> int:
        """El caso de la 0009: cerrada a mano sin cargas, con su cierre y su faltante autorizado."""
        pb = self.preboleta("terminado_con_incidencias", a_mano=True)
        self.incidencia(pb, "cierre_manual", "registrada", observacion)
        self.incidencia(pb, "faltante", "autorizada", f"Autorizado al cerrar a mano: {observacion}")
        return pb

    def fila(self, pb: int) -> dict[str, Any]:
        return self.todos("SELECT * FROM preboletas.preboletas WHERE id = %s", pb)[0]


@pytest.fixture
def base() -> Iterator[Base]:
    if not ADMIN_URL:
        pytest.skip("Define PRUEBAS_BD_ADMIN_URL para correr las pruebas.")
    try:
        admin = psycopg.connect(_url_de("postgres"), autocommit=True)
    except psycopg.OperationalError as exc:
        pytest.skip(f"No hay PostgreSQL para pruebas ({exc}).")
    nombre = f"preboletas_pruebas_{uuid.uuid4().hex[:8]}"
    admin.execute(f'CREATE DATABASE "{nombre}"')
    try:
        with psycopg.connect(_url_de(nombre), autocommit=True) as c:
            lineas = ESQUEMA.read_text(encoding="utf-8").splitlines()
            c.execute("\n".join(x for x in lineas if not x.startswith("\\")))
        b = Base(_url_de(nombre))
        try:
            yield b
        finally:
            b.con.close()
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{nombre}" WITH (FORCE)')
        admin.close()


def test_estados_viejos_ida_y_vuelta(base: Base) -> None:
    # Pasan a Cancelada:
    normal = base.cerrada_sin_cajas()
    con_pendiente = base.preboleta("terminado_con_incidencias", a_mano=True)  # cierre viejo: faltante sin resolver
    base.incidencia(con_pendiente, "cierre_manual", "registrada", "  Se arrepintió ")
    base.incidencia(con_pendiente, "faltante", "pendiente")
    base.con.execute(
        "INSERT INTO preboletas.propuestas_precio (unidad_negocio_id, preboleta_id, precio_propuesto_kg, "
        "propuesto_por_id) VALUES (%s, %s, 16, %s)",
        (YUC, con_pendiente, COMPRADOR),
    )
    solo_canceladas = base.cerrada_sin_cajas("El camión se regresó")
    base.carga(solo_canceladas, cancelada=True)
    # La base no permite un cierre a mano sin observación; se quita la regla para probar el motivo por omisión.
    base.con.execute("ALTER TABLE preboletas.incidencias DROP CONSTRAINT ck_incidencia_cierre_manual")
    vacia, nula = base.cerrada_sin_cajas("   "), base.cerrada_sin_cajas(None)
    canceladas = {
        normal: "No vino",
        con_pendiente: "Se arrepintió",
        solo_canceladas: "El camión se regresó",
        vacia: OMISION,
        nula: OMISION,
    }
    # Pasan a Terminado con la marca:
    a_mano_con_carga = base.cerrada_sin_cajas("Ya no traerá más")
    base.carga(a_mano_con_carga)
    automatica = base.preboleta("terminado_con_incidencias")
    base.carga(automatica)
    base.incidencia(automatica, "faltante", "pendiente")
    marcadas = {a_mano_con_carga, automatica}
    # No se tocan:
    limpia, abierta = base.preboleta("terminado"), base.preboleta()
    base.carga(limpia)
    datos_viejos, estructura_vieja = base.datos(), base.estructura()
    estados_viejos = {f["id"]: f["estado"] for f in base.todos("SELECT id, estado FROM preboletas.v_preboletas")}
    assert {i for i, e in estados_viejos.items() if e == "terminado_con_incidencias"} == set(canceladas) | marcadas

    # 0008: se puede repetir, no cambia datos y el estado viejo ya se ve como Terminado con la marca.
    base.migrar(M8)
    base.migrar(M8)
    assert base.datos() == datos_viejos
    vista = {f["id"]: f for f in base.todos("SELECT id, estado, con_incidencia FROM preboletas.v_preboletas")}
    for i, viejo in estados_viejos.items():
        esperado = ("terminado", True) if viejo == "terminado_con_incidencias" else (viejo, False)
        assert (vista[i]["estado"], vista[i]["con_incidencia"]) == esperado, i

    # 0009
    base.migrar(M9)
    vista = {f["id"]: f for f in base.todos("SELECT * FROM preboletas.v_preboletas")}
    for i, motivo in canceladas.items():
        v = vista[i]
        assert (v["estado"], v["con_incidencia"], v["motivo_cancelacion"]) == ("cancelada", False, motivo), i
        assert (v["cerrada_por_id"], v["incidencias"], v["propuestas_pendientes"]) == (COMPRADOR, 0, 0), i
        assert v["cerrada_at"].isoformat() == base.fila(i)["cerrada_at"].isoformat()
    for i in marcadas:
        assert (vista[i]["estado"], vista[i]["con_incidencia"]) == ("terminado", True), i
    assert vista[automatica]["incidencias_pendientes"] == 1  # sigue por autorizar
    assert (vista[limpia]["estado"], vista[limpia]["con_incidencia"]) == ("terminado", False)
    assert vista[abierta]["estado"] == "pendiente"
    movs = base.todos("SELECT preboleta_id, descripcion FROM preboletas.movimientos WHERE tipo = 'preboleta_cancelada'")
    assert {m["preboleta_id"] for m in movs} == set(canceladas)
    assert all("(migración 0009)" in m["descripcion"] for m in movs)
    [comentario] = base.todos(
        "SELECT comentario, resuelto_por_id FROM preboletas.incidencias WHERE preboleta_id = %s AND tipo = 'faltante'",
        normal,
    )
    assert comentario == {
        "comentario": "Autorizado al cerrar a mano: No vino | Cancelada: la preboleta pasó a Cancelada",
        "resuelto_por_id": COMPRADOR,
    }
    respaldo = {
        f["tabla"]: f["n"] for f in base.todos("SELECT tabla, count(*) AS n FROM public.respaldo_0009 GROUP BY tabla")
    }
    assert respaldo == {"preboletas": 7, "incidencias": 10, "propuestas_precio": 1}
    # Queda exactamente la estructura del repositorio.
    assert base.estructura() == base.estructura_del_repo

    # Reversas: vuelven los datos y la estructura; la 0009 se puede aplicar de nuevo.
    base.migrar(R9)
    assert base.datos() == datos_viejos
    base.migrar(M9)
    base.migrar(R9)
    base.migrar(R8)
    assert base.datos() == datos_viejos
    assert base.estructura() == estructura_vieja
    copias = base.todos("SELECT relname FROM pg_class WHERE starts_with(relname, 'respaldo_0009') AND relkind = 'r'")
    assert len(copias) == 2  # las dos veces que se deshizo


def test_no_toca_las_que_tienen_conciliacion_pendiente(base: Base) -> None:
    pb = base.cerrada_sin_cajas()
    base.con.execute(
        "INSERT INTO core.boletas (folio, d365_recid, empresa, unidad_negocio_id, datos_d365) "
        "VALUES ('BMP-1', 1, 'sic', %s, '{}')",
        (YUC,),
    )
    base.con.execute(
        "INSERT INTO preboletas.incidencias (tipo, unidad_negocio_id, preboleta_id, boleta_id, proveedor_esperado, "
        "proveedor_boleta) VALUES ('proveedor_distinto', %s, %s, (SELECT id FROM core.boletas), 'A', 'B')",
        (YUC, pb),
    )
    base.migrar(M8)
    base.migrar(M9)
    assert base.fila(pb)["resultado_cierre"] == "terminado"


def test_trigger_apagado_se_detiene_con_mensaje_claro(base: Base) -> None:
    base.cerrada_sin_cajas()
    base.migrar(M8)
    antes = base.datos()
    base.con.execute("ALTER TABLE preboletas.preboletas DISABLE TRIGGER tg_preboletas_actualizado")
    with pytest.raises(psycopg.errors.RaiseException, match="no se actualiza solo.*No se aplicó nada"):
        base.migrar(M9)
    assert base.datos() == antes
    assert base.todos("SELECT to_regclass('public.respaldo_0009') AS t") == [{"t": None}]
    base.con.execute("ALTER TABLE preboletas.preboletas ENABLE TRIGGER tg_preboletas_actualizado")
    base.migrar(M9)


def test_orden_equivocado(base: Base) -> None:
    pb = base.cerrada_sin_cajas()

    def falla(nombre: str, mensaje: str) -> None:
        with pytest.raises(psycopg.errors.RaiseException, match=mensaje):
            base.migrar(nombre)

    falla(M9, "Falta aplicar la 0008")
    base.migrar(M8)
    falla(R9, "No existe public.respaldo_0009")
    base.migrar(M9)
    falla(M9, "La 0009 ya se aplicó")
    falla(M8, "La 0009 ya se aplicó")
    falla(R8, "Primero hay que deshacer la 0009")
    # Un respaldo incompleto no deshace nada.
    base.con.execute("DELETE FROM public.respaldo_0009 WHERE tabla = 'preboletas' AND id = %s", (pb,))
    falla(R9, "está incompleto")
    assert base.fila(pb)["resultado_cierre"] == "cancelada"


def test_con_canceladas_nuevas_la_0008_ya_no_se_deshace(base: Base) -> None:
    vieja, nueva = base.cerrada_sin_cajas(), base.preboleta()
    base.migrar(M8)
    base.migrar(M9)
    base.con.execute(
        "UPDATE preboletas.preboletas SET cerrada_at = now(), cerrada_por_id = %s, resultado_cierre = 'cancelada', "
        "motivo_cancelacion = 'Con la API nueva' WHERE id = %s",
        (ADMIN, nueva),
    )
    base.migrar(R9)
    assert base.fila(vieja)["resultado_cierre"] == "terminado_con_incidencias"
    assert base.fila(nueva)["motivo_cancelacion"] == "Con la API nueva"
    with pytest.raises(psycopg.errors.RaiseException, match="ya no se puede deshacer"):
        base.migrar(R8)


def test_la_reversa_no_toca_una_que_se_reabrio(base: Base) -> None:
    pb = base.preboleta("terminado_con_incidencias")
    base.carga(pb)
    base.incidencia(pb, "faltante", "autorizada")
    base.migrar(M8)
    base.migrar(M9)
    base.con.execute("UPDATE preboletas.preboletas SET cerrada_at = NULL, resultado_cierre = NULL WHERE id = %s", (pb,))
    base.migrar(R9)
    assert base.fila(pb)["resultado_cierre"] is None
