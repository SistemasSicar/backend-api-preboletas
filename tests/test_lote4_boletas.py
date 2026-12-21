"""Lote 4: GET /boletas (visibilidad, vínculo con la preboleta o la conciliación, filtros y paginación)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from tests.conftest import TEC, YUC, Escenario


def _boletas(esc: Escenario, quien: dict[str, Any] | None = None, **params: Any) -> tuple[list[dict[str, Any]], int]:
    r = esc.e.cliente.get("/boletas", params=params, headers=(quien or esc.admin)["h"])
    assert r.status_code == 200, r.text
    return r.json(), int(r.headers["X-Total-Count"])


def _ids(esc: Escenario, quien: dict[str, Any] | None = None, **params: Any) -> list[int]:
    return [b["id"] for b in _boletas(esc, quien, **params)[0]]


def _una(esc: Escenario, boleta_id: int, quien: dict[str, Any] | None = None) -> dict[str, Any]:
    return next(b for b in _boletas(esc, quien)[0] if b["id"] == boleta_id)


def _ligada(esc: Escenario, quien: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    pb = esc.crear_preboleta(quien)
    esc.entrada(pb["id"], 100)
    boleta = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(boleta)
    return pb, boleta


def test_visibilidad_por_rol(esc: Escenario) -> None:
    """comprador2 es de Tecomán y su preboleta está en Yucatán: ve la boleta por ser suya la preboleta."""
    _, propia = _ligada(esc)
    pb2, de_otro = _ligada(esc, esc.comprador2)
    tecoman = esc.e.boleta(TEC, "MP2520")
    assert set(_ids(esc, esc.admin)) == {propia, de_otro, tecoman}
    assert set(_ids(esc, esc.basculista)) == {propia, de_otro}
    assert _ids(esc, esc.basculista_tec) == [tecoman]
    assert set(_ids(esc, esc.comprador)) == {propia, de_otro}
    assert set(_ids(esc, esc.comprador2)) == {de_otro, tecoman}
    # La preboleta ajena no se revela: «ligada», sin folio ni id.
    ajena = _una(esc, de_otro, esc.comprador)
    assert (ajena["vinculo"], ajena["preboleta_id"], ajena["preboleta_folio"]) == ("ligada", None, None)
    for quien in (esc.comprador2, esc.basculista, esc.admin):
        assert _una(esc, de_otro, quien)["preboleta_folio"] == pb2["folio"]


def test_filtrar_otra_unidad_no_amplia_lo_visible(esc: Escenario) -> None:
    esc.e.boleta(YUC, "MP2520")
    assert _boletas(esc, esc.basculista_tec, unidad_negocio_id=YUC) == ([], 0)


def test_campos_y_pesos(esc: Escenario) -> None:
    pb, boleta = _ligada(esc)
    esc.e.actualizar_boleta(boleta, tara="4000")
    b = _una(esc, boleta)
    assert (b["peso_bruto"], b["tara"], b["peso_neto"], b["estado"]) == (9000, 4000, 5000, "completada")
    assert b["preboleta_id"] == pb["id"] and b["unidad"] == "Yucatán" and b["conciliacion_id"] is None
    assert "datos_d365" not in b and "comprador_id" not in b


def test_vinculo_conciliacion(esc: Escenario) -> None:
    boleta = esc.e.boleta(YUC, "MP2520")
    assert _una(esc, boleta)["vinculo"] == "sin_vincular"  # el motor aún no la ve
    esc.e.procesar(boleta)  # báscula libre: por conciliar
    b = _una(esc, boleta, esc.basculista)
    assert b["vinculo"] == "por_conciliar" and b["preboleta_folio"] is None
    ruta = f"/conciliaciones/{b['conciliacion_id']}"
    assert esc.e.cliente.get(ruta, headers=esc.basculista["h"]).status_code == 200
    esc.e.con.execute(
        "UPDATE preboletas.incidencias SET estado = 'descartada', resuelto_por_id = %s, resuelto_at = now(), "
        "comentario = 'No es nuestra' WHERE id = %s",
        (esc.admin["id"], b["conciliacion_id"]),
    )
    despues = _una(esc, boleta)
    assert (despues["vinculo"], despues["conciliacion_id"]) == ("no_relacionada", b["conciliacion_id"])


def test_cambio_de_proveedor_vuelve_a_por_conciliar(esc: Escenario) -> None:
    """El motor desliga la boleta cuando D365 le cambia el proveedor."""
    _, boleta = _ligada(esc)
    esc.e.actualizar_boleta(boleta, proveedor_cuenta="MP9999")
    esc.e.procesar(boleta)
    inc = esc.e.uno("SELECT id FROM preboletas.incidencias WHERE tipo = 'cambio_proveedor' AND estado = 'pendiente'")
    b = _una(esc, boleta)
    assert (b["vinculo"], b["preboleta_id"], b["conciliacion_id"]) == ("por_conciliar", None, inc["id"])


def test_vinculo_fuera_de_operacion(esc: Escenario) -> None:
    ahora = datetime.now().astimezone()
    vieja = esc.e.boleta(YUC, "MP2520", primera_pesada_at=ahora - timedelta(days=3))  # implementada ayer
    sin_implementar = esc.e.boleta(TEC, "MP2520")
    assert _una(esc, vieja)["vinculo"] == "fuera_de_operacion"
    assert _una(esc, sin_implementar)["vinculo"] == "fuera_de_operacion"


def test_boleta_sin_primera_pesada_no_desaparece(esc: Escenario) -> None:
    boleta = esc.e.boleta(YUC, None, bruto="0")
    hoy = esc.e.uno("SELECT core.hoy() AS d")["d"].isoformat()
    b = _boletas(esc, desde=hoy, hasta=hoy)[0][0]
    assert b["id"] == boleta and b["estado"] == "sin_peso" and b["vinculo"] == "sin_vincular"
    assert b["proveedor_cuenta"] is None and b["primera_pesada_at"] is None


def test_cancelada_en_d365(esc: Escenario) -> None:
    boleta = esc.e.boleta(YUC, "MP2520", estado_d365=200000005)
    assert _una(esc, boleta)["estado_d365_codigo"] == 200000005


def test_filtros_de_fecha_en_dias_de_mexico_y_proveedor(esc: Escenario) -> None:
    def a_las(texto: str) -> int:
        return esc.e.boleta(YUC, "MP2520", primera_pesada_at=datetime.fromisoformat(texto))

    a_las("2026-03-09T23:59:59-06:00")
    primera = a_las("2026-03-10T00:00:00-06:00")
    ultima = a_las("2026-03-10T23:59:59-06:00")
    a_las("2026-03-11T00:00:00-06:00")
    assert _ids(esc, desde="2026-03-10", hasta="2026-03-10") == [ultima, primera]
    otra = esc.e.boleta(YUC, "ZZ_77")
    assert _ids(esc, proveedor="zz_7") == [otra]
    assert _ids(esc, proveedor="proveedor zz") == [otra]
    assert _ids(esc, proveedor="ZZ%") == []
    r = esc.e.cliente.get("/boletas", params={"desde": "2026-03-11", "hasta": "2026-03-10"}, headers=esc.admin["h"])
    assert r.status_code == 400


def test_paginacion_y_total(esc: Escenario) -> None:
    todas = [esc.e.boleta(YUC, "MP2520") for _ in range(5)]
    assert _boletas(esc, limite=2)[1] == 5
    paginas = [i for d in (0, 2, 4) for i in _ids(esc, limite=2, desplazamiento=d)]
    assert paginas == todas[::-1]
    assert esc.e.cliente.get("/boletas", params={"limite": 201}, headers=esc.admin["h"]).status_code == 422
