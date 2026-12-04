"""
Aviso al basculista cuando se RECHAZA una sobre-entrega de su unidad: el camión puede tener que retirarse y
debe cancelar la entrada antes de la 1ra pesada. Solo sobre-entrega y solo al rechazar; nunca a quien rechazó.
"""

from __future__ import annotations

from typing import Any

from app.trabajos.envio_notificaciones import enviar_pendientes
from tests.conftest import Escenario

AVISO_BASCULISTA = "Si el camión debe retirarse, cancela su entrada antes de la 1ra pesada."


def _incidencia(esc: Escenario, preboleta_id: int, tipo: str) -> int:
    inc = esc.e.uno(
        "SELECT id FROM preboletas.incidencias WHERE preboleta_id = %s AND tipo = %s AND estado = 'pendiente'",
        preboleta_id,
        tipo,
    )
    return int(inc["id"])


def _resolver(esc: Escenario, incidencia_id: int, decision: str, quien: dict[str, Any]) -> None:
    r = esc.e.cliente.post(f"/incidencias/{incidencia_id}/{decision}", json={}, headers=quien["h"])
    assert r.status_code == 200, r.text


def _sobre_entrega(esc: Escenario, quien: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    pb = esc.crear_preboleta(quien)  # máximo 110
    esc.entrada(pb["id"], 120)
    return pb, _incidencia(esc, pb["id"], "sobre_entrega")


def _avisos_basculista(esc: Escenario, colaborador_id: int, canal: str = "app") -> list[dict[str, Any]]:
    """Avisos de rechazo para el basculista: en la campana, el texto completo; en push, solo tipo y folio."""
    patron = f"%{AVISO_BASCULISTA}" if canal == "app" else "Incidencia de cantidad rechazada %"
    return esc.e.todos(
        "SELECT * FROM preboletas.notificaciones WHERE destinatario_id = %s AND canal = %s AND mensaje LIKE %s",
        colaborador_id,
        canal,
        patron,
    )


def test_rechazar_sobre_entrega_avisa_al_basculista_de_la_unidad(esc: Escenario) -> None:
    # El Admin le activó el push y tiene teléfono registrado.
    esc.e.cliente.put(
        f"/colaboradores/{esc.basculista['id']}/canales", json={"correo": False, "push": True}, headers=esc.admin["h"]
    )
    r = esc.e.cliente.post(
        "/dispositivos",
        json={"token": "ExponentPushToken[bascula]", "plataforma": "android"},
        headers=esc.basculista["h"],
    )
    assert r.status_code == 200
    pb, inc = _sobre_entrega(esc)
    _resolver(esc, inc, "rechazar", esc.comprador2)

    folio = pb["folio"]
    campana = esc.e.cliente.get("/notificaciones", headers=esc.basculista["h"]).json()
    mios = [a for a in campana if AVISO_BASCULISTA in a["mensaje"]]
    assert len(mios) == 1
    aviso = mios[0]
    assert aviso["mensaje"] == (
        f"Jorge Comprador rechazó la sobre-entrega de {folio}. "
        "Si el camión debe retirarse, cancela su entrada antes de la 1ra pesada."
    )
    assert (aviso["preboleta_id"], aviso["incidencia_id"], aviso["incidencia_tipo"]) == (pb["id"], inc, "sobre_entrega")
    assert aviso["leida"] is False

    # Push: título = tipo de aviso, cuerpo = solo el folio; la data, solo los ids para abrir el detalle.
    assert enviar_pendientes(esc.e.servicios.bd, esc.e.push) >= 1
    push = [m for m in esc.e.push.mensajes if m["tokens"] == ["ExponentPushToken[bascula]"]]
    assert push == [
        {
            "tokens": ["ExponentPushToken[bascula]"],
            "titulo": "Incidencia de cantidad rechazada",
            "cuerpo": folio,
            "datos": {"preboleta_id": pb["id"], "incidencia_id": inc},
        }
    ]

    # El aviso al comprador dueño sigue igual.
    dueno = esc.e.cliente.get("/notificaciones", headers=esc.comprador["h"]).json()
    assert any(a["mensaje"] == f"Jorge Comprador rechazó la sobre-entrega de {folio}." for a in dueno)
    assert not any(AVISO_BASCULISTA in a["mensaje"] for a in dueno)


def test_sin_canal_push_solo_llega_la_campana(esc: Escenario) -> None:
    _, inc = _sobre_entrega(esc)
    _resolver(esc, inc, "rechazar", esc.comprador2)
    assert len(_avisos_basculista(esc, esc.basculista["id"])) == 1
    assert _avisos_basculista(esc, esc.basculista["id"], "push") == []


def test_no_avisa_al_basculista_de_otra_unidad(esc: Escenario) -> None:
    _, inc = _sobre_entrega(esc)
    _resolver(esc, inc, "rechazar", esc.comprador2)
    assert len(_avisos_basculista(esc, esc.basculista["id"])) == 1
    assert (
        esc.e.todos("SELECT 1 FROM preboletas.notificaciones WHERE destinatario_id = %s", esc.basculista_tec["id"])
        == []
    )


def test_no_avisa_a_quien_rechazo(esc: Escenario) -> None:
    # Comprador y basculista de Yucatán: rechaza él mismo, no se avisa a sí mismo; al otro basculista sí.
    doble = esc.e.colaborador("Ana Compradora Basculista", ["Comprador", "Basculista"])
    _, inc = _sobre_entrega(esc)
    _resolver(esc, inc, "rechazar", doble)
    assert _avisos_basculista(esc, doble["id"]) == []
    assert esc.e.todos("SELECT 1 FROM preboletas.notificaciones WHERE destinatario_id = %s", doble["id"]) == []
    assert len(_avisos_basculista(esc, esc.basculista["id"])) == 1


def test_dueno_que_tambien_es_basculista_recibe_un_solo_aviso(esc: Escenario) -> None:
    dueno = esc.e.colaborador("Pedro Comprador Basculista", ["Comprador", "Basculista"])
    pb, inc = _sobre_entrega(esc, dueno)
    _resolver(esc, inc, "rechazar", esc.comprador2)
    rechazo = esc.e.todos(
        "SELECT mensaje FROM preboletas.notificaciones WHERE destinatario_id = %s AND canal = 'app' "
        "AND incidencia_id = %s AND mensaje LIKE %s",
        dueno["id"],
        inc,
        "%rechazó%",
    )
    assert [f["mensaje"] for f in rechazo] == [f"Jorge Comprador rechazó la sobre-entrega de {pb['folio']}."]
    assert len(_avisos_basculista(esc, esc.basculista["id"])) == 1


def test_autorizar_sobre_entrega_no_avisa_al_basculista(esc: Escenario) -> None:
    _, inc = _sobre_entrega(esc)
    _resolver(esc, inc, "autorizar", esc.comprador2)
    assert esc.e.todos("SELECT 1 FROM preboletas.notificaciones WHERE destinatario_id = %s", esc.basculista["id"]) == []


def test_rechazar_faltante_no_avisa_al_basculista(esc: Escenario) -> None:
    pb = esc.crear_preboleta()  # mínimo 90
    esc.entrada(pb["id"], 50)
    inc = _incidencia(esc, pb["id"], "faltante")
    _resolver(esc, inc, "rechazar", esc.comprador2)
    assert esc.e.todos("SELECT 1 FROM preboletas.notificaciones WHERE destinatario_id = %s", esc.basculista["id"]) == []
    # Al comprador dueño sí le llega, como siempre.
    dueno = esc.e.cliente.get("/notificaciones", headers=esc.comprador["h"]).json()
    assert any(a["mensaje"].startswith("Jorge Comprador rechazó") and pb["folio"] in a["mensaje"] for a in dueno)


def test_el_basculista_abre_el_detalle_y_no_la_conciliacion(esc: Escenario) -> None:
    """Lo que usa la app (destinoDeAviso): desde el push, sin tipo, prueba conciliación (404) y abre el detalle."""
    pb, inc = _sobre_entrega(esc)
    _resolver(esc, inc, "rechazar", esc.comprador2)
    assert esc.e.cliente.get(f"/conciliaciones/{inc}", headers=esc.basculista["h"]).status_code == 404
    assert esc.e.cliente.get("/incidencias", headers=esc.basculista["h"]).status_code == 403
    assert esc.e.cliente.get(f"/preboletas/{pb['id']}", headers=esc.basculista["h"]).status_code == 200
