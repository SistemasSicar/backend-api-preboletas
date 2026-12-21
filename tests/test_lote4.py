"""
Lote 4, lista de Inicio: filtros nuevos de GET /preboletas y las frutas del filtro.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from tests.conftest import LIMON, PERSA, TEC, YUC, Escenario


def _hoy(esc: Escenario) -> date:
    hoy: date = esc.e.uno("SELECT core.hoy() AS d")["d"]
    return hoy


def _lista(esc: Escenario, quien: dict[str, Any] | None = None, **params: Any) -> list[int]:
    r = esc.e.cliente.get("/preboletas", params=params, headers=(quien or esc.admin)["h"])
    assert r.status_code == 200, r.text
    d = r.json()
    ids = [p["id"] for p in d["elementos"]]
    assert d["total"] == len(ids)
    return ids


def _proveedor(esc: Escenario, preboleta: dict[str, Any], cuenta: str, nombre: str) -> None:
    esc.e.con.execute(
        "UPDATE preboletas.preboletas SET proveedor_cuenta = %s, proveedor_nombre = %s WHERE id = %s",
        (cuenta, nombre, preboleta["id"]),
    )


def _con_persa(esc: Escenario) -> int:
    """Caja y tolerancia para la segunda fruta en Yucatán. Devuelve la caja."""
    esc.e.tolerancia(YUC, PERSA, "10", esc.admin["id"])
    return esc.e.caja("Caja persa", frutas=(PERSA,))


# ----------------------------------------------------------------------
# Filtros
# ----------------------------------------------------------------------
@pytest.mark.parametrize("forma", ["PB-{:04d}", "pb {}", "{}", " PB{} "])
def test_filtro_por_folio(esc: Escenario, forma: str) -> None:
    esc.crear_preboleta()
    futura = esc.crear_preboleta(fecha_llegada="2099-01-01")
    # Es un filtro: encuentra también la que no está programada para hoy.
    assert _lista(esc, folio=forma.format(futura["id"])) == [futura["id"]]


def test_folio_invalido_o_ajeno(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    r = esc.e.cliente.get("/preboletas", params={"folio": "ABC"}, headers=esc.admin["h"])
    assert r.status_code == 400 and r.json()["codigo"] == "validacion" and "ABC" in r.json()["mensaje"]
    assert _lista(esc, esc.comprador2, folio=pb["folio"]) == []
    # Vacío = sin filtro.
    r = esc.e.cliente.get("/preboletas", params={"folio": "  "}, headers=esc.admin["h"])
    assert r.json()["sin_filtros"]


def test_filtro_por_proveedor_nombre_o_cuenta(esc: Escenario) -> None:
    a, b = esc.crear_preboleta(), esc.crear_preboleta()
    _proveedor(esc, a, "MP7001", "CÍTRICOS 100% DEL SUR")
    _proveedor(esc, b, "MP8002", "LIMONES 100 NORTE")
    assert _lista(esc, proveedor="cítricos") == [a["id"]]
    assert _lista(esc, proveedor="p800") == [b["id"]]
    assert _lista(esc, proveedor="100") == [b["id"], a["id"]]
    assert _lista(esc, proveedor="100%") == [a["id"]]  # % es texto, no comodín
    assert _lista(esc, proveedor="_") == []
    # La cuenta exacta de siempre sigue igual.
    assert _lista(esc, proveedor_cuenta="MP7001") == [a["id"]]
    assert _lista(esc, proveedor_cuenta="MP700") == []


def test_filtro_por_fruta_y_combinado(esc: Escenario) -> None:
    caja = _con_persa(esc)
    limon = esc.crear_preboleta()
    persa = esc.crear_preboleta(producto_codigo=PERSA, tipo_caja_id=caja)
    assert _lista(esc, producto_codigo=PERSA) == [persa["id"]]
    assert _lista(esc, producto_codigo=LIMON, proveedor="MP2520", estados="pendiente") == [limon["id"]]
    assert _lista(esc, producto_codigo=LIMON, folio=persa["folio"]) == []
    assert _lista(esc, producto_codigo=PERSA, unidad_negocio_id=TEC) == []


def test_fecha_de_creacion_en_dias_de_mexico(esc: Escenario) -> None:
    dia = _hoy(esc) - timedelta(days=10)
    ids = {}
    for clave, momento in {
        "antes": f"{dia - timedelta(days=1)} 23:59:59",
        "primera": f"{dia} 00:00:00",
        "ultima": f"{dia} 23:59:59",
        "despues": f"{dia + timedelta(days=1)} 00:00:00",
    }.items():
        pb = esc.crear_preboleta(fecha_llegada="2099-01-01")
        esc.e.con.execute(
            "UPDATE preboletas.preboletas SET creado_at = %s::timestamp AT TIME ZONE 'America/Mexico_City' "
            "WHERE id = %s",
            (momento, pb["id"]),
        )
        ids[clave] = pb["id"]
    rango: dict[str, Any] = {"desde": dia.isoformat(), "hasta": dia.isoformat()}
    assert _lista(esc, tipo_fecha="creacion", **rango) == [ids["ultima"], ids["primera"]]
    # Por omisión sigue siendo la fecha programada.
    assert _lista(esc, **rango) == []
    assert len(_lista(esc, desde="2099-01-01", hasta="2099-01-01")) == 4


def test_tipo_fecha_solo_no_es_filtro(esc: Escenario) -> None:
    hoy = esc.crear_preboleta()
    esc.crear_preboleta(fecha_llegada="2099-01-01")
    r = esc.e.cliente.get("/preboletas", params={"tipo_fecha": "creacion"}, headers=esc.admin["h"]).json()
    assert r["sin_filtros"] and [p["id"] for p in r["elementos"]] == [hoy["id"]]
    r2 = esc.e.cliente.get("/preboletas", params={"tipo_fecha": "otra"}, headers=esc.admin["h"])
    assert r2.status_code == 422


# ----------------------------------------------------------------------
# GET /preboletas/frutas
# ----------------------------------------------------------------------
def test_frutas_visibles_sin_dataverse(esc: Escenario) -> None:
    caja = _con_persa(esc)
    vieja, nueva = esc.crear_preboleta(), esc.crear_preboleta()
    esc.crear_preboleta(esc.admin, producto_codigo=PERSA, tipo_caja_id=caja)
    esc.e.con.execute(
        "UPDATE preboletas.preboletas SET producto_nombre = CASE id WHEN %s THEN 'VIEJO' ELSE 'NUEVO' END "
        "WHERE id = ANY(%s)",
        (vieja["id"], [vieja["id"], nueva["id"]]),
    )
    esc.e.dataverse.frutas.clear()  # No se consulta D365.

    def frutas(quien: dict[str, Any]) -> list[tuple[str, str]]:
        r = esc.e.cliente.get("/preboletas/frutas", headers=quien["h"])
        assert r.status_code == 200, r.text
        return [(f["codigo"], f["nombre"]) for f in r.json()]

    assert [c for c, _ in frutas(esc.admin)] == [LIMON, PERSA]
    assert frutas(esc.comprador) == [(LIMON, "NUEVO")]  # la persa es del Admin
    assert [c for c, _ in frutas(esc.basculista)] == [LIMON, PERSA]
    assert frutas(esc.basculista_tec) == []
