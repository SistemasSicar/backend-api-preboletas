"""Propuestas de precio, precios del día, tolerancias, implementación, cajas, permisos, avisos y bitácora."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from app.trabajos.envio_notificaciones import enviar_pendientes
from tests.conftest import LIMON, PERSA, TEC, YUC, BaseDePrueba, Escenario


# ----------------------------------------------------------------------
# Propuestas
# ----------------------------------------------------------------------
def test_autorizar_propuesta_y_autoautorizacion(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    autorizador = esc.e.colaborador("Daniel Autoriza", ["Comprador"])
    esc.e.permiso(autorizador["id"], "autorizar_precios", YUC, esc.admin["id"])
    esc.e.permiso(esc.comprador["id"], "autorizar_precios", YUC, esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="16")
    prop = pb["propuesta_id"]
    # Nadie autoriza la suya (salvo un Admin).
    r = esc.e.cliente.post(f"/propuestas/{prop}/autorizar", json={}, headers=esc.comprador["h"])
    assert r.status_code == 403 and r.json()["codigo"] == "autoautorizacion"
    # Sin permiso en la unidad: ni siquiera la ve (D2), así que no existe para él.
    r = esc.e.cliente.post(f"/propuestas/{prop}/autorizar", json={}, headers=esc.comprador2["h"])
    assert r.status_code == 404
    lista = esc.e.cliente.get("/propuestas", params={"estado": "pendiente"}, headers=autorizador["h"]).json()
    assert lista[0]["puede_resolver"] and lista[0]["precio_vigente"] == 15
    r = esc.e.cliente.post(f"/propuestas/{prop}/autorizar", json={"comentario": "Ok"}, headers=autorizador["h"])
    assert r.status_code == 200, r.text
    d = esc.detalle(pb["id"])["preboleta"]
    assert d["precio_kg_efectivo"] == 16 and d["precio_personalizado"]
    # El comprador recibió el aviso de que se autorizó.
    avisos = esc.e.cliente.get("/notificaciones", headers=esc.comprador["h"]).json()
    assert any("autorizada" in a["mensaje"] for a in avisos)


TIPOS_DE_PROPUESTA = {"propuesta_precio", "propuesta_autorizada", "propuesta_rechazada", "propuesta_cancelada"}


def test_propuestas_solo_las_ve_quien_debe(esc: Escenario) -> None:
    """
    D2: una propuesta la ven Admin, quien tiene autorizar_precios en su unidad, quien la propuso y el comprador
    dueño de la preboleta. Ni el basculista ni otro comprador: ni en la lista, ni en el detalle, ni en la bitácora.
    """
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    autorizador = esc.e.colaborador("Daniel Autoriza", ["Comprador"], unidad=TEC)
    esc.e.permiso(autorizador["id"], "autorizar_precios", YUC, esc.admin["id"])
    sin_permiso_aqui = esc.e.colaborador("Paula Autoriza Tecoman", ["Comprador"])
    esc.e.permiso(sin_permiso_aqui["id"], "autorizar_precios", TEC, esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="16")
    prop = pb["propuesta_id"]
    rec = esc.entrada(pb["id"], 100)
    r = esc.e.cliente.post(f"/recepciones/{rec}/propuestas", json={"precio_kg": "13"}, headers=esc.comprador["h"])
    prop_carga = r.json()["propuesta_id"]
    assert prop and prop_carga

    def ids(quien: dict[str, Any]) -> set[int]:
        lista = esc.e.cliente.get("/propuestas", headers=quien["h"]).json()
        return {p["id"] for p in lista}

    assert ids(esc.admin) == ids(autorizador) == ids(esc.comprador) == {prop, prop_carga}
    for nadie in (esc.basculista, esc.comprador2, sin_permiso_aqui):
        assert ids(nadie) == set(), nadie["nombre"]

    # Detalle de la preboleta: el basculista la ve (es de su unidad), pero sin propuestas ni su rastro.
    d = esc.detalle(pb["id"], esc.basculista)
    assert d["propuestas"] == []
    assert d["preboleta"]["propuestas_pendientes"] == 0
    assert d["recepciones"][0]["propuesta_pendiente"] is False
    assert not TIPOS_DE_PROPUESTA & {m["tipo"] for m in d["movimientos"]}
    [en_lista] = esc.e.cliente.get("/preboletas", headers=esc.basculista["h"]).json()["elementos"]
    assert en_lista["propuestas_pendientes"] == 0
    bitacora = esc.e.cliente.get("/movimientos", params={"limite": 200}, headers=esc.basculista["h"]).json()
    assert bitacora["elementos"] and not TIPOS_DE_PROPUESTA & {m["tipo"] for m in bitacora["elementos"]}
    # Quien sí la ve, la ve completa.
    d = esc.detalle(pb["id"], esc.comprador)
    assert {p["id"] for p in d["propuestas"]} == {prop, prop_carga}
    assert d["preboleta"]["propuestas_pendientes"] == 2 and d["recepciones"][0]["propuesta_pendiente"] is True
    assert "propuesta_precio" in {m["tipo"] for m in d["movimientos"]}
    assert esc.detalle(pb["id"], esc.admin)["preboleta"]["propuestas_pendientes"] == 2

    # Resolver una propuesta que no ve: 404 (no existe para él), no 403.
    for nadie in (esc.basculista, esc.comprador2, sin_permiso_aqui):
        r = esc.e.cliente.post(f"/propuestas/{prop}/rechazar", json={}, headers=nadie["h"])
        assert r.status_code == 404, nadie["nombre"]
    r = esc.e.cliente.post(f"/propuestas/{prop}/autorizar", json={}, headers=autorizador["h"])
    assert r.status_code == 200, r.text
    bitacora = esc.e.cliente.get("/movimientos", params={"limite": 200}, headers=esc.basculista["h"]).json()
    assert not TIPOS_DE_PROPUESTA & {m["tipo"] for m in bitacora["elementos"]}


def test_el_dueno_ve_la_propuesta_que_hizo_un_admin(esc: Escenario) -> None:
    """D2: el comprador dueño de la preboleta ve las propuestas sobre ella aunque las haya hecho un Admin."""
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta()
    r = esc.e.cliente.post(f"/preboletas/{pb['id']}/propuestas", json={"precio_kg": "17"}, headers=esc.admin["h"])
    prop = r.json()["propuesta_id"]
    [vista] = esc.e.cliente.get("/propuestas", headers=esc.comprador["h"]).json()
    assert vista["id"] == prop and not vista["es_propia"] and not vista["puede_resolver"]
    # La ve, pero no la puede autorizar: 403 (sí existe para él), no 404.
    r = esc.e.cliente.post(f"/propuestas/{prop}/autorizar", json={}, headers=esc.comprador["h"])
    assert r.status_code == 403 and r.json()["codigo"] == "sin_permiso"


def test_eventos_de_propuesta_solo_a_quien_la_ve(esc: Escenario, bd_prueba: BaseDePrueba) -> None:
    """D2: los eventos propuesta.* reales (NOTIFY preboletas_eventos) no llegan al basculista ni a otro comprador."""
    import json

    import psycopg

    from app.tiempo_real.hub import puede_recibir
    from app.usuario import Usuario

    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    autorizador = esc.e.colaborador("Daniel Autoriza", ["Comprador"])
    esc.e.permiso(autorizador["id"], "autorizar_precios", YUC, esc.admin["id"])
    pb = esc.crear_preboleta()
    with psycopg.connect(bd_prueba.url, autocommit=True) as escucha:
        escucha.execute("LISTEN preboletas_eventos")
        r = esc.e.cliente.post(
            f"/preboletas/{pb['id']}/propuestas", json={"precio_kg": "17"}, headers=esc.comprador["h"]
        )
        prop = r.json()["propuesta_id"]
        r = esc.e.cliente.post(f"/propuestas/{prop}/rechazar", json={}, headers=autorizador["h"])
        assert r.status_code == 200, r.text
        eventos = [json.loads(n.payload) for n in escucha.notifies(timeout=2, stop_after=50)]
    de_propuesta = [e for e in eventos if str(e["evento"]).startswith("propuesta.")]
    assert {e["evento"] for e in de_propuesta} == {"propuesta.creada", "propuesta.resuelta"}

    def usuario(
        c: dict[str, Any], roles: set[str], unidad: int = YUC, permisos: frozenset[tuple[str, int]] = frozenset()
    ) -> Usuario:
        return Usuario(int(c["id"]), "x", "x@x.mx", unidad, frozenset(roles), permisos)

    basculista = usuario(esc.basculista, {"Basculista"})
    otro_comprador = usuario(esc.comprador2, {"Comprador"}, TEC)
    dueno = usuario(esc.comprador, {"Comprador"})
    autoriza = usuario(autorizador, {"Comprador"}, permisos=frozenset({("autorizar_precios", YUC)}))
    admin = usuario(esc.admin, {"Admin"})
    for evento in de_propuesta:
        assert not puede_recibir(basculista, evento), evento
        assert not puede_recibir(otro_comprador, evento), evento
        assert puede_recibir(dueno, evento) and puede_recibir(autoriza, evento) and puede_recibir(admin, evento)


def test_propuesta_igual_al_dia_se_aplica_sola(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta()
    r = esc.e.cliente.post(f"/preboletas/{pb['id']}/propuestas", json={"precio_kg": "15"}, headers=esc.comprador["h"])
    assert r.json() == {"propuesta_id": None}
    # Una propuesta nueva reemplaza a la anterior pendiente.
    p1 = esc.e.cliente.post(f"/preboletas/{pb['id']}/propuestas", json={"precio_kg": "17"}, headers=esc.comprador["h"])
    p2 = esc.e.cliente.post(f"/preboletas/{pb['id']}/propuestas", json={"precio_kg": "18"}, headers=esc.comprador["h"])
    estados = esc.e.todos("SELECT id, estado FROM preboletas.propuestas_precio ORDER BY id")
    assert [e["estado"] for e in estados] == ["cancelada", "pendiente"]
    assert estados[1]["id"] == p2.json()["propuesta_id"] != p1.json()["propuesta_id"]


def test_propuesta_pendiente_se_resuelve_sola_con_el_precio_del_dia(esc: Escenario) -> None:
    pb = esc.crear_preboleta(precio_kg="14")  # sin precio del día: pactado con autorización
    r = esc.e.cliente.put(
        f"/unidades/{YUC}/precios/{LIMON}", json={"precio_kg": "14", "tipo_pago_id": 2}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text
    estado = esc.e.uno("SELECT estado FROM preboletas.propuestas_precio WHERE id = %s", pb["propuesta_id"])["estado"]
    assert estado == "resuelta_sola"


def test_supera_el_tope_se_marca(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "pactado", esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="16")
    [prop] = esc.detalle(pb["id"])["propuestas"]
    assert prop["supera_tope"] and prop["estado"] == "pendiente"


def test_propuesta_por_carga(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta()
    rec = esc.entrada(pb["id"], 100)
    r = esc.e.cliente.post(f"/recepciones/{rec}/propuestas", json={"precio_kg": "13"}, headers=esc.comprador["h"])
    prop = r.json()["propuesta_id"]
    esc.e.cliente.post(f"/propuestas/{prop}/autorizar", json={}, headers=esc.admin["h"])
    carga = esc.detalle(pb["id"])["recepciones"][0]
    assert carga["precio_ajustado_kg"] == 13 and carga["precio_kg_efectivo"] == 13


# ----------------------------------------------------------------------
# Precios, tolerancias, implementación
# ----------------------------------------------------------------------
def test_precio_del_dia_requiere_permiso_y_5_dias(esc: Escenario) -> None:
    datos = {"precio_kg": "15", "tipo_pago_id": 1}
    r = esc.e.cliente.put(f"/unidades/{YUC}/precios/{LIMON}", json=datos, headers=esc.comprador["h"])
    assert r.status_code == 403
    esc.e.permiso(esc.comprador["id"], "precios_diarios", YUC, esc.admin["id"])
    viejo = (date.today() - timedelta(days=10)).isoformat()
    r = esc.e.cliente.put(
        f"/unidades/{YUC}/precios/{LIMON}", json={**datos, "fecha": viejo}, headers=esc.comprador["h"]
    )
    assert r.status_code == 403
    r = esc.e.cliente.put(f"/unidades/{YUC}/precios/{LIMON}", json={**datos, "fecha": viejo}, headers=esc.admin["h"])
    assert r.status_code == 200
    precios = esc.e.cliente.get(f"/unidades/{YUC}/precios", headers=esc.comprador["h"]).json()
    assert {f["producto_codigo"] for f in precios["frutas"]} == {LIMON, PERSA}  # todas las frutas MP
    limon = next(f for f in precios["frutas"] if f["producto_codigo"] == LIMON)
    assert limon["tolerancia_pct"] == 10 and precios["dataverse_disponible"]


def test_precios_hoy_resumen_por_unidad_sin_dataverse(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    esc.e.precio_dia(TEC, LIMON, "12.5", "pactado", esc.admin["id"])
    esc.e.precio_dia(YUC, PERSA, "20", "corrida", esc.admin["id"], fecha=date.today() - timedelta(days=1))  # ayer
    esc.e.dataverse.caido = True  # el resumen no consulta Dataverse

    admin = esc.e.cliente.get("/precios-hoy", headers=esc.admin["h"])
    assert admin.status_code == 200, admin.text
    por_unidad = {u["unidad_negocio_id"]: u for u in admin.json()}
    assert len(por_unidad) == 4  # todas las unidades, aunque no tengan precio
    yuc = por_unidad[YUC]["frutas"]
    assert [(f["producto_codigo"], f["precio_kg"], f["tipo_pago_clave"]) for f in yuc] == [(LIMON, 15, "rendimiento")]
    assert por_unidad[TEC]["frutas"][0]["tipo_pago_clave"] == "pactado"
    assert all(not u["frutas"] for k, u in por_unidad.items() if k not in (YUC, TEC))

    # Con el permiso en una sola unidad, solo esa; sin permiso en ninguna, 403.
    esc.e.permiso(esc.comprador["id"], "precios_diarios", YUC, esc.admin["id"])
    comprador = esc.e.cliente.get("/precios-hoy", headers=esc.comprador["h"]).json()
    assert [u["unidad_negocio_id"] for u in comprador] == [YUC]
    r = esc.e.cliente.get("/precios-hoy", headers=esc.comprador2["h"])
    assert r.status_code == 403 and r.json()["codigo"] == "sin_permiso"


def test_tolerancia_solo_admin_y_no_cambia_preboletas_creadas(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    r = esc.e.cliente.put(
        f"/unidades/{YUC}/tolerancias/{LIMON}", json={"tolerancia_pct": "20"}, headers=esc.comprador["h"]
    )
    assert r.status_code == 403
    r = esc.e.cliente.put(f"/unidades/{YUC}/tolerancias/{LIMON}", json={"tolerancia_pct": "20"}, headers=esc.admin["h"])
    assert r.status_code == 200
    assert esc.detalle(pb["id"])["preboleta"]["tolerancia_pct"] == 10
    nueva = esc.crear_preboleta()
    assert esc.detalle(nueva["id"])["preboleta"]["cajas_maximas"] == 120


def test_implementacion_en_hora_de_mexico(esc: Escenario) -> None:
    r = esc.e.cliente.put(
        "/unidades/1/implementacion", json={"inicio_operacion_at": "2026-11-11T08:00:00"}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text
    fila = esc.e.uno(
        "SELECT to_char(inicio_operacion_at AT TIME ZONE 'UTC', 'HH24:MI') AS utc FROM preboletas.unidades_config "
        "WHERE unidad_negocio_id = 1"
    )
    assert fila["utc"] == "14:00"  # 08:00 en México (UTC-6)
    r = esc.e.cliente.put("/unidades/1/implementacion", json={"inicio_operacion_at": None}, headers=esc.admin["h"])
    unidades = {u["id"]: u for u in esc.e.cliente.get("/unidades", headers=esc.admin["h"]).json()}
    assert unidades[1]["opera"] is False and unidades[YUC]["opera"] is True


# ----------------------------------------------------------------------
# Cajas, permisos y canales (Admin)
# ----------------------------------------------------------------------
def test_cajas_por_fruta(esc: Escenario) -> None:
    r = esc.e.cliente.post("/tipos-caja", json={"nombre": "Caja grande", "kg_por_caja": "20"}, headers=esc.admin["h"])
    assert r.status_code == 201
    caja = r.json()["id"]
    assert esc.e.cliente.put(f"/tipos-caja/{caja}/frutas/{PERSA}", headers=esc.admin["h"]).status_code == 200
    assert (
        esc.e.cliente.post(
            "/tipos-caja", json={"nombre": "Caja grande", "kg_por_caja": "20"}, headers=esc.admin["h"]
        ).status_code
        == 409
    )
    # No se puede quitar una caja que ya usa una preboleta.
    esc.crear_preboleta()
    r = esc.e.cliente.delete(f"/tipos-caja/{esc.caja_id}/frutas/{LIMON}", headers=esc.admin["h"])
    assert r.status_code == 409 and r.json()["codigo"] == "caja_en_uso"
    assert esc.e.cliente.delete(f"/tipos-caja/{caja}/frutas/{PERSA}", headers=esc.admin["h"]).status_code == 200
    assert esc.e.cliente.patch(f"/tipos-caja/{caja}", json={"activo": False}, headers=esc.admin["h"]).status_code == 200
    assert (
        esc.e.cliente.post(
            "/tipos-caja", json={"nombre": "X", "kg_por_caja": "1"}, headers=esc.comprador["h"]
        ).status_code
        == 403
    )


def test_permisos_y_canales(esc: Escenario) -> None:
    ruta = f"/colaboradores/{esc.comprador['id']}/permisos/autorizar_precios/{YUC}"
    assert esc.e.cliente.put(ruta, headers=esc.comprador["h"]).status_code == 403
    assert esc.e.cliente.put(ruta, headers=esc.admin["h"]).status_code == 200
    r = esc.e.cliente.put(
        f"/colaboradores/{esc.comprador['id']}/canales", json={"correo": True, "push": True}, headers=esc.admin["h"]
    )
    assert r.status_code == 200
    lista = {c["id"]: c for c in esc.e.cliente.get("/admin/colaboradores", headers=esc.admin["h"]).json()}
    assert lista[esc.comprador["id"]]["canales"] == ["correo", "push"]
    assert lista[esc.comprador["id"]]["permisos"] == [{"permiso": "autorizar_precios", "unidad_negocio_id": YUC}]
    assert esc.e.cliente.delete(ruta, headers=esc.admin["h"]).status_code == 200
    assert "permiso_colaborador" in {m["tipo"] for m in esc.e.todos("SELECT tipo FROM preboletas.movimientos")}


def test_canales_por_casilla_no_se_pisan(esc: Escenario) -> None:
    """Cada casilla manda solo su canal: marcar correo y luego push deja los dos (antes el 2do deshacía el 1ro)."""
    ruta = f"/colaboradores/{esc.comprador2['id']}/canales"

    def canales() -> list[str]:
        lista = {c["id"]: c for c in esc.e.cliente.get("/admin/colaboradores", headers=esc.admin["h"]).json()}
        resultado: list[str] = lista[esc.comprador2["id"]]["canales"]
        return resultado

    assert esc.e.cliente.put(ruta, json={"correo": True}, headers=esc.admin["h"]).status_code == 200
    assert esc.e.cliente.put(ruta, json={"push": True}, headers=esc.admin["h"]).status_code == 200
    assert canales() == ["correo", "push"]
    assert esc.e.cliente.put(ruta, json={"push": False}, headers=esc.admin["h"]).status_code == 200
    assert canales() == ["correo"]  # quitar push no toca correo
    assert esc.e.cliente.put(ruta, json={"push": None, "correo": False}, headers=esc.admin["h"]).status_code == 200
    assert canales() == []
    r = esc.e.cliente.put(ruta, json={}, headers=esc.admin["h"])
    assert r.status_code == 400 and r.json()["codigo"] == "validacion"
    assert esc.e.cliente.put(ruta, json={"correo": True}, headers=esc.comprador["h"]).status_code == 403


# ----------------------------------------------------------------------
# Avisos: campana, correo y push
# ----------------------------------------------------------------------
def test_push_solo_lleva_tipo_de_aviso_y_folio(esc: Escenario) -> None:
    """
    V8: el push se ve en la pantalla de bloqueo y pasa por Expo y FCM: título = tipo de aviso, cuerpo = folio,
    data = solo ids. Nunca precios, proveedor, cajas, kilos ni observaciones. La campana y el correo no cambian.
    """
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    for quien, token in ((esc.comprador, "ExponentPushToken[comprador]"), (esc.admin, "ExponentPushToken[admin]")):
        r = esc.e.cliente.put(
            f"/colaboradores/{quien['id']}/canales", json={"correo": False, "push": True}, headers=esc.admin["h"]
        )
        assert r.status_code == 200, r.text
        r = esc.e.cliente.post("/dispositivos", json={"token": token, "plataforma": "android"}, headers=quien["h"])
        assert r.status_code == 200
    pb = esc.crear_preboleta(precio_kg="16")  # Nueva propuesta de precio → Admin
    folio_pb = pb["folio"]
    r = esc.e.cliente.post(f"/propuestas/{pb['propuesta_id']}/autorizar", json={}, headers=esc.admin["h"])
    assert r.status_code == 200, r.text  # Propuesta autorizada → comprador
    esc.entrada(pb["id"], 10)  # faltante → Incidencia de cantidad
    esc.e.procesar(esc.e.boleta(YUC, "MP2520", bruto="7780", tara="7600"))  # 10 cajas de 18 kg; libera la báscula
    # La única carga completó su boleta: se cerró sola con incidencias. El cierre a mano, en otra.
    pb2 = esc.crear_preboleta(multiples_cargas=True)
    esc.carga_completa(pb2["id"], 40)
    observacion = "Pagó $9.99 en efectivo, 37 cajas y 512 kg de MP2520"
    r = esc.e.cliente.post(
        f"/preboletas/{pb2['id']}/cierre-manual", json={"observacion": observacion}, headers=esc.comprador["h"]
    )
    assert r.status_code == 200, r.text  # Cierre a mano → Admin
    enviar_pendientes(esc.e.servicios.bd, esc.e.push)

    enviados = {(m["tokens"][0], m["titulo"], m["cuerpo"]) for m in esc.e.push.mensajes}
    assert ("ExponentPushToken[admin]", "Nueva propuesta de precio", folio_pb) in enviados
    assert ("ExponentPushToken[comprador]", "Propuesta autorizada", folio_pb) in enviados
    assert ("ExponentPushToken[comprador]", "Incidencia de cantidad", folio_pb) in enviados
    assert ("ExponentPushToken[admin]", "Preboleta cerrada con incidencias", folio_pb) in enviados
    assert ("ExponentPushToken[admin]", "Cierre a mano", pb2["folio"]) in enviados
    proveedor = esc.e.uno("SELECT proveedor_nombre FROM preboletas.preboletas WHERE id = %s", pb["id"])
    for m in esc.e.push.mensajes:
        texto = f"{m['titulo']} {m['cuerpo']}"
        assert m["cuerpo"] in (folio_pb, pb2["folio"]), m
        for prohibido in ("$", "16", "cajas", "kg", "MP2520", proveedor["proveedor_nombre"], "efectivo", "Pagó"):
            assert prohibido not in texto, (prohibido, m)
        assert set(m["datos"]) <= {"preboleta_id", "incidencia_id", "propuesta_id"}
        assert m["datos"]["preboleta_id"] in (pb["id"], pb2["id"])
    # La campana conserva el texto completo.
    campana = esc.e.todos("SELECT mensaje FROM preboletas.notificaciones WHERE canal = 'app' ORDER BY id")
    assert any(observacion in f["mensaje"] for f in campana)
    assert any("$16" in f["mensaje"] or "16.00" in f["mensaje"] for f in campana)


def test_envio_de_avisos(esc: Escenario) -> None:
    esc.e.cliente.put(
        f"/colaboradores/{esc.comprador['id']}/canales", json={"correo": True, "push": True}, headers=esc.admin["h"]
    )
    r = esc.e.cliente.post(
        "/dispositivos", json={"token": "ExponentPushToken[abc]", "plataforma": "android"}, headers=esc.comprador["h"]
    )
    assert r.status_code == 200
    pb = esc.crear_preboleta()
    esc.entrada(pb["id"], 10)  # faltante → avisa al comprador
    assert esc.e.cliente.get("/notificaciones/sin-leer", headers=esc.comprador["h"]).json()["total"] >= 1
    assert enviar_pendientes(esc.e.servicios.bd, esc.e.push) >= 2
    filas = {
        f["canal"]: f
        for f in esc.e.todos(
            "SELECT canal, estado, ultimo_error FROM preboletas.notificaciones WHERE destinatario_id = %s",
            esc.comprador["id"],
        )
    }
    assert filas["push"]["estado"] == "enviada"
    assert (filas["correo"]["estado"], filas["correo"]["ultimo_error"]) == ("fallida", "correo_no_configurado")
    assert esc.e.push.enviados[0][0] == ["ExponentPushToken[abc]"]
    avisos = esc.e.cliente.get("/notificaciones", headers=esc.comprador["h"]).json()
    assert {e["canal"] for e in avisos[0]["entregas"]} == {"correo", "push"}
    r = esc.e.cliente.post("/notificaciones/leidas", json={}, headers=esc.comprador["h"])
    assert r.json()["marcados"] >= 1
    assert esc.e.cliente.get("/notificaciones/sin-leer", headers=esc.comprador["h"]).json()["total"] == 0
    assert esc.e.cliente.get("/notificaciones/envios", headers=esc.comprador["h"]).status_code == 403


def test_token_push_invalido_se_da_de_baja(esc: Escenario) -> None:
    esc.e.cliente.put(
        f"/colaboradores/{esc.comprador['id']}/canales", json={"correo": False, "push": True}, headers=esc.admin["h"]
    )
    esc.e.cliente.post("/dispositivos", json={"token": "ExponentPushToken[viejo]"}, headers=esc.comprador["h"])
    esc.e.push.invalidos.add("ExponentPushToken[viejo]")
    pb = esc.crear_preboleta()
    esc.entrada(pb["id"], 10)
    enviar_pendientes(esc.e.servicios.bd, esc.e.push)
    disp = esc.e.uno("SELECT activo, motivo_baja FROM preboletas.dispositivos_push")
    assert (disp["activo"], disp["motivo_baja"]) == (False, "token_invalido")


# ----------------------------------------------------------------------
# Bitácora
# ----------------------------------------------------------------------
def test_bitacora_visible_por_rol(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    otra = esc.crear_preboleta(esc.admin, comprador_id=esc.comprador2["id"])
    mios = esc.e.cliente.get("/movimientos", headers=esc.comprador["h"]).json()
    assert {m["preboleta_id"] for m in mios["elementos"]} == {pb["id"]}
    todos = esc.e.cliente.get("/movimientos", headers=esc.admin["h"]).json()
    assert {m["preboleta_id"] for m in todos["elementos"]} >= {pb["id"], otra["id"]}
    filtrado = esc.e.cliente.get(
        "/movimientos", params={"tipos": ["preboleta_creada"], "preboleta_id": otra["id"]}, headers=esc.admin["h"]
    ).json()
    assert filtrado["total"] == 1 and filtrado["elementos"][0]["quien"] == "Eduardo Admin"
    assert (
        esc.e.cliente.get(
            "/movimientos", params={"desde": "2030-01-02", "hasta": "2030-01-01"}, headers=esc.admin["h"]
        ).status_code
        == 400
    )
