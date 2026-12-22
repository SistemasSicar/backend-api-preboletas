"""Editar preboleta (PATCH /preboletas/{id}) y regla de la fecha de llegada al crear y al editar."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import psycopg

from tests.conftest import LIMON, PERSA, YUC, BaseDePrueba, Escenario


def _hoy(esc: Escenario) -> date:
    valor: date = esc.e.uno("SELECT core.hoy() AS h")["h"]
    return valor


def _editar(esc: Escenario, pb_id: int, quien: dict[str, Any] | None = None, **datos: Any) -> Any:
    return esc.e.cliente.patch(f"/preboletas/{pb_id}", json=datos, headers=(quien or esc.comprador)["h"])


def _movs(esc: Escenario, pb_id: int, tipo: str) -> list[dict[str, Any]]:
    return esc.e.todos(
        "SELECT tipo, descripcion, datos, colaborador_id FROM preboletas.movimientos "
        "WHERE preboleta_id = %s AND tipo = %s ORDER BY id",
        pb_id,
        tipo,
    )


def _ligar_carga(esc: Escenario, pb_id: int) -> None:
    """Entrada a báscula y 1ra pesada: la carga queda activa y la báscula libre (en_proceso)."""
    esc.entrada(pb_id, 100)
    esc.e.procesar(esc.e.boleta(YUC, "MP2520", bruto="9400"))


# ----------------------------------------------------------------------
# Quién
# ----------------------------------------------------------------------
def test_editan_su_comprador_y_el_admin(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    assert esc.detalle(pb["id"], esc.comprador)["acciones"]["editar"]
    assert esc.detalle(pb["id"], esc.admin)["acciones"]["editar"]
    assert not esc.detalle(pb["id"], esc.basculista)["acciones"]["editar"]

    r = _editar(esc, pb["id"], cantidad=120)
    assert r.status_code == 200, r.text
    r = _editar(esc, pb["id"], esc.admin, cantidad=130)
    assert r.status_code == 200, r.text
    assert esc.detalle(pb["id"])["preboleta"]["cajas_negociadas"] == 130
    quienes = [m["colaborador_id"] for m in _movs(esc, pb["id"], "cantidad_preboleta")]
    assert quienes == [esc.comprador["id"], esc.admin["id"]]


def test_otro_comprador_y_el_basculista_no_editan(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    r = _editar(esc, pb["id"], esc.comprador2, cantidad=120)
    assert r.status_code == 404  # no la ve
    r = _editar(esc, pb["id"], esc.basculista, cantidad=120)
    # La ve (su unidad), pero nunca edita. Código propio: rol_insuficiente cierra la sesión en la app.
    assert r.status_code == 403 and r.json()["codigo"] == "sin_permiso"
    assert esc.detalle(pb["id"])["preboleta"]["cajas_negociadas"] == 100
    assert esc.e.uno("SELECT count(*) AS n FROM preboletas.movimientos WHERE tipo = 'cantidad_preboleta'")["n"] == 0


# ----------------------------------------------------------------------
# Cuándo: solo pendiente
# ----------------------------------------------------------------------
def test_camion_en_bascula_409(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    esc.entrada(pb["id"], 100)
    assert not esc.detalle(pb["id"], esc.comprador)["acciones"]["editar"]
    r = _editar(esc, pb["id"], cantidad=120)
    assert r.status_code == 409 and r.json()["codigo"] == "preboleta_en_bascula"


def test_carga_activa_409(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    _ligar_carga(esc, pb["id"])
    assert esc.detalle(pb["id"])["preboleta"]["estado"] == "en_proceso"
    assert not esc.detalle(pb["id"], esc.comprador)["acciones"]["editar"]
    r = _editar(esc, pb["id"], esc.admin, cantidad=120)
    assert r.status_code == 409 and r.json()["codigo"] == "preboleta_con_cargas"


def test_cerrada_409(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    esc.carga_completa(pb["id"])  # su única carga completa: se cierra sola
    assert not esc.detalle(pb["id"], esc.comprador)["acciones"]["editar"]
    r = _editar(esc, pb["id"], cantidad=120)
    assert r.status_code == 409 and r.json()["codigo"] == "preboleta_cerrada"


def test_solo_cargas_canceladas_si_deja(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    rec = esc.entrada(pb["id"], 100)
    r = esc.e.cliente.post(f"/recepciones/{rec}/cancelar", json={"motivo": "Se regresó"}, headers=esc.basculista["h"])
    assert r.status_code == 200, r.text
    assert esc.detalle(pb["id"], esc.comprador)["acciones"]["editar"]
    r = _editar(esc, pb["id"], cantidad=120)
    assert r.status_code == 200, r.text
    assert esc.detalle(pb["id"])["preboleta"]["cajas_negociadas"] == 120


# ----------------------------------------------------------------------
# Qué: cantidad, tipo de negociación y caja
# ----------------------------------------------------------------------
def test_cambio_de_caja_en_kilos_recalcula_cajas_y_rango_con_su_tolerancia(esc: Escenario) -> None:
    pb = esc.crear_preboleta(tipo_negociacion="kilos", cantidad="1800")  # 18 kg → 100 cajas (90–110)
    # La tolerancia global cambia después de crearla: la preboleta conserva la suya (10%).
    esc.e.con.execute("UPDATE preboletas.tolerancias SET tolerancia_pct = 20 WHERE producto_codigo = %s", (LIMON,))
    grande = esc.e.caja("Caja grande", "20")
    r = _editar(esc, pb["id"], tipo_caja_id=grande)
    assert r.status_code == 200, r.text
    d = esc.detalle(pb["id"])["preboleta"]
    assert (d["tipo_caja_id"], d["kg_por_caja"], d["kg_negociados"]) == (grande, 20, 1800)
    assert (d["cajas_negociadas"], d["cajas_minimas"], d["cajas_maximas"]) == (90, 81, 99)
    assert d["tolerancia_pct"] == 10
    [mov] = _movs(esc, pb["id"], "caja_preboleta")
    assert "Caja estándar (18 kg) → Caja grande (20 kg)" in mov["descripcion"]
    assert "cajas 100 (90–110) → 90 (81–99)" in mov["descripcion"]
    assert mov["datos"]["antes"]["tipo_caja_id"] == esc.caja_id and mov["datos"]["despues"]["tipo_caja_id"] == grande
    assert (mov["datos"]["antes"]["cajas_negociadas"], mov["datos"]["despues"]["cajas_negociadas"]) == (100, 90)
    assert _movs(esc, pb["id"], "cantidad_preboleta") == []  # los kilos no cambiaron


def test_cambio_de_caja_en_cajas_conserva_las_cajas(esc: Escenario) -> None:
    pb = esc.crear_preboleta()  # 100 cajas
    grande = esc.e.caja("Caja grande", "20")
    assert _editar(esc, pb["id"], tipo_caja_id=grande).status_code == 200
    d = esc.detalle(pb["id"])["preboleta"]
    assert (d["cajas_negociadas"], d["kg_por_caja"], d["kg_negociados"]) == (100, 20, None)


def test_caja_inactiva_o_no_permitida(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    de_persa = esc.e.caja("Caja persa", "20", frutas=("02",))
    r = _editar(esc, pb["id"], tipo_caja_id=de_persa)
    assert r.status_code == 400 and r.json()["codigo"] == "caja_no_permitida"
    inactiva = esc.e.caja("Caja vieja", "20")
    esc.e.con.execute("UPDATE preboletas.tipos_caja SET activo = false WHERE id = %s", (inactiva,))
    r = _editar(esc, pb["id"], tipo_caja_id=inactiva)
    assert r.status_code == 400 and "activa" in r.json()["mensaje"]


def test_cambio_de_cajas_a_kilos(esc: Escenario) -> None:
    pb = esc.crear_preboleta()  # 100 cajas de 18 kg
    r = _editar(esc, pb["id"], tipo_negociacion="kilos")
    assert r.status_code == 400 and "cantidad" in r.json()["mensaje"]
    r = _editar(esc, pb["id"], tipo_negociacion="kilos", cantidad="900")
    assert r.status_code == 200, r.text
    d = esc.detalle(pb["id"])["preboleta"]
    assert (d["tipo_negociacion"], d["kg_negociados"], d["cajas_negociadas"]) == ("kilos", 900, 50)
    assert (d["cajas_minimas"], d["cajas_maximas"]) == (45, 55)
    [tipo] = _movs(esc, pb["id"], "tipo_negociacion")
    assert tipo["datos"] == {"antes": "cajas", "despues": "kilos"}
    [cant] = _movs(esc, pb["id"], "cantidad_preboleta")
    assert "cantidad 100 cajas → 900.00 kg" in cant["descripcion"]


def test_validaciones_de_cantidad(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    assert _editar(esc, pb["id"], cantidad="10.5").status_code == 400  # cajas enteras
    assert _editar(esc, pb["id"], cantidad=0).status_code == 422
    r = _editar(esc, pb["id"], tipo_negociacion="kilos", cantidad="5")  # no alcanza ni una caja
    assert r.status_code == 400
    r = _editar(esc, pb["id"])
    assert r.status_code == 400 and r.json()["codigo"] == "validacion"


def test_sin_cambios_no_deja_movimientos(esc: Escenario) -> None:
    pb = esc.crear_preboleta()
    antes = esc.e.uno("SELECT count(*) AS n FROM preboletas.movimientos")["n"]
    r = _editar(esc, pb["id"], cantidad=100, tipo_caja_id=esc.caja_id, fecha_llegada=_hoy(esc).isoformat())
    assert r.status_code == 200, r.text
    assert esc.e.uno("SELECT count(*) AS n FROM preboletas.movimientos")["n"] == antes


# ----------------------------------------------------------------------
# Fecha y precio
# ----------------------------------------------------------------------
def test_cambio_de_fecha_sigue_el_precio_del_dia(esc: Escenario) -> None:
    hoy = _hoy(esc)
    manana, pasado = hoy + timedelta(days=1), hoy + timedelta(days=2)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"], fecha=hoy)
    esc.e.precio_dia(YUC, LIMON, "17", "corrida", esc.admin["id"], fecha=manana)
    pb = esc.crear_preboleta()
    assert esc.detalle(pb["id"])["preboleta"]["precio_kg_efectivo"] == 15

    assert _editar(esc, pb["id"], fecha_llegada=manana.isoformat()).status_code == 200
    d = esc.detalle(pb["id"])["preboleta"]
    corrida = esc.e.uno("SELECT id FROM preboletas.tipos_pago WHERE clave = 'corrida'")["id"]
    assert (d["fecha_llegada"], d["precio_kg_efectivo"], d["tipo_pago_id_efectivo"]) == (
        manana.isoformat(),
        17,
        corrida,
    )
    [fecha] = _movs(esc, pb["id"], "fecha_preboleta")
    assert fecha["datos"] == {"antes": hoy.isoformat(), "despues": manana.isoformat()}
    precios = _movs(esc, pb["id"], "precio_preboleta")
    assert "$15.00/kg → Precio a Corrida $17.00/kg" in precios[-1]["descripcion"]
    assert precios[-1]["datos"]["antes"]["precio_kg"] == 15 and precios[-1]["datos"]["despues"]["precio_kg"] == 17

    # Nuevo día sin precio: queda sin precio y sin tipo, y lo tomará cuando se capture.
    assert _editar(esc, pb["id"], fecha_llegada=pasado.isoformat()).status_code == 200
    d = esc.detalle(pb["id"])["preboleta"]
    assert (d["precio_kg_efectivo"], d["tipo_pago_id_efectivo"]) == (None, None)
    ultimo = _movs(esc, pb["id"], "precio_preboleta")[-1]
    assert "→ sin precio" in ultimo["descripcion"] and "cuando se capture" in ultimo["descripcion"]
    assert ultimo["datos"]["despues"] == {"precio_kg": None, "tipo_pago_id": None}
    # Cuando se captura el precio de ese día, la preboleta lo toma.
    esc.e.precio_dia(YUC, LIMON, "16", "rendimiento", esc.admin["id"], fecha=pasado)
    assert esc.detalle(pb["id"])["preboleta"]["precio_kg_efectivo"] == 16


def test_mismo_precio_en_el_nuevo_dia_no_deja_movimiento_de_precio(esc: Escenario) -> None:
    hoy = _hoy(esc)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"], fecha=hoy)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"], fecha=hoy + timedelta(days=1))
    pb = esc.crear_preboleta()
    assert _editar(esc, pb["id"], fecha_llegada=(hoy + timedelta(days=1)).isoformat()).status_code == 200
    assert len(_movs(esc, pb["id"], "fecha_preboleta")) == 1
    assert _movs(esc, pb["id"], "precio_preboleta") == []


def test_cambio_de_fecha_con_precio_propio_lo_conserva(esc: Escenario) -> None:
    hoy = _hoy(esc)
    manana = hoy + timedelta(days=1)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"], fecha=hoy)
    esc.e.precio_dia(YUC, LIMON, "17", "corrida", esc.admin["id"], fecha=manana)
    # Propuesta autorizada: precio propio.
    autorizada = esc.crear_preboleta(precio_kg="16")
    r = esc.e.cliente.post(f"/propuestas/{autorizada['propuesta_id']}/autorizar", json={}, headers=esc.admin["h"])
    assert r.status_code == 200, r.text
    # Propuesta pendiente.
    pendiente = esc.crear_preboleta(precio_kg="18")

    for pb in (autorizada, pendiente):
        assert _editar(esc, pb["id"], fecha_llegada=manana.isoformat()).status_code == 200
    d = esc.detalle(autorizada["id"])["preboleta"]
    assert d["precio_kg_efectivo"] == 16 and d["precio_personalizado"]
    # La propuesta solo cambió el precio: el tipo de pago sigue siendo el del día (ahora el de mañana)
    # y ese cambio sí queda en la bitácora; el precio propio no se mueve.
    corrida = esc.e.uno("SELECT id FROM preboletas.tipos_pago WHERE clave = 'corrida'")["id"]
    assert d["tipo_pago_id_efectivo"] == corrida and not d["tipo_pago_personalizado"]
    [mov] = [m for m in _movs(esc, autorizada["id"], "precio_preboleta") if "cambio de fecha" in m["descripcion"]]
    assert mov["datos"]["antes"]["precio_kg"] == 16 and mov["datos"]["despues"]["precio_kg"] == 16

    # Con precio y tipo propios no cambia nada del precio, y no hay movimiento de precio.
    pactado = esc.e.uno("SELECT id FROM preboletas.tipos_pago WHERE clave = 'pactado'")["id"]
    completa = esc.crear_preboleta()
    esc.e.con.execute(
        "UPDATE preboletas.preboletas SET precio_pactado_kg = 14, tipo_pago_id = %s WHERE id = %s",
        (pactado, completa["id"]),
    )
    assert _editar(esc, completa["id"], fecha_llegada=manana.isoformat()).status_code == 200
    d = esc.detalle(completa["id"])["preboleta"]
    assert (d["precio_kg_efectivo"], d["tipo_pago_id_efectivo"]) == (14, pactado)
    assert all("cambio de fecha" not in m["descripcion"] for m in _movs(esc, completa["id"], "precio_preboleta"))
    estado = esc.e.uno("SELECT estado FROM preboletas.propuestas_precio WHERE id = %s", pendiente["propuesta_id"])
    assert estado["estado"] == "pendiente"


def test_fecha_pasada_al_editar(esc: Escenario) -> None:
    ayer = (_hoy(esc) - timedelta(days=1)).isoformat()
    pb = esc.crear_preboleta()
    r = _editar(esc, pb["id"], fecha_llegada=ayer)
    assert r.status_code == 400 and r.json()["codigo"] == "fecha_pasada"
    r = _editar(esc, pb["id"], esc.admin, fecha_llegada=ayer)
    assert r.status_code == 200, r.text
    assert esc.detalle(pb["id"])["preboleta"]["fecha_llegada"] == ayer
    # Con la fecha pasada que puso el Admin, el comprador puede cambiar lo demás sin tocarla.
    r = _editar(esc, pb["id"], cantidad=110, fecha_llegada=ayer)
    assert r.status_code == 200, r.text


# ----------------------------------------------------------------------
# Fruta (lote 5a)
# ----------------------------------------------------------------------
def _preparar_persa(esc: Escenario, pct: str | None = "8") -> None:
    """La caja del escenario sirve también para la persa y Yucatán tiene su tolerancia."""
    esc.e.con.execute(
        "INSERT INTO preboletas.tipos_caja_productos (tipo_caja_id, producto_codigo, producto_nombre) "
        "VALUES (%s, %s, 'LIMON PERSA')",
        (esc.caja_id, PERSA),
    )
    if pct is not None:
        esc.e.tolerancia(YUC, PERSA, pct, esc.admin["id"])


def _tipo(esc: Escenario, clave: str) -> int:
    return int(esc.e.uno("SELECT id FROM preboletas.tipos_pago WHERE clave = %s", clave)["id"])


def test_cambio_de_fruta_toma_su_tolerancia_y_el_precio_del_dia(esc: Escenario) -> None:
    _preparar_persa(esc)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    esc.e.precio_dia(YUC, PERSA, "14", "corrida", esc.admin["id"])
    pb = esc.crear_preboleta()  # 100 cajas (90–110)
    r = _editar(esc, pb["id"], producto_codigo=PERSA)
    assert r.status_code == 200, r.text

    d = esc.detalle(pb["id"])["preboleta"]
    assert (d["producto_codigo"], d["producto_nombre"], d["tolerancia_pct"]) == (PERSA, "LIMON PERSA", 8)
    assert (d["cajas_negociadas"], d["cajas_minimas"], d["cajas_maximas"]) == (100, 92, 108)
    assert (d["tipo_caja_id"], d["kg_por_caja"]) == (esc.caja_id, 18)
    assert (d["precio_kg_efectivo"], d["tipo_pago_id_efectivo"]) == (14, _tipo(esc, "corrida"))
    assert esc.e.uno("SELECT producto_id FROM preboletas.preboletas WHERE id = %s", pb["id"])["producto_id"] is None

    [mov] = _movs(esc, pb["id"], "fruta_preboleta")
    assert mov["colaborador_id"] == esc.comprador["id"]
    assert mov["descripcion"] == (
        f"{pb['folio']}: fruta LIMON MEXICANO → LIMON PERSA; tolerancia 10% → 8%; cajas 100 (90–110) → 100 (92–108)"
    )
    antes, despues = mov["datos"]["antes"], mov["datos"]["despues"]
    assert (antes["producto_codigo"], antes["tolerancia_pct"], antes["cajas_minimas"]) == (LIMON, 10, 90)
    assert (despues["producto_codigo"], despues["tolerancia_pct"], despues["cajas_minimas"]) == (PERSA, 8, 92)
    precio = _movs(esc, pb["id"], "precio_preboleta")[-1]
    assert precio["descripcion"].endswith("→ Precio a Corrida $14.00/kg por el cambio de fruta")
    for tipo in ("cantidad_preboleta", "caja_preboleta", "fecha_preboleta"):
        assert _movs(esc, pb["id"], tipo) == []


def test_cambio_de_fruta_quita_el_precio_autorizado(esc: Escenario) -> None:
    _preparar_persa(esc, "10")
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="16", tipo_pago_id=_tipo(esc, "pactado"))
    r = esc.e.cliente.post(f"/propuestas/{pb['propuesta_id']}/autorizar", json={}, headers=esc.admin["h"])
    assert r.status_code == 200, r.text
    assert esc.detalle(pb["id"])["preboleta"]["precio_personalizado"]

    assert _editar(esc, pb["id"], producto_codigo=PERSA).status_code == 200
    d = esc.detalle(pb["id"])["preboleta"]
    assert not d["precio_personalizado"] and not d["tipo_pago_personalizado"]
    assert (d["precio_kg_efectivo"], d["tipo_pago_id_efectivo"]) == (None, None)  # la persa aún sin precio del día
    [mov] = _movs(esc, pb["id"], "fruta_preboleta")
    assert mov["descripcion"].endswith(
        "LIMON PERSA; se quitan el precio autorizado $16.00/kg y el tipo de pago autorizado (Precio Pactado) "
        "y sigue el del día"
    )
    assert mov["datos"]["antes"]["precio_pactado_kg"] == 16 and mov["datos"]["despues"]["precio_pactado_kg"] is None
    precio = _movs(esc, pb["id"], "precio_preboleta")[-1]
    assert "por el cambio de fruta (tomará el precio del día" in precio["descripcion"]
    # La autorizada se queda como estaba: es historial.
    estado = esc.e.uno("SELECT estado FROM preboletas.propuestas_precio WHERE id = %s", pb["propuesta_id"])["estado"]
    assert estado == "autorizada"


def test_cambio_de_fruta_cancela_la_propuesta_pendiente(esc: Escenario, bd_prueba: BaseDePrueba) -> None:
    _preparar_persa(esc)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="16")
    with psycopg.connect(bd_prueba.url) as otra:  # alguien la está resolviendo
        otra.execute("SELECT 1 FROM preboletas.propuestas_precio WHERE id = %s FOR UPDATE", (pb["propuesta_id"],))
        r = _editar(esc, pb["id"], producto_codigo=PERSA)
        assert r.status_code == 409 and r.json()["codigo"] == "propuesta_en_uso"
        otra.rollback()
    assert esc.detalle(pb["id"])["preboleta"]["producto_codigo"] == LIMON

    assert _editar(esc, pb["id"], producto_codigo=PERSA).status_code == 200
    estado = esc.e.uno("SELECT estado FROM preboletas.propuestas_precio WHERE id = %s", pb["propuesta_id"])["estado"]
    assert estado == "cancelada"
    [mov] = _movs(esc, pb["id"], "propuesta_cancelada")
    assert "cambió la fruta a LIMON PERSA" in mov["descripcion"]


def test_la_caja_debe_servir_para_la_nueva_fruta(esc: Escenario) -> None:
    esc.e.tolerancia(YUC, PERSA, "8", esc.admin["id"])
    pb = esc.crear_preboleta(tipo_negociacion="kilos", cantidad="1800")
    r = _editar(esc, pb["id"], producto_codigo=PERSA)  # la caja actual solo es de mexicano
    assert r.status_code == 400 and r.json()["codigo"] == "caja_no_permitida"
    de_persa = esc.e.caja("Caja persa", "20", frutas=(PERSA,))
    r = _editar(esc, pb["id"], producto_codigo=PERSA, tipo_caja_id=de_persa)
    assert r.status_code == 200, r.text
    d = esc.detalle(pb["id"])["preboleta"]
    assert (d["tipo_caja_id"], d["kg_por_caja"], d["cajas_negociadas"]) == (de_persa, 20, 90)
    assert (d["cajas_minimas"], d["cajas_maximas"]) == (83, 97)  # 8% de 90
    assert len(_movs(esc, pb["id"], "fruta_preboleta")) == len(_movs(esc, pb["id"], "caja_preboleta")) == 1


def test_fruta_sin_tolerancia_o_inexistente(esc: Escenario) -> None:
    _preparar_persa(esc, None)
    pb = esc.crear_preboleta()
    r = _editar(esc, pb["id"], producto_codigo=PERSA)
    assert r.status_code == 400 and r.json()["codigo"] == "sin_tolerancia"
    r = _editar(esc, pb["id"], producto_codigo="99")
    assert r.status_code == 400 and r.json()["codigo"] == "fruta_inexistente"
    assert esc.detalle(pb["id"])["preboleta"]["producto_codigo"] == LIMON


def test_fruta_y_fecha_en_un_solo_movimiento_de_precio(esc: Escenario) -> None:
    _preparar_persa(esc)
    manana = _hoy(esc) + timedelta(days=1)
    esc.e.precio_dia(YUC, LIMON, "15", "rendimiento", esc.admin["id"])
    esc.e.precio_dia(YUC, PERSA, "13", "rendimiento", esc.admin["id"], fecha=manana)
    pb = esc.crear_preboleta()
    previos = len(_movs(esc, pb["id"], "precio_preboleta"))
    assert _editar(esc, pb["id"], producto_codigo=PERSA, fecha_llegada=manana.isoformat()).status_code == 200
    precios = _movs(esc, pb["id"], "precio_preboleta")
    assert len(precios) == previos + 1 and precios[-1]["descripcion"].endswith("por el cambio de fruta y de fecha")
    assert esc.detalle(pb["id"])["preboleta"]["precio_kg_efectivo"] == 13


def test_dataverse_caido_solo_afecta_al_cambio_de_fruta(esc: Escenario) -> None:
    _preparar_persa(esc)
    pb = esc.crear_preboleta()
    esc.e.dataverse.caido = True
    r = _editar(esc, pb["id"], producto_codigo=PERSA, cantidad=120)
    assert r.status_code == 503 and r.json()["codigo"] == "dataverse_no_disponible"
    assert esc.detalle(pb["id"])["preboleta"]["cajas_negociadas"] == 100
    # Sin cambiar la fruta (o mandando la misma) no se consulta Dataverse.
    assert _editar(esc, pb["id"], producto_codigo=LIMON, cantidad=120).status_code == 200
    assert _editar(esc, pb["id"], producto_codigo=LIMON).status_code == 200
    assert esc.detalle(pb["id"])["preboleta"]["cajas_negociadas"] == 120
    assert _movs(esc, pb["id"], "fruta_preboleta") == []


def test_quien_y_cuando_cambia_la_fruta(esc: Escenario) -> None:
    _preparar_persa(esc)
    pb = esc.crear_preboleta()
    assert _editar(esc, pb["id"], esc.comprador2, producto_codigo=PERSA).status_code == 404
    r = _editar(esc, pb["id"], esc.basculista, producto_codigo=PERSA)
    assert r.status_code == 403 and r.json()["codigo"] == "sin_permiso"
    assert _editar(esc, pb["id"], esc.admin, producto_codigo=PERSA).status_code == 200
    _ligar_carga(esc, pb["id"])
    r = _editar(esc, pb["id"], producto_codigo=LIMON)
    assert r.status_code == 409 and r.json()["codigo"] == "preboleta_con_cargas"


# ----------------------------------------------------------------------
# Bitácora y tiempo real
# ----------------------------------------------------------------------
def test_cada_cambio_deja_su_movimiento(esc: Escenario) -> None:
    hoy = _hoy(esc)
    pb = esc.crear_preboleta()
    grande = esc.e.caja("Caja grande", "20")
    r = _editar(
        esc,
        pb["id"],
        tipo_negociacion="kilos",
        cantidad="2000",
        tipo_caja_id=grande,
        fecha_llegada=(hoy + timedelta(days=1)).isoformat(),
    )
    assert r.status_code == 200, r.text
    tipos = [m["tipo"] for m in esc.detalle(pb["id"], esc.comprador)["movimientos"]]
    for tipo in ("tipo_negociacion", "cantidad_preboleta", "caja_preboleta", "fecha_preboleta"):
        assert tipos.count(tipo) == 1, tipo
    [cant] = _movs(esc, pb["id"], "cantidad_preboleta")
    assert cant["datos"]["antes"]["cajas_negociadas"] == 100 and cant["datos"]["despues"]["kg_negociados"] == 2000
    assert "cajas 100 (90–110) → 100 (90–110)" not in cant["descripcion"]  # sin cambio de cajas no se repite


def test_emite_preboleta_actualizada(esc: Escenario, bd_prueba: BaseDePrueba) -> None:
    pb = esc.crear_preboleta()
    with psycopg.connect(bd_prueba.url, autocommit=True) as escucha:
        escucha.execute("LISTEN preboletas_eventos")
        assert _editar(esc, pb["id"], cantidad=120).status_code == 200
        eventos = [json.loads(n.payload) for n in escucha.notifies(timeout=2, stop_after=10)]
    actualizada = [e for e in eventos if e["evento"] == "preboleta.actualizada"]
    assert actualizada and actualizada[0]["preboleta_id"] == pb["id"]
    assert actualizada[0]["comprador_id"] == esc.comprador["id"]
