"""
Nueva preboleta: unidad, fruta, caja y tipo de negociación sugeridos al elegir el proveedor
(GET /proveedores/{cuenta}/sugerencia).
"""

from __future__ import annotations

from typing import Any

from tests.conftest import LIMON, PERSA, TEC, YUC, Escenario

CAMPOS = {
    "unidad_negocio_id",
    "unidad_origen",
    "producto_codigo",
    "producto_nombre",
    "tipo_caja_id",
    "tipo_negociacion",
    "de_ultima_preboleta",
}


def _sugerencia(
    esc: Escenario, cuenta: str, unidad_d365: int | None = None, quien: dict[str, Any] | None = None
) -> dict[str, Any]:
    params = {"unidad_d365": unidad_d365} if unidad_d365 is not None else {}
    r = esc.e.cliente.get(f"/proveedores/{cuenta}/sugerencia", params=params, headers=(quien or esc.comprador)["h"])
    assert r.status_code == 200, r.text
    datos: dict[str, Any] = r.json()
    assert set(datos) == CAMPOS  # nunca el folio ni otros datos de la preboleta
    return datos


def _pausar(esc: Escenario, unidad: int) -> None:
    esc.e.con.execute(
        "UPDATE preboletas.unidades_config SET inicio_operacion_at = NULL WHERE unidad_negocio_id = %s", (unidad,)
    )


def test_con_unidad_en_d365_que_opera(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")  # Yucatán, limón, caja estándar
    esc.e.implementar(TEC, esc.admin["id"])
    s = _sugerencia(esc, "MP3000", unidad_d365=TEC)
    assert s == {
        "unidad_negocio_id": TEC,  # D365 manda sobre la última preboleta
        "unidad_origen": "d365",
        "producto_codigo": LIMON,
        "producto_nombre": "LIMON MEXICANO",
        "tipo_caja_id": esc.caja_id,
        "tipo_negociacion": "cajas",
        "de_ultima_preboleta": True,
    }


def test_sin_unidad_en_d365_toma_la_de_su_ultima_preboleta(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")
    s = _sugerencia(esc, "MP3000")
    assert (s["unidad_negocio_id"], s["unidad_origen"]) == (YUC, "ultima_preboleta")
    assert (s["producto_codigo"], s["tipo_caja_id"], s["de_ultima_preboleta"]) == (LIMON, esc.caja_id, True)
    # Un sitio de D365 que no es una unidad conocida cuenta como «no trae».
    assert _sugerencia(esc, "MP3000", unidad_d365=99)["unidad_negocio_id"] == YUC


def test_unidad_de_d365_sin_implementar_o_en_pausa_no_se_llena(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")  # su última preboleta es de Yucatán, que opera
    s = _sugerencia(esc, "MP3000", unidad_d365=TEC)  # Tecomán no está implementada
    assert (s["unidad_negocio_id"], s["unidad_origen"]) == (None, None)  # no se recurre a la última (decisión a)
    assert s["producto_codigo"] == LIMON and s["tipo_negociacion"] == "cajas"
    assert s["tipo_caja_id"] is None  # sin unidad sugerida no se sugiere caja (se permite por unidad)
    _pausar(esc, YUC)
    assert _sugerencia(esc, "MP3000", unidad_d365=YUC)["unidad_negocio_id"] is None


def test_unidad_de_la_ultima_preboleta_en_pausa_no_se_llena(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")
    _pausar(esc, YUC)
    s = _sugerencia(esc, "MP3000")
    assert (s["unidad_negocio_id"], s["unidad_origen"]) == (None, None)
    assert s["producto_codigo"] == LIMON and s["de_ultima_preboleta"]
    assert s["tipo_caja_id"] is None


def test_caja_inactiva_no_se_llena(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")
    esc.e.con.execute("UPDATE preboletas.tipos_caja SET activo = false WHERE id = %s", (esc.caja_id,))
    s = _sugerencia(esc, "MP3000")
    assert s["tipo_caja_id"] is None
    assert s["producto_codigo"] == LIMON and s["unidad_negocio_id"] == YUC  # lo demás sí


def test_tipo_de_negociacion_de_su_ultima_preboleta(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")  # en cajas
    esc.crear_preboleta(proveedor_cuenta="MP3000", tipo_negociacion="kilos", cantidad=1800)  # la más reciente
    s = _sugerencia(esc, "MP3000")
    assert s["tipo_negociacion"] == "kilos"
    assert set(s) == CAMPOS  # la cantidad nunca se sugiere


def test_caja_no_permitida_en_la_unidad_sugerida_no_se_llena(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")  # Yucatán, caja estándar (permitida en todas)
    esc.e.implementar(TEC, esc.admin["id"])
    esc.e.con.execute(
        "DELETE FROM preboletas.tipos_caja_unidades WHERE tipo_caja_id = %s AND unidad_negocio_id = %s",
        (esc.caja_id, TEC),
    )
    s = _sugerencia(esc, "MP3000", unidad_d365=TEC)  # D365 sugiere Tecomán, donde la caja no se permite
    assert (s["unidad_negocio_id"], s["producto_codigo"], s["tipo_caja_id"]) == (TEC, LIMON, None)
    assert _sugerencia(esc, "MP3000")["tipo_caja_id"] == esc.caja_id  # en Yucatán (su última) sí


def test_proveedor_sin_preboletas_no_llena_nada(esc: Escenario) -> None:
    esc.crear_preboleta()  # de otro proveedor (MP2520)
    assert _sugerencia(esc, "MP3000") == {
        "unidad_negocio_id": None,
        "unidad_origen": None,
        "producto_codigo": None,
        "producto_nombre": None,
        "tipo_caja_id": None,
        "tipo_negociacion": None,
        "de_ultima_preboleta": False,
    }
    # Si D365 trae una unidad que opera, esa sí (no viene de ninguna preboleta).
    s = _sugerencia(esc, "MP3000", unidad_d365=YUC)
    assert (s["unidad_negocio_id"], s["unidad_origen"], s["de_ultima_preboleta"]) == (YUC, "d365", False)
    assert s["producto_codigo"] is None and s["tipo_caja_id"] is None


def test_toma_la_ultima_de_cualquier_comprador(esc: Escenario) -> None:
    caja_persa = esc.e.caja("Caja persa", "20", frutas=(PERSA,))
    esc.e.tolerancia(YUC, PERSA, "10", esc.admin["id"])
    esc.crear_preboleta(proveedor_cuenta="MP3000")  # limón, del comprador
    esc.crear_preboleta(  # persa, de otro comprador: la más reciente
        esc.comprador2, proveedor_cuenta="MP3000", producto_codigo=PERSA, tipo_caja_id=caja_persa
    )
    s = _sugerencia(esc, "MP3000", quien=esc.comprador)  # no puede ver la del otro comprador
    assert (s["producto_codigo"], s["producto_nombre"], s["tipo_caja_id"]) == (PERSA, "LIMON PERSA", caja_persa)


def test_solo_compradores_y_admin(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")
    assert _sugerencia(esc, "MP3000", quien=esc.admin)["producto_codigo"] == LIMON
    r = esc.e.cliente.get("/proveedores/MP3000/sugerencia", headers=esc.basculista["h"])
    assert r.status_code == 403
    r = esc.e.cliente.get("/proveedores/MP3000/sugerencia", params={"unidad_d365": 0}, headers=esc.comprador["h"])
    assert r.status_code == 422


def test_no_consulta_dataverse(esc: Escenario) -> None:
    esc.crear_preboleta(proveedor_cuenta="MP3000")
    esc.e.dataverse.caido = True
    assert _sugerencia(esc, "MP3000", unidad_d365=YUC)["unidad_negocio_id"] == YUC
