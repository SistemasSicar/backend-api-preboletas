"""
Faltante del cierre a mano: quien cierra a mano una preboleta abajo del mínimo (con o sin cargas) acepta el
faltante. Nace AUTORIZADO por esa persona, con "Autorizado al cerrar a mano: <observación>" y su movimiento;
no se avisa "Faltante en…" (no queda nada pendiente), pero sí "se cerró con incidencias".
Un faltante PENDIENTE que ya existía se autoriza igual. El cierre automático no cambia: su faltante nace pendiente.
"""

from __future__ import annotations

from typing import Any

from tests.conftest import YUC, Escenario

OBSERVACION = "El proveedor ya no entregará el resto"
COMENTARIO = f"Autorizado al cerrar a mano: {OBSERVACION}"


def _cerrar_a_mano(esc: Escenario, preboleta_id: int, quien: dict[str, Any] | None = None) -> None:
    r = esc.e.cliente.post(
        f"/preboletas/{preboleta_id}/cierre-manual",
        json={"observacion": f"  {OBSERVACION} "},
        headers=(quien or esc.comprador)["h"],
    )
    assert r.status_code == 200, r.text


def _faltantes(esc: Escenario, preboleta_id: int) -> list[dict[str, Any]]:
    return esc.e.todos(
        "SELECT * FROM preboletas.incidencias WHERE preboleta_id = %s AND tipo = 'faltante' ORDER BY id",
        preboleta_id,
    )


def _avisos(esc: Escenario, preboleta_id: int, patron: str, canal: str = "app") -> list[dict[str, Any]]:
    return esc.e.todos(
        "SELECT destinatario_id, mensaje FROM preboletas.notificaciones "
        "WHERE preboleta_id = %s AND canal = %s AND mensaje LIKE %s ORDER BY id",
        preboleta_id,
        canal,
        patron,
    )


def _movimientos(esc: Escenario, incidencia_id: int) -> list[tuple[str, int | None]]:
    filas = esc.e.todos(
        "SELECT tipo, colaborador_id FROM preboletas.movimientos WHERE incidencia_id = %s ORDER BY id", incidencia_id
    )
    return [(f["tipo"], f["colaborador_id"]) for f in filas]


def _carga_completa(esc: Escenario, preboleta_id: int, cajas: int) -> int:
    """Entra una carga, se liga en la 1ra pesada y se completa con la 2da. Devuelve la boleta."""
    esc.entrada(preboleta_id, cajas)
    b = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(b)
    esc.e.actualizar_boleta(b, tara="8300")
    esc.e.procesar(b)
    return b


def _activar_push(esc: Escenario, persona: dict[str, Any], token: str) -> None:
    r = esc.e.cliente.put(
        f"/colaboradores/{persona['id']}/canales", json={"correo": False, "push": True}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text
    r = esc.e.cliente.post("/dispositivos", json={"token": token, "plataforma": "android"}, headers=persona["h"])
    assert r.status_code == 200, r.text


# ----------------------------------------------------------------------
# Cierre a mano abajo del mínimo
# ----------------------------------------------------------------------
def test_con_cargas_el_faltante_nace_autorizado_sin_aviso_de_faltante(esc: Escenario) -> None:
    _activar_push(esc, esc.comprador, "ExponentPushToken[comprador]")
    pb = esc.crear_preboleta(multiples_cargas=True)  # 100 cajas, mínimo 90
    _carga_completa(esc, pb["id"], 40)
    _cerrar_a_mano(esc, pb["id"])

    [f] = _faltantes(esc, pb["id"])
    assert (f["estado"], f["resuelto_por_id"], f["comentario"]) == ("autorizada", esc.comprador["id"], COMENTARIO)
    assert f["resuelto_at"] is not None
    assert (f["cajas_acumuladas"], f["cajas_limite"], f["cajas_diferencia"]) == (40, 90, 50)
    assert f["recepcion_id"] is None

    # Bitácora: el faltante y su autorización, los dos a nombre de quien cerró.
    assert _movimientos(esc, f["id"]) == [
        ("incidencia_faltante", esc.comprador["id"]),
        ("incidencia_autorizada", esc.comprador["id"]),
    ]
    desc = esc.e.uno(
        "SELECT descripcion FROM preboletas.movimientos WHERE incidencia_id = %s AND tipo = 'incidencia_autorizada'",
        f["id"],
    )["descripcion"]
    assert desc == f"Faltante de {pb['folio']} autorizada por Mariana Compradora: {COMENTARIO}"

    # Sin aviso de faltante (ni campana ni push); sí "se cerró con incidencias", al comprador y a los Admin.
    assert _avisos(esc, pb["id"], "Faltante en%") == []
    assert _avisos(esc, pb["id"], "Incidencia de cantidad%", canal="push") == []
    cerrada = _avisos(esc, pb["id"], "%se cerró con incidencias.")
    assert {a["destinatario_id"] for a in cerrada} == {esc.comprador["id"], esc.admin["id"]}
    assert [a["mensaje"] for a in _avisos(esc, pb["id"], "Preboleta cerrada con incidencias%", canal="push")] == [
        f"Preboleta cerrada con incidencias {pb['folio']}"
    ]

    d = esc.detalle(pb["id"])
    assert d["preboleta"]["estado"] == "terminado_con_incidencias"
    assert d["preboleta"]["incidencias_pendientes"] == 0
    assert {(i["tipo"], i["estado"]) for i in d["incidencias"]} == {
        ("cierre_manual", "registrada"),
        ("faltante", "autorizada"),
    }


def test_sin_cargas_el_admin_cierra_y_el_faltante_queda_autorizado_por_el(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    _cerrar_a_mano(esc, pb["id"], esc.admin)

    [f] = _faltantes(esc, pb["id"])
    assert (f["estado"], f["resuelto_por_id"], f["comentario"]) == ("autorizada", esc.admin["id"], COMENTARIO)
    assert (f["cajas_acumuladas"], f["cajas_diferencia"]) == (0, 90)
    assert _movimientos(esc, f["id"]) == [
        ("incidencia_faltante", esc.admin["id"]),
        ("incidencia_autorizada", esc.admin["id"]),
    ]
    assert _avisos(esc, pb["id"], "Faltante en%") == []
    # El comprador dueño sí se entera del cierre (lo hizo otra persona) y de que cerró con incidencias.
    assert len(_avisos(esc, pb["id"], "Eduardo Admin cerró a mano%")) == 1
    assert {a["destinatario_id"] for a in _avisos(esc, pb["id"], "%se cerró con incidencias.")} == {
        esc.comprador["id"],
        esc.admin["id"],
    }


def test_faltante_autorizado_al_cerrar_ya_no_se_puede_resolver(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    _cerrar_a_mano(esc, pb["id"])
    [f] = _faltantes(esc, pb["id"])
    for decision in ("autorizar", "rechazar"):
        r = esc.e.cliente.post(f"/incidencias/{f['id']}/{decision}", json={}, headers=esc.comprador2["h"])
        assert r.status_code == 409 and r.json()["codigo"] == "incidencia_resuelta"


def test_arriba_del_minimo_no_hay_faltante(esc: Escenario) -> None:
    pb = esc.crear_preboleta(multiples_cargas=True)
    _carga_completa(esc, pb["id"], 95)  # mínimo 90, negociadas 100: no cierra sola
    _cerrar_a_mano(esc, pb["id"])
    assert _faltantes(esc, pb["id"]) == []
    assert {i["tipo"] for i in esc.detalle(pb["id"])["incidencias"]} == {"cierre_manual"}


def test_faltante_pendiente_previo_se_autoriza_al_cerrar(esc: Escenario) -> None:
    """
    Preboleta de una carga que entra corta (faltante pendiente al entrar a báscula). Su boleta trae otro
    proveedor: queda en conciliación, la báscula se libera y la carga se queda sin boleta, así que se puede
    cerrar a mano. Ese faltante pendiente queda autorizado por quien cerró; no se crea otro ni se avisa de nuevo.
    """
    pb = esc.crear_preboleta()
    rec = esc.entrada(pb["id"], 50)
    esc.e.procesar(esc.e.boleta(YUC, "MP9999"))
    [antes] = _faltantes(esc, pb["id"])
    assert (antes["estado"], antes["recepcion_id"]) == ("pendiente", rec)
    avisos_previos = _avisos(esc, pb["id"], "Faltante en%")
    assert len(avisos_previos) == 2  # comprador y Admin, al entrar a báscula

    _cerrar_a_mano(esc, pb["id"])

    [f] = _faltantes(esc, pb["id"])
    assert f["id"] == antes["id"]
    assert (f["estado"], f["resuelto_por_id"], f["comentario"]) == ("autorizada", esc.comprador["id"], COMENTARIO)
    assert _movimientos(esc, f["id"]) == [
        ("incidencia_faltante", esc.basculista["id"]),  # lo registró la carga
        ("incidencia_autorizada", esc.comprador["id"]),
    ]
    assert _avisos(esc, pb["id"], "Faltante en%") == avisos_previos


def test_faltante_ya_rechazado_no_se_toca_al_cerrar(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    esc.entrada(pb["id"], 50)
    esc.e.procesar(esc.e.boleta(YUC, "MP9999"))
    [antes] = _faltantes(esc, pb["id"])
    r = esc.e.cliente.post(f"/incidencias/{antes['id']}/rechazar", json={}, headers=esc.comprador2["h"])
    assert r.status_code == 200, r.text

    _cerrar_a_mano(esc, pb["id"])

    [f] = _faltantes(esc, pb["id"])
    assert (f["id"], f["estado"], f["resuelto_por_id"]) == (antes["id"], "rechazada", esc.comprador2["id"])
    assert "incidencia_autorizada" not in [t for t, _ in _movimientos(esc, f["id"])]


# ----------------------------------------------------------------------
# Reapertura y cierre automático
# ----------------------------------------------------------------------
def test_al_reabrir_el_faltante_autorizado_se_cancela(esc: Escenario) -> None:
    """D365 cancela la única boleta: la preboleta se reabre y el faltante autorizado al cerrar se cancela."""
    pb = esc.crear_preboleta(multiples_cargas=True)
    b = _carga_completa(esc, pb["id"], 40)
    _cerrar_a_mano(esc, pb["id"])

    esc.e.actualizar_boleta(b, estado_d365=200000005)
    esc.e.procesar(b)

    [f] = _faltantes(esc, pb["id"])
    assert f["estado"] == "cancelada"
    assert f["comentario"] == f"{COMENTARIO} | Cancelada: Preboleta reabierta"
    d = esc.detalle(pb["id"])
    assert d["preboleta"]["estado"] == "pendiente"  # sin cargas vivas
    assert {i["estado"] for i in d["incidencias"]} == {"cancelada"}

    # Un nuevo cierre a mano vuelve a dejar un faltante autorizado (el cancelado no estorba).
    _cerrar_a_mano(esc, pb["id"])
    assert [x["estado"] for x in _faltantes(esc, pb["id"])] == ["cancelada", "autorizada"]


def test_cierre_automatico_abajo_del_minimo_sigue_con_faltante_pendiente(esc: Escenario) -> None:
    pb = esc.crear_preboleta()  # una sola carga, mínimo 90
    _carga_completa(esc, pb["id"], 50)

    assert esc.detalle(pb["id"])["preboleta"]["estado"] == "terminado_con_incidencias"
    [f] = _faltantes(esc, pb["id"])
    assert (f["estado"], f["resuelto_por_id"], f["comentario"]) == ("pendiente", None, None)
    assert {a["destinatario_id"] for a in _avisos(esc, pb["id"], "Faltante en%")} == {
        esc.comprador["id"],
        esc.admin["id"],
    }
    assert "incidencia_autorizada" not in [t for t, _ in _movimientos(esc, f["id"])]
