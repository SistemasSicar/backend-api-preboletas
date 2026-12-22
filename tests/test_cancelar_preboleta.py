"""
Lote 5a: cancelar una preboleta sin cargas vigentes (POST /preboletas/{id}/cancelar) y cancelar una carga suelta
(sin boleta y fuera de báscula, solo un Admin). Una cancelada no se reabre ni se modifica, y su QR no entra a báscula.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

import httpx
import psycopg
import pytest

from app.integraciones.expo_push import ExpoPush
from app.trabajos.envio_notificaciones import enviar_pendientes
from tests.conftest import LIMON, TEC, YUC, BaseDePrueba, Escenario

MOTIVO = "El proveedor ya no traerá la fruta"


def _error(r: Any, estado: int, codigo: str) -> str:
    assert (r.status_code, r.json()["codigo"]) == (estado, codigo), r.text
    return str(r.json()["mensaje"])


def _cancelada(esc: Escenario, **cambios: Any) -> dict[str, Any]:
    pb = esc.crear_preboleta(**cambios)
    r = esc.cancelar(pb["id"], motivo=MOTIVO)
    assert r.status_code == 200, r.text
    return pb


def _carga_suelta(esc: Escenario, preboleta_id: int, cajas: int = 100, *, descartar: bool = True) -> int:
    """El camión sale de báscula sin boleta: la suya trae otro proveedor y se va a Conciliación."""
    rec = esc.entrada(preboleta_id, cajas)
    b = esc.e.boleta(YUC, "MP9999")
    esc.e.procesar(b)
    if descartar:
        inc = esc.e.uno("SELECT id FROM preboletas.incidencias WHERE boleta_id = %s AND estado = 'pendiente'", b)
        r = esc.e.cliente.post(
            f"/conciliaciones/{inc['id']}/descartar", json={"comentario": "No es de aquí"}, headers=esc.admin["h"]
        )
        assert r.status_code == 200, r.text
    return rec


def _cancelar_carga(esc: Escenario, recepcion_id: int, quien: dict[str, Any]) -> Any:
    return esc.e.cliente.post(
        f"/recepciones/{recepcion_id}/cancelar", json={"motivo": "Nunca se pesó"}, headers=quien["h"]
    )


def _carga(esc: Escenario, preboleta_id: int, recepcion_id: int, quien: dict[str, Any]) -> dict[str, Any]:
    cargas = esc.detalle(preboleta_id, quien)["recepciones"]
    carga: dict[str, Any] = next(r for r in cargas if r["recepcion_id"] == recepcion_id)
    return carga


# ----------------------------------------------------------------------
# Cancelar: quién y qué deja
# ----------------------------------------------------------------------
def test_el_comprador_cancela_con_motivo(esc: Escenario, bd_prueba: BaseDePrueba) -> None:
    pb = esc.crear_preboleta()
    assert esc.detalle(pb["id"], esc.comprador)["acciones"]["cancelar"]
    with psycopg.connect(bd_prueba.url, autocommit=True) as escucha:
        escucha.execute("LISTEN preboletas_eventos")
        r = esc.cancelar(pb["id"], motivo=f"  {MOTIVO} ")
        assert r.status_code == 200, r.text
        eventos = [json.loads(n.payload) for n in escucha.notifies(timeout=2, stop_after=10)]
    actualizada = [e for e in eventos if e["evento"] == "preboleta.actualizada"]
    assert [(e["preboleta_id"], e["estado"]) for e in actualizada] == [(pb["id"], "cancelada")]

    d = esc.detalle(pb["id"], esc.comprador)
    p = d["preboleta"]
    assert (p["estado"], p["motivo_cancelacion"], p["cerrada_por"]) == ("cancelada", MOTIVO, "Mariana Compradora")
    assert p["cerrada_at"] is not None and not p["con_incidencia"] and not p["atrasada"]
    assert d["incidencias"] == []  # ni faltante ni cierre a mano
    assert d["acciones"] == dict.fromkeys(d["acciones"], False)
    assert not any(esc.detalle(pb["id"], esc.admin)["acciones"].values())
    [mov] = [m for m in d["movimientos"] if m["tipo"] == "preboleta_cancelada"]
    assert mov["descripcion"] == f"{pb['folio']} cancelada. Motivo: {MOTIVO}"

    # Avisa a los Admin, no a quien canceló.
    avisos = esc.e.todos(
        "SELECT destinatario_id, mensaje FROM preboletas.notificaciones WHERE preboleta_id = %s AND canal = 'app'",
        pb["id"],
    )
    assert [a["destinatario_id"] for a in avisos] == [esc.admin["id"]]
    assert avisos[0]["mensaje"] == (
        f"Mariana Compradora canceló {pb['folio']} (CITRICOS DEL SURESTE). Motivo: {MOTIVO}"
    )


def test_el_admin_cancela_y_avisa_al_comprador(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    assert esc.cancelar(pb["id"], esc.admin).status_code == 200
    destinatarios = esc.e.todos(
        "SELECT destinatario_id FROM preboletas.notificaciones WHERE preboleta_id = %s AND canal = 'app'", pb["id"]
    )
    assert [d["destinatario_id"] for d in destinatarios] == [esc.comprador["id"]]


def test_quien_no_puede_cancelar(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    _error(esc.cancelar(pb["id"], esc.basculista), 403, "sin_permiso")  # la ve, pero no es suya
    assert not esc.detalle(pb["id"], esc.basculista)["acciones"]["cancelar"]
    for quien in (esc.comprador2, esc.basculista_tec):  # no la ven
        assert esc.cancelar(pb["id"], quien).status_code == 404
    # El creador que ya no es el dueño tampoco la ve; el dueño nuevo sí la cancela.
    r = esc.e.cliente.patch(
        f"/preboletas/{pb['id']}/comprador", json={"comprador_id": esc.comprador2["id"]}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text
    assert esc.cancelar(pb["id"], esc.comprador).status_code == 404
    assert esc.cancelar(pb["id"], esc.comprador2).status_code == 200


def test_el_motivo_es_obligatorio(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    assert esc.cancelar(pb["id"], motivo="   ").status_code == 422
    assert esc.detalle(pb["id"])["preboleta"]["estado"] == "pendiente"


# ----------------------------------------------------------------------
# Cuándo se rechaza
# ----------------------------------------------------------------------
def test_con_camion_en_bascula(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    rec = esc.entrada(pb["id"], 100)
    assert "Cancela primero la entrada" in _error(esc.cancelar(pb["id"]), 409, "preboleta_en_bascula")
    # Al cancelar la entrada, su carga ya no cuenta.
    assert _cancelar_carga(esc, rec, esc.basculista).status_code == 200
    assert esc.cancelar(pb["id"]).status_code == 200


def test_con_boleta_ligada_se_cierra_a_mano(esc: Escenario) -> None:
    pb = esc.crear_preboleta(multiples_cargas=True)
    assert "cancélala" in _error(esc.cerrar_a_mano(pb["id"]), 409, "cierre_sin_boletas")
    assert not esc.detalle(pb["id"], esc.comprador)["acciones"]["cerrar_a_mano"]
    esc.carga_completa(pb["id"], 40)
    acciones = esc.detalle(pb["id"], esc.comprador)["acciones"]
    assert acciones["cerrar_a_mano"] and not acciones["cancelar"]
    assert "Ciérrala a mano" in _error(esc.cancelar(pb["id"]), 409, "preboleta_con_boletas")
    assert esc.cerrar_a_mano(pb["id"]).status_code == 200
    _error(esc.cancelar(pb["id"]), 409, "preboleta_cerrada")


def test_una_boleta_cancelada_en_d365_no_cuenta(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    b = esc.carga_completa(pb["id"])
    esc.e.actualizar_boleta(b, estado_d365=200000005)
    esc.e.procesar(b)
    acciones = esc.detalle(pb["id"], esc.comprador)["acciones"]
    assert acciones["cancelar"] and not acciones["cerrar_a_mano"]
    assert esc.cancelar(pb["id"]).status_code == 200


def test_ya_cancelada(esc: Escenario) -> None:
    pb = _cancelada(esc)
    _error(esc.cancelar(pb["id"], esc.admin), 409, "preboleta_cancelada")


# ----------------------------------------------------------------------
# El detalle dice desde antes por qué no se puede
# ----------------------------------------------------------------------
def _en_bascula(esc: Escenario, preboleta_id: int) -> None:
    esc.entrada(preboleta_id, 40)


def _con_boleta(esc: Escenario, preboleta_id: int) -> None:
    esc.carga_completa(preboleta_id, 40)


def _por_conciliar(esc: Escenario, preboleta_id: int) -> None:
    _carga_suelta(esc, preboleta_id, 40, descartar=False)


def _suelta(esc: Escenario, preboleta_id: int) -> None:
    _carga_suelta(esc, preboleta_id, 40)


@pytest.mark.parametrize(
    ("preparar", "codigo"),
    [
        (_en_bascula, "preboleta_en_bascula"),
        (_con_boleta, "preboleta_con_boletas"),
        (_por_conciliar, "conciliacion_pendiente"),
        (_suelta, "carga_sin_boleta"),
    ],
)
def test_el_detalle_trae_el_mismo_motivo_que_el_409(
    esc: Escenario, preparar: Callable[[Escenario, int], None], codigo: str
) -> None:
    pb = esc.crear_preboleta(multiples_cargas=True)
    preparar(esc, pb["id"])
    for quien in (esc.comprador, esc.admin):
        d = esc.detalle(pb["id"], quien)
        mensaje = _error(esc.cancelar(pb["id"], quien), 409, codigo)
        assert d["impedimento_cancelar"] == {"codigo": codigo, "mensaje": mensaje}
        assert d["acciones"]["cancelar"] is False
    # El basculista la ve, pero no podría cancelarla: no se le dice nada.
    d = esc.detalle(pb["id"], esc.basculista)
    assert d["impedimento_cancelar"] is None and d["acciones"]["cancelar"] is False


def test_con_una_carga_suelta_a_cada_quien_lo_que_puede_hacer(esc: Escenario) -> None:
    """El comprador se lo pide a un Admin; el Admin la cancela él mismo. El detalle y el 409 dicen lo mismo."""
    pb = esc.crear_preboleta()
    _suelta(esc, pb["id"])
    for quien, mensaje in (
        (esc.comprador, "Tiene una carga sin boleta. Pide a un Admin que la revise y la cancele."),
        (esc.admin, "Tiene una carga sin boleta: cancélala primero en la lista de cargas."),
    ):
        assert esc.detalle(pb["id"], quien)["impedimento_cancelar"]["mensaje"] == mensaje
        assert _error(esc.cancelar(pb["id"], quien), 409, "carga_sin_boleta") == mensaje


def test_sin_impedimento_no_trae_motivo(esc: Escenario) -> None:
    pb = esc.crear_preboleta(multiples_cargas=True)
    d = esc.detalle(pb["id"], esc.comprador)
    assert d["impedimento_cancelar"] is None and d["acciones"]["cancelar"] is True
    # Con la carga cancelada vuelve a poderse.
    rec = esc.entrada(pb["id"], 40)
    assert esc.detalle(pb["id"], esc.comprador)["impedimento_cancelar"] is not None
    assert _cancelar_carga(esc, rec, esc.basculista).status_code == 200
    d = esc.detalle(pb["id"], esc.comprador)
    assert d["impedimento_cancelar"] is None and d["acciones"]["cancelar"] is True


def test_cerrada_no_trae_motivo(esc: Escenario) -> None:
    terminada = esc.crear_preboleta()
    esc.carga_completa(terminada["id"])  # su única carga completa: se cierra sola
    for pb in (terminada, _cancelada(esc)):
        for quien in (esc.comprador, esc.admin):
            d = esc.detalle(pb["id"], quien)
            assert d["impedimento_cancelar"] is None and d["acciones"]["cancelar"] is False


# ----------------------------------------------------------------------
# Carga suelta: solo un Admin
# ----------------------------------------------------------------------
def test_carga_suelta_la_cancela_solo_un_admin(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    rec = _carga_suelta(esc, pb["id"], 50)  # 50 de 90: deja un faltante pendiente
    assert "Pide a un Admin" in _error(esc.cancelar(pb["id"]), 409, "carga_sin_boleta")
    _error(_cancelar_carga(esc, rec, esc.basculista), 403, "sin_permiso")
    _error(_cancelar_carga(esc, rec, esc.comprador), 403, "fuera_de_unidad")
    assert not _carga(esc, pb["id"], rec, esc.basculista)["puede_cancelar"]
    assert _carga(esc, pb["id"], rec, esc.admin)["puede_cancelar"]

    r = _cancelar_carga(esc, rec, esc.admin)
    assert r.status_code == 200, r.text
    d = esc.detalle(pb["id"])
    assert d["preboleta"]["estado"] == "pendiente"
    assert {i["estado"] for i in d["incidencias"] if i["tipo"] == "faltante"} == {"cancelada"}
    assert any("carga sin boleta de 50 cajas cancelada" in m["descripcion"] for m in d["movimientos"])
    _error(_cancelar_carga(esc, rec, esc.admin), 409, "carga_cancelada")
    assert esc.cancelar(pb["id"]).status_code == 200


def test_carga_por_conciliar_no_se_cancela(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    rec = _carga_suelta(esc, pb["id"], descartar=False)
    assert not _carga(esc, pb["id"], rec, esc.admin)["puede_cancelar"]
    _error(_cancelar_carga(esc, rec, esc.admin), 409, "conciliacion_pendiente")
    assert "Resuelve primero" in _error(esc.cancelar(pb["id"]), 409, "conciliacion_pendiente")


def test_carga_con_boleta_no_se_cancela(esc: Escenario) -> None:
    pb = esc.crear_preboleta(multiples_cargas=True)
    esc.carga_completa(pb["id"], 40)
    [carga] = esc.detalle(pb["id"])["recepciones"]
    assert not carga["puede_cancelar"]
    _error(_cancelar_carga(esc, carga["recepcion_id"], esc.admin), 409, "fuera_de_bascula")


def test_en_bascula_la_sigue_cancelando_el_basculista(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    rec = esc.entrada(pb["id"], 100)
    assert _carga(esc, pb["id"], rec, esc.basculista)["puede_cancelar"]
    assert _carga(esc, pb["id"], rec, esc.admin)["puede_cancelar"]
    assert not _carga(esc, pb["id"], rec, esc.comprador)["puede_cancelar"]


def test_cancelar_la_suelta_cierra_si_lo_demas_ya_esta_completo(esc: Escenario) -> None:
    """La carga suelta impedía el cierre automático: al quitarla, la preboleta se cierra sola."""
    pb = esc.crear_preboleta()
    rec = _carga_suelta(esc, pb["id"], 10)
    esc.carga_completa(pb["id"], 100)
    assert esc.detalle(pb["id"])["preboleta"]["estado"] == "en_proceso"
    assert _cancelar_carga(esc, rec, esc.admin).status_code == 200
    p = esc.detalle(pb["id"])["preboleta"]
    assert (p["estado"], p["con_incidencia"]) == ("terminado", False)


def test_suelta_de_una_preboleta_cerrada_no_se_cancela(esc: Escenario) -> None:
    pb = esc.crear_preboleta(multiples_cargas=True)
    rec = _carga_suelta(esc, pb["id"], 10)
    esc.carga_completa(pb["id"], 40)
    assert esc.cerrar_a_mano(pb["id"]).status_code == 200
    assert not _carga(esc, pb["id"], rec, esc.admin)["puede_cancelar"]
    _error(_cancelar_carga(esc, rec, esc.admin), 409, "preboleta_cerrada")


# ----------------------------------------------------------------------
# Una cancelada no se reabre ni se modifica
# ----------------------------------------------------------------------
def test_el_qr_de_una_cancelada(esc: Escenario) -> None:
    pb = _cancelada(esc)
    token = esc.detalle(pb["id"])["preboleta"]["qr_token"]
    r = esc.e.cliente.get(f"/preboletas/qr/{token}", headers=esc.basculista["h"])
    assert _error(r, 409, "preboleta_cancelada") == f"{pb['folio']} está cancelada: no puede entrar a báscula."
    # En otra unidad se sigue diciendo de qué unidad es.
    r = esc.e.cliente.get(f"/preboletas/qr/{token}", headers=esc.basculista_tec["h"])
    _error(r, 409, "unidad_distinta")
    publico = esc.e.cliente.get(f"/publico/qr/{token}").json()
    assert (publico["cancelada"], publico["cerrada"]) == (True, True)
    assert "motivo_cancelacion" not in publico


def test_ninguna_accion_modifica_una_cancelada(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    rec = esc.entrada(pb["id"], 100)
    assert _cancelar_carga(esc, rec, esc.basculista).status_code == 200
    assert esc.cancelar(pb["id"]).status_code == 200
    antes = esc.e.uno("SELECT to_jsonb(p) AS p FROM preboletas.preboletas p WHERE id = %s", pb["id"])
    ruta = f"/preboletas/{pb['id']}"
    tipo = esc.e.uno("SELECT id FROM preboletas.tipos_pago WHERE clave = 'pactado'")["id"]
    propuesta = {"precio_kg": "20", "tipo_pago_id": tipo, "motivo": "x"}
    cliente, admin = esc.e.cliente, esc.admin["h"]
    respuestas = {
        "entrada": cliente.post(f"{ruta}/recepciones", json={"cajas": 10}, headers=esc.basculista["h"]),
        "editar": cliente.patch(ruta, json={"cantidad": 50}, headers=admin),
        "cerrar": esc.cerrar_a_mano(pb["id"], esc.admin),
        "multiples": cliente.patch(f"{ruta}/multiples-cargas", json={"activar": True}, headers=admin),
        "comprador": cliente.patch(f"{ruta}/comprador", json={"comprador_id": esc.comprador2["id"]}, headers=admin),
        "proponer": cliente.post(f"{ruta}/propuestas", json=propuesta, headers=admin),
        "proponer_carga": cliente.post(f"/recepciones/{rec}/propuestas", json=propuesta, headers=admin),
    }
    for nombre, r in respuestas.items():
        assert (r.status_code, r.json().get("codigo")) == (409, "preboleta_cancelada"), (nombre, r.text)
    despues = esc.e.uno("SELECT to_jsonb(p) AS p FROM preboletas.preboletas p WHERE id = %s", pb["id"])
    assert despues == antes


def test_conciliar_con_una_cancelada(esc: Escenario) -> None:
    pb = _cancelada(esc)
    b = esc.e.boleta(YUC, "MP2520")
    esc.e.procesar(b)  # báscula libre: sin_preboleta
    inc = esc.e.uno("SELECT id FROM preboletas.incidencias WHERE boleta_id = %s", b)
    r = esc.e.cliente.post(
        f"/conciliaciones/{inc['id']}/vincular",
        json={"preboleta_id": pb["id"], "cajas_nueva_carga": 10},
        headers=esc.admin["h"],
    )
    _error(r, 409, "preboleta_cancelada")
    assert esc.e.todos("SELECT 1 FROM preboletas.recepciones") == []


def test_el_precio_del_dia_ya_no_la_mueve(esc: Escenario) -> None:
    pb = _cancelada(esc)
    abierta = esc.crear_preboleta()
    tipo = esc.e.uno("SELECT id FROM preboletas.tipos_pago WHERE clave = 'rendimiento'")["id"]
    r = esc.e.cliente.put(
        f"/unidades/{YUC}/precios/{LIMON}", json={"precio_kg": "15", "tipo_pago_id": tipo}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text
    con_mov = esc.e.todos(
        "SELECT preboleta_id FROM preboletas.movimientos WHERE tipo = 'precio_diario' AND preboleta_id IS NOT NULL"
    )
    assert [m["preboleta_id"] for m in con_mov] == [abierta["id"]] and pb["id"] != abierta["id"]


def test_la_sugerencia_del_proveedor_la_ignora(esc: Escenario) -> None:
    def tipo_sugerido() -> Any:
        r = esc.e.cliente.get("/proveedores/MP2520/sugerencia", params={"unidad_d365": YUC}, headers=esc.comprador["h"])
        assert r.status_code == 200, r.text
        return r.json()["tipo_negociacion"]

    esc.crear_preboleta(tipo_negociacion="kilos", cantidad="1800")
    _cancelada(esc)  # en cajas, y más reciente
    assert tipo_sugerido() == "kilos"


def test_la_base_no_acepta_cancelada_sin_motivo(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    with pytest.raises(psycopg.errors.CheckViolation, match="ck_preboleta_cancelacion"):
        esc.e.con.execute(
            "UPDATE preboletas.preboletas SET cerrada_at = now(), cerrada_por_id = %s, resultado_cierre = 'cancelada' "
            "WHERE id = %s",
            (esc.admin["id"], pb["id"]),
        )


# ----------------------------------------------------------------------
# Propuestas pendientes y candados
# ----------------------------------------------------------------------
def test_cancela_la_propuesta_pendiente(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="16")
    assert esc.cancelar(pb["id"]).status_code == 200
    pr = esc.e.uno("SELECT estado, resuelto_at FROM preboletas.propuestas_precio WHERE id = %s", pb["propuesta_id"])
    assert pr["estado"] == "cancelada" and pr["resuelto_at"] is not None
    [mov] = esc.e.todos("SELECT * FROM preboletas.movimientos WHERE tipo = 'propuesta_cancelada'")
    assert mov["propuesta_id"] == pb["propuesta_id"] and "se canceló la preboleta" in mov["descripcion"]
    r = esc.e.cliente.post(f"/propuestas/{pb['propuesta_id']}/autorizar", json={}, headers=esc.admin["h"])
    assert r.status_code == 409


def test_propuesta_que_alguien_esta_resolviendo(esc: Escenario, bd_prueba: BaseDePrueba) -> None:
    """Quien resuelve toma primero la propuesta: cancelar no la espera (sería un bloqueo mutuo), pide reintentar."""
    pb = esc.crear_preboleta(precio_kg="16")
    with psycopg.connect(bd_prueba.url) as otra:
        otra.execute("SELECT 1 FROM preboletas.propuestas_precio WHERE id = %s FOR UPDATE", (pb["propuesta_id"],))
        assert "Intenta de nuevo" in _error(esc.cancelar(pb["id"]), 409, "propuesta_en_uso")
        otra.rollback()
    assert esc.detalle(pb["id"])["preboleta"]["estado"] == "pendiente"  # nada quedó a medias
    assert esc.cancelar(pb["id"]).status_code == 200


def test_cancelar_mientras_entra_un_camion(esc: Escenario, bd_prueba: BaseDePrueba) -> None:
    """
    La entrada ya tomó la preboleta y aún no termina: cancelar espera y, al ver la carga, se rechaza.
    La otra conexión hace lo mismo que la entrada, para controlar el momento en que termina.
    """
    pb = esc.crear_preboleta()
    respuesta: list[Any] = []
    with psycopg.connect(bd_prueba.url) as entrada:
        entrada.execute("SELECT 1 FROM preboletas.preboletas WHERE id = %s FOR UPDATE", (pb["id"],))
        hilo = threading.Thread(target=lambda: respuesta.append(esc.cancelar(pb["id"])))
        hilo.start()
        hilo.join(timeout=0.5)
        assert hilo.is_alive(), "Cancelar debía esperar a la entrada"
        entrada.execute(
            "INSERT INTO preboletas.recepciones "
            "(preboleta_id, unidad_negocio_id, cajas_declaradas, via, basculista_id) "
            "VALUES (%s, %s, 100, 'manual', %s)",
            (pb["id"], YUC, esc.basculista["id"]),
        )
        entrada.commit()
        hilo.join(timeout=10)
    assert not hilo.is_alive()
    _error(respuesta[0], 409, "carga_sin_boleta")
    assert esc.detalle(pb["id"])["preboleta"]["estado"] == "en_proceso"


# ----------------------------------------------------------------------
# Push (la app 1.0.3 lo abre con preboleta_id)
# ----------------------------------------------------------------------
def test_push_de_cancelacion(esc: Escenario, monkeypatch: pytest.MonkeyPatch) -> None:
    enviados: list[dict[str, Any]] = []

    def post_falso(url: str, *, json: list[dict[str, Any]], timeout: float) -> httpx.Response:
        enviados.extend(json)
        return httpx.Response(200, json={"data": [{"status": "ok"} for _ in json]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post_falso)
    r = esc.e.cliente.put(f"/colaboradores/{esc.comprador['id']}/canales", json={"push": True}, headers=esc.admin["h"])
    assert r.status_code == 200, r.text
    r = esc.e.cliente.post(
        "/dispositivos", json={"token": "ExponentPushToken[c]", "plataforma": "android"}, headers=esc.comprador["h"]
    )
    assert r.status_code == 200, r.text
    pb = esc.crear_preboleta()
    assert esc.cancelar(pb["id"], esc.admin).status_code == 200
    while enviar_pendientes(esc.e.servicios.bd, ExpoPush()):
        pass
    [m] = enviados
    assert (m["to"], m["title"], m["body"]) == ("ExponentPushToken[c]", "Preboleta cancelada", pb["folio"])
    assert (m["priority"], m["channelId"], m["data"]) == ("high", "avisos", {"preboleta_id": pb["id"]})


# ----------------------------------------------------------------------
# Marca de incidencia (B11) y su filtro
# ----------------------------------------------------------------------
def _marca(esc: Escenario, preboleta_id: int) -> tuple[str, bool]:
    p = esc.detalle(preboleta_id)["preboleta"]
    return p["estado"], p["con_incidencia"]


def test_marca_con_cada_tipo_de_incidencia(esc: Escenario) -> None:
    sobre, corta, a_mano, limpia = (esc.crear_preboleta() for _ in range(4))
    esc.carga_completa(sobre["id"], 120)
    esc.carga_completa(corta["id"], 50)
    esc.e.con.execute("UPDATE preboletas.preboletas SET multiples_cargas = true WHERE id = %s", (a_mano["id"],))
    esc.carga_completa(a_mano["id"], 95)  # arriba del mínimo: solo cierre a mano
    assert _marca(esc, a_mano["id"]) == ("en_proceso", False)
    assert esc.cerrar_a_mano(a_mano["id"]).status_code == 200
    esc.carga_completa(limpia["id"], 100)
    assert [_marca(esc, p["id"]) for p in (sobre, corta, a_mano)] == [("terminado", True)] * 3
    assert _marca(esc, limpia["id"]) == ("terminado", False)

    # Autorizada o rechazada sigue contando; cancelada, no.
    for estado, marca in (("autorizada", True), ("rechazada", True), ("cancelada", False)):
        esc.e.con.execute(
            "UPDATE preboletas.incidencias SET estado = %s, resuelto_at = now(), resuelto_por_id = %s "
            "WHERE preboleta_id = %s AND tipo = 'faltante'",
            (estado, esc.admin["id"], corta["id"]),
        )
        assert _marca(esc, corta["id"]) == ("terminado", marca), estado


def test_abierta_con_incidencia_no_lleva_marca(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    esc.entrada(pb["id"], 120)
    assert esc.detalle(pb["id"])["preboleta"]["incidencias_pendientes"] == 1
    assert _marca(esc, pb["id"]) == ("en_bascula", False)


def test_la_conciliacion_no_prende_la_marca(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    b = esc.carga_completa(pb["id"], 100)
    esc.e.actualizar_boleta(b, proveedor_cuenta="MP3000")
    esc.e.procesar(b)
    tipos = {i["tipo"] for i in esc.e.todos("SELECT tipo FROM preboletas.incidencias WHERE boleta_id = %s", b)}
    assert tipos == {"cambio_proveedor"}
    assert _marca(esc, pb["id"]) == ("terminado", False)


def test_filtro_con_incidencia(esc: Escenario) -> None:
    corta, corta2, limpia = (esc.crear_preboleta() for _ in range(3))
    for p in (corta, corta2):
        esc.carga_completa(p["id"], 50)
    esc.carga_completa(limpia["id"], 100)
    vieja = esc.crear_preboleta(esc.admin, comprador_id=esc.comprador["id"], fecha_llegada="2020-01-01")
    esc.carga_completa(vieja["id"], 50)
    _cancelada(esc)
    esc.crear_preboleta()

    def lista(quien: dict[str, Any] | None = None, **params: Any) -> dict[str, Any]:
        r = esc.e.cliente.get("/preboletas", params=params, headers=(quien or esc.comprador)["h"])
        assert r.status_code == 200, r.text
        resultado: dict[str, Any] = r.json()
        return resultado

    solo = lista(con_incidencia="true")
    assert {p["id"] for p in solo["elementos"]} == {corta["id"], corta2["id"], vieja["id"]}
    assert all(p["con_incidencia"] and p["estado"] == "terminado" for p in solo["elementos"])
    assert solo["total"] == 3 and not solo["sin_filtros"]
    assert lista(con_incidencia="false")["sin_filtros"]
    # Con el límite, el total no cambia; se combina con estado y fechas.
    uno = lista(con_incidencia="true", limite=1)
    assert len(uno["elementos"]) == 1 and uno["total"] == 3
    assert [p["id"] for p in lista(con_incidencia="true", hasta="2020-12-31")["elementos"]] == [vieja["id"]]
    assert lista(con_incidencia="true", estados="pendiente")["total"] == 0
    assert lista(con_incidencia="true", estados="terminado")["total"] == 3
    assert lista(estados="cancelada")["total"] == 1
    assert lista(esc.comprador2, con_incidencia="true")["total"] == 0


def test_otra_unidad_sin_operar_tambien_se_cancela(esc: Escenario) -> None:
    """Cancelar no depende de la báscula ni de que la unidad ya opere."""
    esc.e.tolerancia(TEC, LIMON, "10", esc.admin["id"])
    pb = esc.crear_preboleta(unidad_negocio_id=TEC)
    assert esc.cancelar(pb["id"]).status_code == 200
