"""
Cajas permitidas por unidad (preboletas.tipos_caja_unidades, migración 0007): una caja se ofrece y se acepta
solo si está activa, permitida para la fruta y permitida en la unidad. No se valida hacia atrás.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.conftest import LIMON, TEC, YUC, Escenario

MIGRACION_0007 = Path(__file__).resolve().parents[3] / "DB Core" / "sql" / "0007_cajas_por_unidad.sql"


def _catalogo(esc: Escenario, **params: Any) -> list[dict[str, Any]]:
    r = esc.e.cliente.get("/tipos-caja", params=params, headers=esc.comprador["h"])
    assert r.status_code == 200, r.text
    cajas: list[dict[str, Any]] = r.json()
    return cajas


def _movimientos(esc: Escenario) -> list[dict[str, Any]]:
    return esc.e.todos(
        "SELECT descripcion, unidad_negocio_id FROM preboletas.movimientos WHERE tipo = 'tipo_caja' ORDER BY id"
    )


def test_catalogo_filtrado_por_fruta_y_unidad(esc: Escenario) -> None:
    solo_tec = esc.e.caja("Caja Tecomán", unidades=(TEC,))

    def ids(**p: Any) -> set[int]:
        return {c["id"] for c in _catalogo(esc, **p)}

    assert ids(producto_codigo=LIMON, unidad_negocio_id=YUC) == {esc.caja_id}
    assert ids(producto_codigo=LIMON, unidad_negocio_id=TEC) == {esc.caja_id, solo_tec}
    assert ids(producto_codigo=LIMON) == {esc.caja_id, solo_tec}  # sin unidad, como antes
    caja = next(c for c in _catalogo(esc) if c["id"] == solo_tec)
    assert [u["id"] for u in caja["unidades"]] == [TEC] and caja["unidades"][0]["nombre"]


def test_caja_nueva_nace_en_todas_las_unidades(esc: Escenario) -> None:
    r = esc.e.cliente.post("/tipos-caja", json={"nombre": "Caja grande", "kg_por_caja": "20"}, headers=esc.admin["h"])
    assert r.status_code == 201
    caja = next(c for c in _catalogo(esc) if c["id"] == r.json()["id"])
    todas = {u["id"] for u in esc.e.todos("SELECT id FROM core.unidades_negocio")}
    assert {u["id"] for u in caja["unidades"]} == todas


def test_al_crear_se_rechaza_la_caja_no_permitida_en_la_unidad(esc: Escenario) -> None:
    solo_tec = esc.e.caja("Caja Tecomán", unidades=(TEC,))  # permitida para limón, pero no en Yucatán
    r = esc.e.cliente.post(
        "/preboletas",
        json={
            "proveedor_cuenta": "MP2520",
            "producto_codigo": LIMON,
            "unidad_negocio_id": YUC,
            "tipo_caja_id": solo_tec,
            "tipo_negociacion": "cajas",
            "cantidad": 100,
        },
        headers=esc.comprador["h"],
    )
    assert r.status_code == 400 and r.json()["codigo"] == "caja_no_permitida"
    assert "no está permitida en" in r.json()["mensaje"]


def test_al_editar_se_rechaza_la_caja_nueva_no_permitida_en_la_unidad(esc: Escenario) -> None:
    pb = esc.crear_preboleta()  # Yucatán
    solo_tec = esc.e.caja("Caja Tecomán", unidades=(TEC,))
    r = esc.e.cliente.patch(f"/preboletas/{pb['id']}", json={"tipo_caja_id": solo_tec}, headers=esc.comprador["h"])
    assert r.status_code == 400 and r.json()["codigo"] == "caja_no_permitida"
    assert esc.e.cliente.put(f"/tipos-caja/{solo_tec}/unidades/{YUC}", headers=esc.admin["h"]).status_code == 200
    r = esc.e.cliente.patch(f"/preboletas/{pb['id']}", json={"tipo_caja_id": solo_tec}, headers=esc.comprador["h"])
    assert r.status_code == 200, r.text


def test_preboleta_existente_conserva_su_caja(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    # Quitar la unidad siempre se puede, aunque haya preboletas con esa caja.
    assert esc.e.cliente.delete(f"/tipos-caja/{esc.caja_id}/unidades/{YUC}", headers=esc.admin["h"]).status_code == 200
    assert esc.detalle(pb["id"])["preboleta"]["tipo_caja_id"] == esc.caja_id
    # Al editar sin cambiar la caja no se revisa (ni si se manda la misma).
    r = esc.e.cliente.patch(
        f"/preboletas/{pb['id']}", json={"cantidad": 120, "tipo_caja_id": esc.caja_id}, headers=esc.comprador["h"]
    )
    assert r.status_code == 200, r.text
    # Para una preboleta nueva en Yucatán ya no se acepta.
    r = esc.e.cliente.post(
        "/preboletas",
        json={
            "proveedor_cuenta": "MP2520",
            "producto_codigo": LIMON,
            "unidad_negocio_id": YUC,
            "tipo_caja_id": esc.caja_id,
            "tipo_negociacion": "cajas",
            "cantidad": 100,
        },
        headers=esc.comprador["h"],
    )
    assert r.status_code == 400 and r.json()["codigo"] == "caja_no_permitida"


def test_permitir_y_quitar_unidad(esc: Escenario) -> None:
    caja = esc.e.caja("Caja chica", unidades=())
    url = f"/tipos-caja/{caja}/unidades/{TEC}"
    assert esc.e.cliente.put(url, headers=esc.comprador["h"]).status_code == 403
    assert esc.e.cliente.delete(url, headers=esc.comprador["h"]).status_code == 403
    assert esc.e.cliente.put(url, headers=esc.admin["h"]).status_code == 200
    assert esc.e.cliente.put(url, headers=esc.admin["h"]).status_code == 200  # ya estaba: sin otro movimiento
    assert esc.e.cliente.delete(url, headers=esc.admin["h"]).status_code == 200
    assert esc.e.cliente.delete(url, headers=esc.admin["h"]).status_code == 404
    assert esc.e.cliente.put(f"/tipos-caja/{caja}/unidades/999", headers=esc.admin["h"]).status_code == 404
    assert esc.e.cliente.put(f"/tipos-caja/9999/unidades/{TEC}", headers=esc.admin["h"]).status_code == 404
    movs = _movimientos(esc)
    assert [m["unidad_negocio_id"] for m in movs] == [TEC, TEC]
    assert movs[0]["descripcion"].startswith("Caja chica permitida en ")
    assert movs[1]["descripcion"].startswith("Caja chica ya no se permite en ")


def test_migracion_0007_arranca_con_todas_las_unidades(esc: Escenario) -> None:
    """La carga inicial: todas las cajas en todas las unidades, y solo la primera vez."""
    if not MIGRACION_0007.exists():
        pytest.skip(f"No está {MIGRACION_0007}")
    sql = MIGRACION_0007.read_text(encoding="utf-8")
    esc.e.caja("Caja chica")
    esc.e.con.execute("DROP TABLE preboletas.tipos_caja_unidades")
    esc.e.con.execute(sql)
    cajas = esc.e.uno("SELECT count(*) AS n FROM preboletas.tipos_caja")["n"]
    unidades = esc.e.uno("SELECT count(*) AS n FROM core.unidades_negocio")["n"]

    def total() -> int:
        return int(esc.e.uno("SELECT count(*) AS n FROM preboletas.tipos_caja_unidades")["n"])

    assert cajas >= 2 and total() == cajas * unidades
    # Si se vuelve a correr, no repone lo que el Admin quitó.
    esc.e.con.execute(
        "DELETE FROM preboletas.tipos_caja_unidades WHERE tipo_caja_id = %s AND unidad_negocio_id = %s",
        (esc.caja_id, TEC),
    )
    esc.e.con.execute(sql)
    assert total() == cajas * unidades - 1
