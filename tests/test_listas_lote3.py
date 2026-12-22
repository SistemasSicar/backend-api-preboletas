"""
Lote 3: listas con filtros y total (`X-Total-Count`), detalle de una incidencia, marcar avisos hasta un id,
filtro por proveedor en Conciliación, atrasadas de Inicio y la revisión de configuración incompleta.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from tests.conftest import LIMON, PERSA, TEC, YUC, Escenario


# ----------------------------------------------------------------------
# Ayudas
# ----------------------------------------------------------------------
def _hoy(esc: Escenario) -> date:
    fila = esc.e.uno("SELECT core.hoy() AS d")
    hoy: date = fila["d"]
    return hoy


def _incidencia(
    esc: Escenario,
    preboleta: dict[str, Any],
    *,
    tipo: str = "sobre_entrega",
    estado: str = "autorizada",
    dia: date | None = None,
    hora: str = "12:00",
) -> int:
    """Incidencia de cantidad con su `creado_at` en un día y hora de México (sin movimiento: la originó el sistema)."""
    resuelta = estado != "pendiente"
    fila = esc.e.uno(
        """
        INSERT INTO preboletas.incidencias
            (tipo, unidad_negocio_id, preboleta_id, cajas_acumuladas, cajas_limite, cajas_diferencia, estado,
             resuelto_por_id, resuelto_at, comentario, creado_at)
        SELECT %s, p.unidad_negocio_id, p.id, 120, 110, 10, %s, %s, CASE WHEN %s THEN now() END, 'Prueba',
               (COALESCE(%s, core.hoy()) + %s::time)::timestamp AT TIME ZONE 'America/Mexico_City'
          FROM preboletas.preboletas p WHERE p.id = %s
        RETURNING id
        """,
        tipo,
        estado,
        esc.admin["id"] if resuelta else None,
        resuelta,
        dia,
        hora,
        preboleta["id"],
    )
    return int(fila["id"])


def _lista(esc: Escenario, quien: dict[str, Any] | None = None, **params: Any) -> tuple[list[int], int]:
    r = esc.e.cliente.get("/incidencias", params=params, headers=(quien or esc.comprador)["h"])
    assert r.status_code == 200, r.text
    return [i["id"] for i in r.json()], int(r.headers["X-Total-Count"])


def _avisos(esc: Escenario, quien: dict[str, Any], n: int) -> list[int]:
    pb = esc.crear_preboleta()
    filas = esc.e.todos(
        "INSERT INTO preboletas.notificaciones (preboleta_id, destinatario_id, canal, mensaje, estado, enviada_at) "
        "SELECT %s, %s, 'app', 'Aviso ' || g, 'enviada', now() FROM generate_series(1, %s) g RETURNING id",
        pb["id"],
        quien["id"],
        n,
    )
    return sorted(int(f["id"]) for f in filas)


def _sin_leer(esc: Escenario, quien: dict[str, Any]) -> int:
    r = esc.e.cliente.get("/notificaciones/sin-leer", headers=quien["h"])
    assert r.status_code == 200, r.text
    return int(r.json()["total"])


# ----------------------------------------------------------------------
# GET /incidencias: filtros, fechas y total
# ----------------------------------------------------------------------
def test_sin_parametros_responde_como_antes_y_trae_el_total(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    hoy = _hoy(esc)
    vieja = _incidencia(esc, pb, dia=hoy - timedelta(days=40))
    nueva = _incidencia(esc, pb, tipo="faltante", estado="pendiente")
    r = esc.e.cliente.get("/incidencias", headers=esc.comprador["h"])
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert isinstance(cuerpo, list)  # la app espera la lista, no un objeto
    assert [i["id"] for i in cuerpo] == [nueva, vieja]  # pendientes primero
    assert r.headers["X-Total-Count"] == "2"
    primera = cuerpo[0]
    assert primera["proveedor_cuenta"] == "MP2520" and primera["comprador_id"] == esc.comprador["id"]
    assert primera["puede_resolver"] is True and cuerpo[1]["puede_resolver"] is False


def test_las_fechas_son_dias_de_mexico_y_no_esconden_pendientes(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    hoy = _hoy(esc)
    ayer = hoy - timedelta(days=1)
    antes = _incidencia(esc, pb, dia=hoy - timedelta(days=2), hora="23:59")
    justo = _incidencia(esc, pb, dia=ayer, hora="00:01")
    hoy_temprano = _incidencia(esc, pb, dia=hoy, hora="00:01")
    pendiente_vieja = _incidencia(esc, pb, tipo="faltante", estado="pendiente", dia=hoy - timedelta(days=5))

    ids, total = _lista(esc, desde=ayer.isoformat(), hasta=hoy.isoformat())
    assert antes not in ids
    assert set(ids) == {justo, hoy_temprano, pendiente_vieja} and total == 3
    assert ids[0] == pendiente_vieja  # D1: la pendiente vieja se ve, y primero

    ids, _ = _lista(esc, desde=ayer.isoformat(), hasta=ayer.isoformat())
    assert set(ids) == {justo, pendiente_vieja}


def test_desde_posterior_a_hasta_es_400(esc: Escenario) -> None:
    hoy = _hoy(esc)
    r = esc.e.cliente.get(
        "/incidencias",
        params={"desde": hoy.isoformat(), "hasta": (hoy - timedelta(days=1)).isoformat()},
        headers=esc.comprador["h"],
    )
    assert r.status_code == 400 and r.json()["codigo"] == "validacion"


def test_filtra_por_unidad_comprador_tipo_y_proveedor(esc: Escenario) -> None:
    esc.e.tolerancia(TEC, LIMON, "10", esc.admin["id"])
    yuc = esc.crear_preboleta()  # MP2520 CITRICOS DEL SURESTE, de Mariana
    tec = esc.crear_preboleta(esc.comprador2, unidad_negocio_id=TEC, proveedor_cuenta="MP4000")  # HUERTAS TECOMAN
    a = _incidencia(esc, yuc)
    b = _incidencia(esc, tec, tipo="faltante")
    c = _incidencia(esc, yuc, tipo="cierre_manual", estado="registrada")

    assert set(_lista(esc, unidad_negocio_id=TEC)[0]) == {b}
    assert set(_lista(esc, comprador_id=esc.comprador["id"])[0]) == {a, c}
    assert set(_lista(esc, tipos=["sobre_entrega", "cierre_manual"])[0]) == {a, c}
    assert set(_lista(esc, proveedor="huertas")[0]) == {b}  # por nombre, sin importar mayúsculas
    assert set(_lista(esc, proveedor="mp25")[0]) == {a, c}  # por cuenta
    assert _lista(esc, proveedor="%")[0] == []  # % se busca como texto
    assert _lista(esc, proveedor="_")[0] == []


def test_tipo_desconocido_es_422(esc: Escenario) -> None:
    r = esc.e.cliente.get("/incidencias", params={"tipos": ["proveedor_distinto"]}, headers=esc.comprador["h"])
    assert r.status_code == 422


def test_pagina_con_desplazamiento(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    ids = [_incidencia(esc, pb, hora=f"10:{m:02d}") for m in range(5)]
    pagina1, total = _lista(esc, limite=2)
    pagina3, _ = _lista(esc, limite=2, desplazamiento=4)
    assert total == 5
    assert pagina1 == [ids[4], ids[3]] and pagina3 == [ids[0]]


def test_el_basculista_no_ve_incidencias(esc: Escenario) -> None:
    r = esc.e.cliente.get("/incidencias", headers=esc.basculista["h"])
    assert r.status_code == 403


# ----------------------------------------------------------------------
# GET /incidencias/{id}
# ----------------------------------------------------------------------
def test_detalle_de_incidencia_con_quien_la_origino(esc: Escenario) -> None:
    pb = esc.crear_preboleta()  # 100 cajas, máximo 110
    esc.entrada(pb["id"], 150)  # sobre-entrega, la origina el basculista
    inc = esc.e.uno("SELECT id FROM preboletas.incidencias WHERE preboleta_id = %s", pb["id"])
    r = esc.e.cliente.get(f"/incidencias/{inc['id']}", headers=esc.comprador2["h"])  # cualquier comprador
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["tipo"] == "sobre_entrega" and d["estado"] == "pendiente" and d["puede_resolver"] is True
    assert d["creado_por"] == "Luis Basculista"
    assert d["cajas_acumuladas"] == 150 and d["cajas_acumuladas_actual"] == 150 and d["cajas_limite"] == 110
    assert d["estado_preboleta"] == "en_bascula" and d["producto_nombre"] == "LIMON MEXICANO"
    assert d["preboleta_visible"] is False  # comprador2 no es el dueño


def test_detalle_de_incidencia_del_sistema(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    inc = _incidencia(esc, pb)
    d = esc.e.cliente.get(f"/incidencias/{inc}", headers=esc.admin["h"]).json()
    assert d["creado_por"] == "Sistema" and d["puede_resolver"] is False


def test_detalle_de_incidencia_404_y_403(esc: Escenario) -> None:
    b = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(b)  # sin_preboleta: es de conciliación, no de cantidad
    conc = esc.e.uno("SELECT id FROM preboletas.incidencias WHERE boleta_id = %s", b)
    assert esc.e.cliente.get(f"/incidencias/{conc['id']}", headers=esc.admin["h"]).status_code == 404
    assert esc.e.cliente.get("/incidencias/999999", headers=esc.admin["h"]).status_code == 404
    pb = esc.crear_preboleta()
    inc = _incidencia(esc, pb)
    assert esc.e.cliente.get(f"/incidencias/{inc}", headers=esc.basculista["h"]).status_code == 403


# ----------------------------------------------------------------------
# Propuestas y avisos: desplazamiento y total
# ----------------------------------------------------------------------
def test_propuestas_con_total_y_desplazamiento(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    for _ in range(3):
        pb = esc.crear_preboleta()
        r = esc.e.cliente.post(
            f"/preboletas/{pb['id']}/propuestas", json={"precio_kg": "17"}, headers=esc.comprador["h"]
        )
        assert r.status_code in (200, 201), r.text
    r = esc.e.cliente.get("/propuestas", params={"limite": 2}, headers=esc.admin["h"])
    assert r.status_code == 200 and len(r.json()) == 2 and r.headers["X-Total-Count"] == "3"
    r = esc.e.cliente.get("/propuestas", params={"limite": 2, "desplazamiento": 2}, headers=esc.admin["h"])
    assert len(r.json()) == 1
    # La visibilidad no cambia: el basculista no ve ninguna.
    r = esc.e.cliente.get("/propuestas", headers=esc.basculista["h"])
    assert r.json() == [] and r.headers["X-Total-Count"] == "0"


def test_avisos_con_total_y_desplazamiento(esc: Escenario) -> None:
    ids = _avisos(esc, esc.comprador, 5)
    r = esc.e.cliente.get("/notificaciones", params={"limite": 2, "desplazamiento": 1}, headers=esc.comprador["h"])
    assert r.status_code == 200
    assert [a["id"] for a in r.json()] == [ids[3], ids[2]]
    assert r.headers["X-Total-Count"] == "5"
    r = esc.e.cliente.get("/notificaciones/envios", params={"limite": 1}, headers=esc.admin["h"])
    assert r.status_code == 200 and int(r.headers["X-Total-Count"]) >= 5


# ----------------------------------------------------------------------
# POST /notificaciones/leidas con hasta_id
# ----------------------------------------------------------------------
def test_hasta_id_marca_tambien_los_que_no_cabian_en_la_lista(esc: Escenario) -> None:
    ids = _avisos(esc, esc.comprador, 120)
    lista = esc.e.cliente.get("/notificaciones", params={"limite": 100}, headers=esc.comprador["h"]).json()
    mas_nuevo = max(a["id"] for a in lista)
    assert mas_nuevo == ids[-1]
    nuevo = _avisos(esc, esc.comprador, 1)[0]  # llega después de pintar la lista
    r = esc.e.cliente.post("/notificaciones/leidas", json={"hasta_id": mas_nuevo}, headers=esc.comprador["h"])
    assert r.status_code == 200 and r.json()["marcados"] == 120
    assert _sin_leer(esc, esc.comprador) == 1  # solo el que no se vio
    assert esc.e.uno("SELECT leida_at FROM preboletas.notificaciones WHERE id = %s", nuevo)["leida_at"] is None


def test_hasta_id_no_toca_avisos_de_otra_persona(esc: Escenario) -> None:
    mios = _avisos(esc, esc.comprador, 2)
    _avisos(esc, esc.comprador2, 2)
    esc.e.cliente.post("/notificaciones/leidas", json={"hasta_id": mios[-1] + 10}, headers=esc.comprador["h"])
    assert _sin_leer(esc, esc.comprador) == 0 and _sin_leer(esc, esc.comprador2) == 2


def test_ids_y_hasta_id_juntos_es_400(esc: Escenario) -> None:
    ids = _avisos(esc, esc.comprador, 1)
    r = esc.e.cliente.post("/notificaciones/leidas", json={"ids": ids, "hasta_id": ids[0]}, headers=esc.comprador["h"])
    assert r.status_code == 400 and r.json()["codigo"] == "validacion"


# ----------------------------------------------------------------------
# GET /conciliaciones?proveedor=
# ----------------------------------------------------------------------
def test_conciliaciones_por_proveedor(esc: Escenario) -> None:
    b1 = esc.e.boleta(YUC, "MP2520")  # CITRICOS DEL SURESTE
    b2 = esc.e.boleta(YUC, "MP3000")  # LIMONERA DEL GOLFO
    b3 = esc.e.boleta(YUC, "MP3000")
    for b in (b1, b2, b3):
        esc.e.procesar(b)
    inc3 = esc.e.uno("SELECT id FROM preboletas.incidencias WHERE boleta_id = %s", b3)
    r = esc.e.cliente.post(
        f"/conciliaciones/{inc3['id']}/descartar", json={"comentario": "Compra directa"}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text

    def boletas(**params: Any) -> tuple[list[int], list[int]]:
        d = esc.e.cliente.get("/conciliaciones", params=params, headers=esc.comprador["h"]).json()
        return [p["boleta_id"] for p in d["pendientes"]], [p["boleta_id"] for p in d["resueltas"]]

    assert boletas() == ([b1, b2], [b3])
    assert boletas(proveedor="golfo") == ([b2], [b3])
    assert boletas(proveedor="mp25") == ([b1], [])
    assert boletas(proveedor="%") == ([], [])

    # También por el folio de la boleta: completo, en minúsculas o solo una parte del número.
    for boleta, folio in ((b1, "BMP-000041614"), (b2, "BMP-000041615"), (b3, "BMP-000051614")):
        esc.e.con.execute("UPDATE core.boletas SET folio = %s WHERE id = %s", (folio, boleta))
    assert boletas(proveedor="BMP-000041614") == ([b1], [])
    assert boletas(proveedor=" bmp-000051614 ") == ([], [b3])
    assert boletas(proveedor="1614") == ([b1], [b3])
    assert boletas(proveedor="4161") == ([b1, b2], [])
    assert boletas(proveedor="BMP_0000") == ([], [])  # "_" no es «cualquier letra»


def test_conciliaciones_por_folio_respeta_la_unidad(esc: Escenario) -> None:
    b = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(b)
    folio = esc.e.uno("SELECT folio FROM core.boletas WHERE id = %s", b)["folio"]
    for quien, esperado in ((esc.basculista, [b]), (esc.basculista_tec, [])):
        d = esc.e.cliente.get("/conciliaciones", params={"proveedor": folio}, headers=quien["h"]).json()
        assert [p["boleta_id"] for p in d["pendientes"]] == esperado


# ----------------------------------------------------------------------
# Inicio: atrasadas sobre el total
# ----------------------------------------------------------------------
def test_atrasadas_cuenta_las_que_no_caben_en_el_limite(esc: Escenario) -> None:
    hoy = _hoy(esc)
    for _ in range(3):
        esc.crear_preboleta(esc.admin, fecha_llegada=(hoy - timedelta(days=3)).isoformat())
    esc.crear_preboleta()  # de hoy
    r = esc.e.cliente.get("/preboletas", params={"limite": 1}, headers=esc.admin["h"])
    d = r.json()
    assert d["sin_filtros"] and d["total"] == 4 and len(d["elementos"]) == 1
    assert d["atrasadas"] == 3


# ----------------------------------------------------------------------
# GET /configuracion/incompleta
# ----------------------------------------------------------------------
def _incompleta(esc: Escenario) -> dict[str, Any]:
    r = esc.e.cliente.get("/configuracion/incompleta", headers=esc.admin["h"])
    assert r.status_code == 200, r.text
    d: dict[str, Any] = r.json()
    return d


def _de(d: dict[str, Any], unidad: int) -> dict[str, Any]:
    fila: dict[str, Any] = next(u for u in d["unidades"] if u["unidad_negocio_id"] == unidad)
    return fila


def _codigos(frutas: list[dict[str, str]]) -> list[str]:
    return [f["codigo"] for f in frutas]


def test_configuracion_incompleta_solo_admin(esc: Escenario) -> None:
    for quien in (esc.comprador, esc.basculista):
        r = esc.e.cliente.get("/configuracion/incompleta", headers=quien["h"])
        assert r.status_code == 403 and r.json()["codigo"] == "sin_permiso"


def test_configuracion_incompleta_por_unidad(esc: Escenario) -> None:
    # Escenario: limón mexicano con tolerancia en Yucatán y una caja activa permitida en todas las unidades.
    d = _incompleta(esc)
    assert d["dataverse_disponible"] is True
    yuc = _de(d, YUC)
    assert yuc["opera"] is True
    assert _codigos(yuc["sin_tolerancia"]) == [PERSA]
    assert _codigos(yuc["sin_caja"]) == [PERSA]
    tec = _de(d, TEC)
    assert tec["opera"] is False
    assert _codigos(tec["sin_tolerancia"]) == [LIMON, PERSA]
    assert _codigos(tec["sin_caja"]) == [PERSA]


def test_configuracion_incompleta_revisa_caja_activa_fruta_y_unidad(esc: Escenario) -> None:
    esc.e.tolerancia(YUC, PERSA, "10", esc.admin["id"])
    solo_tec = esc.e.caja("Caja persa Tecomán", frutas=(PERSA,), unidades=(TEC,))
    assert _codigos(_de(_incompleta(esc), YUC)["sin_caja"]) == [PERSA]  # la caja de persa no está en Yucatán
    assert _codigos(_de(_incompleta(esc), TEC)["sin_caja"]) == []
    esc.e.con.execute("UPDATE preboletas.tipos_caja SET activo = false WHERE id = %s", (solo_tec,))
    assert _codigos(_de(_incompleta(esc), TEC)["sin_caja"]) == [PERSA]  # inactiva no cuenta
    esc.e.caja("Caja persa", frutas=(PERSA,))
    yuc = _de(_incompleta(esc), YUC)
    assert yuc["sin_tolerancia"] == [] and yuc["sin_caja"] == []


def test_configuracion_incompleta_sin_dataverse(esc: Escenario) -> None:
    esc.e.dataverse.caido = True
    d = _incompleta(esc)
    assert d["dataverse_disponible"] is False
    # Solo conoce el limón mexicano (tiene tolerancia y caja): persa no aparece.
    yuc = _de(d, YUC)
    assert yuc["sin_tolerancia"] == [] and yuc["sin_caja"] == []
    assert _codigos(_de(d, TEC)["sin_tolerancia"]) == [LIMON]
