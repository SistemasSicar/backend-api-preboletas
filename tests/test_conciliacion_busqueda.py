"""Conciliación: pocas sugerencias en el detalle y búsqueda de preboletas por folio o proveedor."""

from __future__ import annotations

from typing import Any

import pytest

from app.integraciones.dataverse import Proveedor
from app.servicios.conciliacion import id_de_folio, patron_contiene
from tests.conftest import LIMON, TEC, YUC, Escenario


def _sin_preboleta(esc: Escenario, proveedor: str = "MP2520") -> dict[str, Any]:
    """Boleta de Yucatán con la báscula libre: incidencia sin_preboleta pendiente."""
    b = esc.e.boleta(YUC, proveedor)
    esc.e.procesar(b)
    return esc.e.uno("SELECT * FROM preboletas.incidencias WHERE boleta_id = %s AND tipo = 'sin_preboleta'", b)


def _buscar(esc: Escenario, inc_id: int, texto: str, quien: dict[str, Any] | None = None) -> Any:
    r = esc.e.cliente.get(
        f"/conciliaciones/{inc_id}/preboletas", params={"buscar": texto}, headers=(quien or esc.comprador)["h"]
    )
    return r


def _ids(r: Any) -> list[int]:
    assert r.status_code == 200, r.text
    return [p["id"] for p in r.json()]


def test_detalle_trae_pocas_sugerencias_del_mismo_proveedor(esc: Escenario) -> None:
    mismas = [esc.crear_preboleta() for _ in range(7)]  # MP2520
    otra = esc.crear_preboleta(proveedor_cuenta="MP3000")
    inc = _sin_preboleta(esc)
    d = esc.e.cliente.get(f"/conciliaciones/{inc['id']}", headers=esc.comprador["h"]).json()
    ids = [p["id"] for p in d["preboletas"]]
    assert len(ids) == 5 and otra["id"] not in ids
    assert all(p["mismo_proveedor"] for p in d["preboletas"])
    assert ids == [p["id"] for p in reversed(mismas)][:5]  # las más recientes primero


def test_detalle_pone_primero_la_preboleta_que_esperaba_el_motor(esc: Escenario) -> None:
    esperada = esc.crear_preboleta(proveedor_cuenta="MP3000")
    esc.entrada(esperada["id"], 100)  # camión en báscula
    mismas = [esc.crear_preboleta() for _ in range(6)]  # MP2520, el de la boleta
    b = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(b)  # proveedor distinto: sugiere la del camión
    inc = esc.e.uno("SELECT * FROM preboletas.incidencias WHERE tipo = 'proveedor_distinto'")
    d = esc.e.cliente.get(f"/conciliaciones/{inc['id']}", headers=esc.comprador["h"]).json()
    ids = [p["id"] for p in d["preboletas"]]
    assert ids[0] == esperada["id"] and len(ids) == 5
    assert set(ids[1:]) <= {m["id"] for m in mismas}
    # Su carga sin boleta viene en el detalle, como antes.
    assert [c["preboleta_id"] for c in d["cargas_sin_boleta"]] == [esperada["id"]]


def test_busca_por_folio_y_por_proveedor(esc: Escenario) -> None:
    a = esc.crear_preboleta()  # MP2520 CITRICOS DEL SURESTE
    b = esc.crear_preboleta(proveedor_cuenta="MP3000")  # LIMONERA DEL GOLFO
    inc = _sin_preboleta(esc)
    folio_b = f"PB-{b['id']:04d}"
    assert _ids(_buscar(esc, inc["id"], folio_b)) == [b["id"]]
    assert _ids(_buscar(esc, inc["id"], folio_b.lower())) == [b["id"]]
    # Solo el número: el folio, y también las cuentas que contengan esos dígitos (MP2520 tiene un 2).
    assert b["id"] in _ids(_buscar(esc, inc["id"], str(b["id"])))
    assert _ids(_buscar(esc, inc["id"], "golfo")) == [b["id"]]
    assert _ids(_buscar(esc, inc["id"], "mp30")) == [b["id"]]  # por cuenta
    assert _ids(_buscar(esc, inc["id"], "CITRICOS")) == [a["id"]]
    assert _ids(_buscar(esc, inc["id"], "limon")) == [b["id"]]
    assert _ids(_buscar(esc, inc["id"], "nadie")) == []
    assert _ids(_buscar(esc, inc["id"], "  ")) == []
    # Mismo orden que las sugerencias: el proveedor de la boleta primero.
    assert _ids(_buscar(esc, inc["id"], "MP")) == [a["id"], b["id"]]
    fila = _buscar(esc, inc["id"], "golfo").json()[0]
    assert fila["folio"] == folio_b and fila["mismo_proveedor"] is False


def test_no_devuelve_preboletas_de_otra_unidad(esc: Escenario) -> None:
    esc.e.tolerancia(TEC, LIMON, "10", esc.admin["id"])
    yuc = esc.crear_preboleta()
    tec = esc.crear_preboleta(unidad_negocio_id=TEC)
    inc = _sin_preboleta(esc)  # boleta de Yucatán
    assert _ids(_buscar(esc, inc["id"], "CITRICOS", esc.admin)) == [yuc["id"]]
    assert _ids(_buscar(esc, inc["id"], f"PB-{tec['id']:04d}", esc.admin)) == []


def test_quien_no_puede_resolver_no_recibe_resultados(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    esc.entrada(pb["id"], 100)
    b = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(b)
    esc.e.actualizar_boleta(b, proveedor_cuenta="MP3000")
    esc.e.procesar(b)  # cambio de proveedor: solo basculista de la unidad o Admin
    inc = esc.e.uno("SELECT * FROM preboletas.incidencias WHERE tipo = 'cambio_proveedor'")
    assert _ids(_buscar(esc, inc["id"], "CITRICOS", esc.comprador)) == []
    assert _ids(_buscar(esc, inc["id"], "CITRICOS", esc.basculista)) == [pb["id"]]
    # Basculista de otra unidad: ni siquiera la ve.
    assert _buscar(esc, inc["id"], "CITRICOS", esc.basculista_tec).status_code == 404
    # Ya resuelta: nadie recibe resultados.
    r = esc.e.cliente.post(
        f"/conciliaciones/{inc['id']}/descartar", json={"comentario": "Compra directa"}, headers=esc.admin["h"]
    )
    assert r.status_code == 200
    for quien in (esc.admin, esc.basculista):
        assert _ids(_buscar(esc, inc["id"], "CITRICOS", quien)) == []


def test_comodines_se_buscan_como_texto(esc: Escenario) -> None:
    esc.e.dataverse.proveedores["MP5000"] = Proveedor("MP5000", "AGRO 100% LIMON_SUR", None)
    con_signos = esc.crear_preboleta(proveedor_cuenta="MP5000")
    esc.crear_preboleta()  # CITRICOS DEL SURESTE
    esc.crear_preboleta(proveedor_cuenta="MP3000")  # LIMONERA DEL GOLFO
    inc = _sin_preboleta(esc)
    assert _ids(_buscar(esc, inc["id"], "%")) == [con_signos["id"]]
    assert _ids(_buscar(esc, inc["id"], "_")) == [con_signos["id"]]
    assert _ids(_buscar(esc, inc["id"], "100%")) == [con_signos["id"]]
    assert _ids(_buscar(esc, inc["id"], "LIMON_")) == [con_signos["id"]]  # "_" no es «cualquier letra»
    assert _ids(_buscar(esc, inc["id"], "\\")) == []
    assert _ids(_buscar(esc, inc["id"], "C%S")) == []  # sin escapar coincidiría con CITRICOS


def test_vincular_un_resultado_de_la_busqueda(esc: Escenario) -> None:
    otro = esc.crear_preboleta(proveedor_cuenta="MP3000")
    carga = esc.entrada(otro["id"], 50)
    esc.e.con.execute(
        "UPDATE preboletas.slots_bascula SET recepcion_id = NULL, ocupado_at = NULL WHERE unidad_negocio_id = %s",
        (YUC,),
    )
    inc = _sin_preboleta(esc)  # MP2520, la báscula ya estaba libre
    [encontrada] = _buscar(esc, inc["id"], "golfo").json()
    r = esc.e.cliente.post(
        f"/conciliaciones/{inc['id']}/vincular",
        json={"preboleta_id": encontrada["id"], "recepcion_id": carga},
        headers=esc.comprador["h"],
    )
    assert r.status_code == 200, r.text
    assert (
        esc.e.uno("SELECT boleta_id FROM preboletas.recepciones WHERE id = %s", carga)["boleta_id"] == inc["boleta_id"]
    )


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [("PB-0123", 123), ("pb-123", 123), ("PB123", 123), ("pb 7", 7), ("0042", 42), ("123", 123), ("PB-", None),
     ("MP2520", None), ("0", None), ("golfo", None)],
)  # fmt: skip
def test_id_de_folio(texto: str, esperado: int | None) -> None:
    assert id_de_folio(texto) == esperado


def test_patron_contiene_escapa_comodines() -> None:
    assert patron_contiene("100%") == "%100\\%%"
    assert patron_contiene("a_b") == "%a\\_b%"
    assert patron_contiene("c\\d") == "%c\\\\d%"
