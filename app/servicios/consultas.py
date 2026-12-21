"""
Consultas de solo lectura que alimentan las pantallas de listas: bitácora, incidencias de
cantidad, propuestas y avisos. Cada una aplica la visibilidad del rol.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from app.bd import Conexion
from app.errores import AccesoDenegado, NoEncontrado, SolicitudInvalida
from app.servicios.comun import folio, patron_contiene
from app.servicios.preboletas import (
    SELECT_PROPUESTAS,
    filtro_movimientos_de_propuestas,
    filtro_propuestas,
    filtro_visibilidad,
    propuesta_a_dict,
)
from app.usuario import PERMISO_AUTORIZAR, Usuario


# ----------------------------------------------------------------------
# Bitácora
# ----------------------------------------------------------------------
def movimientos(
    con: Conexion,
    usuario: Usuario,
    *,
    preboleta_id: int | None,
    boleta_id: int | None,
    colaborador_id: int | None,
    proveedor_cuenta: str | None,
    tipos: list[str],
    desde: date | None,
    hasta: date | None,
    limite: int,
    desplazamiento: int,
) -> dict[str, Any]:
    """
    Admin ve todo; Basculista, lo de su unidad; Comprador, lo de sus preboletas y lo que él hizo.
    `colaborador_id = 0` filtra lo que hizo el sistema. Las fechas son días de México.
    """
    if desde and hasta and desde > hasta:
        raise SolicitudInvalida("La fecha «Desde» no puede ser posterior a «Hasta».")
    condiciones: list[str] = []
    params: list[Any] = []
    if not usuario.es_admin:
        partes = []
        if usuario.es_basculista:
            partes.append("m.unidad_negocio_id = %s")
            params.append(usuario.unidad_negocio_id)
        if usuario.es_comprador:
            partes.append("p.comprador_id = %s OR m.colaborador_id = %s")
            params += [usuario.colaborador_id, usuario.colaborador_id]
        condiciones.append("(" + " OR ".join(partes) + ")" if partes else "false")
        # Movimientos de propuestas de precio: solo quien puede ver la propuesta (D2).
        de_propuestas, params_propuestas = filtro_movimientos_de_propuestas(usuario)
        condiciones.append(de_propuestas)
        params += params_propuestas
    if preboleta_id is not None:
        condiciones.append("m.preboleta_id = %s")
        params.append(preboleta_id)
    if boleta_id is not None:
        condiciones.append("m.boleta_id = %s")
        params.append(boleta_id)
    if colaborador_id is not None:
        if colaborador_id == 0:
            condiciones.append("m.colaborador_id IS NULL")
        else:
            condiciones.append("m.colaborador_id = %s")
            params.append(colaborador_id)
    if proveedor_cuenta:
        condiciones.append("(p.proveedor_cuenta = %s OR b.proveedor_cuenta = %s)")
        params += [proveedor_cuenta, proveedor_cuenta]
    if tipos:
        condiciones.append("m.tipo = ANY(%s)")
        params.append(tipos)
    if desde:
        condiciones.append("m.ocurrido_at >= (%s::date::timestamp AT TIME ZONE 'America/Mexico_City')")
        params.append(desde)
    if hasta:
        condiciones.append("m.ocurrido_at < ((%s::date + 1)::timestamp AT TIME ZONE 'America/Mexico_City')")
        params.append(hasta)
    where = " AND ".join(condiciones) or "true"
    desde_sql = """
          FROM preboletas.movimientos m
          LEFT JOIN preboletas.preboletas p ON p.id = m.preboleta_id
          LEFT JOIN core.boletas b ON b.id = m.boleta_id
    """
    total = con.execute(f"SELECT count(*) AS n {desde_sql} WHERE {where}", params).fetchone()
    filas = con.execute(
        f"""
        SELECT m.id, m.ocurrido_at, m.unidad_negocio_id, m.tipo, tm.nombre AS tipo_nombre, tm.badge, tm.color,
               m.descripcion, m.preboleta_id, m.recepcion_id, m.boleta_id, b.folio AS boleta_folio,
               m.incidencia_id, m.propuesta_id, m.colaborador_id,
               COALESCE(c.nombre, c.correo, 'Sistema') AS quien
          {desde_sql}
          JOIN preboletas.tipos_movimiento tm ON tm.clave = m.tipo
          LEFT JOIN core.colaboradores c ON c.id = m.colaborador_id
         WHERE {where}
         ORDER BY m.ocurrido_at DESC, m.id DESC
         LIMIT %s OFFSET %s
        """,
        [*params, limite, desplazamiento],
    ).fetchall()
    return {
        "elementos": [
            {**dict(f), "preboleta_folio": folio(f["preboleta_id"]) if f["preboleta_id"] else None} for f in filas
        ],
        "total": int(total["n"]) if total else 0,
    }


# ----------------------------------------------------------------------
# Incidencias de cantidad (y cierres a mano)
# ----------------------------------------------------------------------
TIPOS_INCIDENCIA_CANTIDAD = ("sobre_entrega", "faltante", "cierre_manual")


@dataclass(frozen=True)
class FiltrosIncidencias:
    """
    Todo opcional: sin filtros, la lista de siempre (las 300 más recientes, pendientes primero).
    Las fechas (días de México, por `creado_at`) NO esconden las pendientes: esas se ven siempre (D1).
    """

    estado: str | None = None
    desde: date | None = None
    hasta: date | None = None
    unidad_negocio_id: int | None = None
    comprador_id: int | None = None
    tipos: tuple[str, ...] = ()
    proveedor: str | None = None
    limite: int = 300
    desplazamiento: int = 0


_SELECT_INCIDENCIAS = """
    SELECT i.id, i.tipo, i.estado, i.unidad_negocio_id, u.nombre AS unidad, i.preboleta_id,
           p.proveedor_cuenta, p.proveedor_nombre, p.comprador_id, COALESCE(cc.nombre, cc.correo) AS comprador,
           p.cajas_minimas, p.cajas_maximas, p.cajas_negociadas,
           i.cajas_acumuladas, i.cajas_limite, i.cajas_diferencia, i.boleta_id, b.folio AS boleta_folio,
           i.comentario, i.creado_at, i.resuelto_at, COALESCE(cr.nombre, cr.correo) AS resuelto_por
"""
_DESDE_INCIDENCIAS = """
      FROM preboletas.incidencias i
      JOIN preboletas.preboletas p ON p.id = i.preboleta_id
      JOIN core.unidades_negocio u ON u.id = i.unidad_negocio_id
      JOIN core.colaboradores cc ON cc.id = p.comprador_id
      LEFT JOIN core.colaboradores cr ON cr.id = i.resuelto_por_id
      LEFT JOIN core.boletas b ON b.id = i.boleta_id
"""


def _solo_compradores_y_admin(usuario: Usuario) -> None:
    if not (usuario.es_comprador or usuario.es_admin):
        raise AccesoDenegado("Las incidencias de cantidad las ven los compradores y los Admin.")


def _incidencia_a_dict(usuario: Usuario, f: Any) -> dict[str, Any]:
    return {
        **dict(f),
        "folio": folio(f["preboleta_id"]),
        # Ver el detalle de la preboleta sigue la regla general (solo el dueño, la unidad o Admin).
        "preboleta_visible": usuario.puede_ver_preboleta(f["comprador_id"], f["unidad_negocio_id"]),
        # La resuelve cualquier comprador o Admin; el cierre a mano solo queda registrado.
        "puede_resolver": f["estado"] == "pendiente" and f["tipo"] in ("sobre_entrega", "faltante"),
    }


def incidencias_cantidad(con: Conexion, usuario: Usuario, f: FiltrosIncidencias) -> tuple[list[dict[str, Any]], int]:
    """
    Las resuelve cualquier comprador de cualquier unidad, o un Admin: se listan todas las unidades.
    Devuelve la página pedida y el total que cumple los filtros.
    """
    _solo_compradores_y_admin(usuario)
    if f.desde and f.hasta and f.desde > f.hasta:
        raise SolicitudInvalida("La fecha «Desde» no puede ser posterior a «Hasta».")
    condiciones = ["i.tipo = ANY(%s)"]
    params: list[Any] = [list(f.tipos or TIPOS_INCIDENCIA_CANTIDAD)]
    if f.estado:
        condiciones.append("i.estado = %s")
        params.append(f.estado)
    if f.desde or f.hasta:
        rango = []
        if f.desde:
            rango.append("i.creado_at >= (%s::date::timestamp AT TIME ZONE 'America/Mexico_City')")
            params.append(f.desde)
        if f.hasta:
            rango.append("i.creado_at < ((%s::date + 1)::timestamp AT TIME ZONE 'America/Mexico_City')")
            params.append(f.hasta)
        # D1: las pendientes se ven siempre, sea cual sea su fecha (el globito de la pestaña las cuenta todas).
        condiciones.append(f"(i.estado = 'pendiente' OR ({' AND '.join(rango)}))")
    if f.unidad_negocio_id is not None:
        condiciones.append("i.unidad_negocio_id = %s")
        params.append(f.unidad_negocio_id)
    if f.comprador_id is not None:
        condiciones.append("p.comprador_id = %s")
        params.append(f.comprador_id)
    proveedor = (f.proveedor or "").strip()
    if proveedor:
        condiciones.append("(p.proveedor_nombre ILIKE %s ESCAPE '\\' OR p.proveedor_cuenta ILIKE %s ESCAPE '\\')")
        params += [patron_contiene(proveedor)] * 2
    where = " AND ".join(condiciones)
    total = con.execute(f"SELECT count(*) AS n {_DESDE_INCIDENCIAS} WHERE {where}", params).fetchone()
    filas = con.execute(
        f"""
        {_SELECT_INCIDENCIAS} {_DESDE_INCIDENCIAS}
         WHERE {where}
         ORDER BY (i.estado = 'pendiente') DESC, i.creado_at DESC, i.id DESC
         LIMIT %s OFFSET %s
        """,
        [*params, f.limite, f.desplazamiento],
    ).fetchall()
    return [_incidencia_a_dict(usuario, x) for x in filas], int(total["n"]) if total else 0


def incidencia_cantidad(con: Conexion, usuario: Usuario, incidencia_id: int) -> dict[str, Any]:
    """
    Una incidencia de cantidad (o cierre a mano) para el modal: lo de la lista, quién la originó (el movimiento
    con que nació; vacío = Sistema) y cómo va hoy su preboleta. Las de conciliación no salen aquí (404).
    """
    _solo_compradores_y_admin(usuario)
    fila = con.execute(
        f"""
        {_SELECT_INCIDENCIAS},
               COALESCE(co.nombre, co.correo, 'Sistema') AS creado_por,
               v.cajas_acumuladas AS cajas_acumuladas_actual, v.estado AS estado_preboleta, v.producto_nombre
        {_DESDE_INCIDENCIAS}
          JOIN preboletas.v_preboletas v ON v.id = i.preboleta_id
          LEFT JOIN LATERAL (
                SELECT m.colaborador_id FROM preboletas.movimientos m
                 WHERE m.incidencia_id = i.id AND m.tipo = 'incidencia_' || i.tipo
                 ORDER BY m.ocurrido_at, m.id
                 LIMIT 1
               ) origen ON true
          LEFT JOIN core.colaboradores co ON co.id = origen.colaborador_id
         WHERE i.id = %s AND i.tipo = ANY(%s)
        """,
        (incidencia_id, list(TIPOS_INCIDENCIA_CANTIDAD)),
    ).fetchone()
    if fila is None:
        raise NoEncontrado("La incidencia no existe.")
    return _incidencia_a_dict(usuario, fila)


# ----------------------------------------------------------------------
# Propuestas de precio
# ----------------------------------------------------------------------
def propuestas(
    con: Conexion, usuario: Usuario, estado: str | None, *, limite: int = 300, desplazamiento: int = 0
) -> tuple[list[dict[str, Any]], int]:
    """
    Solo las que el usuario puede ver (D2): Admin, autorizar_precios en la unidad de la propuesta, quien la
    propuso y el comprador dueño de la preboleta. Cada fila dice si quien consulta puede autorizarla.
    Devuelve la página pedida y el total visible.
    """
    filtro, params = filtro_propuestas(usuario)
    if estado:
        filtro += " AND pp.estado = %s"
        params.append(estado)
    total = con.execute(f"SELECT count(*) AS n FROM ({SELECT_PROPUESTAS} WHERE {filtro}) x", params).fetchone()
    filas = con.execute(
        f"""
        SELECT x.*, vr.precio_kg_efectivo AS precio_vigente_carga, vr.tipo_pago_efectivo AS tipo_vigente_carga,
               vp.precio_kg_efectivo AS precio_vigente, vp.tipo_pago_efectivo AS tipo_vigente
          FROM ({SELECT_PROPUESTAS} WHERE {filtro}) x
          JOIN preboletas.v_preboletas vp ON vp.id = x.preboleta_id
          LEFT JOIN preboletas.v_recepciones vr ON vr.recepcion_id = x.recepcion_id
         ORDER BY (x.estado = 'pendiente') DESC, x.propuesto_at DESC, x.id DESC
         LIMIT %s OFFSET %s
        """,
        [*params, limite, desplazamiento],
    ).fetchall()
    resultado = []
    for f in filas:
        d = propuesta_a_dict(f)
        if d["recepcion_id"] is not None:
            d["precio_vigente"], d["tipo_vigente"] = d["precio_vigente_carga"], d["tipo_vigente_carga"]
        d.pop("precio_vigente_carga")
        d.pop("tipo_vigente_carga")
        propia = d["propuesto_por_id"] == usuario.colaborador_id
        d["puede_resolver"] = (
            d["estado"] == "pendiente"
            and usuario.tiene_permiso(PERMISO_AUTORIZAR, d["unidad_negocio_id"])
            and (not propia or usuario.es_admin)
        )
        d["es_propia"] = propia
        d["preboleta_visible"] = usuario.puede_ver_preboleta(d["comprador_id"], d["unidad_negocio_id"])
        resultado.append(d)
    return resultado, int(total["n"]) if total else 0


# ----------------------------------------------------------------------
# Avisos (campana)
# ----------------------------------------------------------------------
_SELECT_AVISOS = """
    SELECT n.id, n.creado_at, n.mensaje, n.leida_at, n.preboleta_id, n.incidencia_id, n.propuesta_id,
           n.destinatario_id, COALESCE(c.nombre, c.correo) AS destinatario,
           i.tipo AS incidencia_tipo,
           COALESCE((
               SELECT json_agg(json_build_object('canal', x.canal, 'estado', x.estado, 'error', x.ultimo_error)
                               ORDER BY x.canal)
                 FROM (
                       -- Los envíos por correo y push nacen en la misma transacción que el aviso de la campana,
                       -- justo después de él: mismo destinatario, mismo instante y mismas referencias. No se
                       -- compara el mensaje: el del push es solo el tipo de aviso y el folio (V8). Por canal, el
                       -- más cercano después de este aviso.
                       SELECT DISTINCT ON (e.canal) e.canal, e.estado, e.ultimo_error
                         FROM preboletas.notificaciones e
                        WHERE e.destinatario_id = n.destinatario_id AND e.creado_at = n.creado_at
                          AND e.canal <> 'app' AND e.id > n.id
                          AND e.preboleta_id IS NOT DISTINCT FROM n.preboleta_id
                          AND e.incidencia_id IS NOT DISTINCT FROM n.incidencia_id
                          AND e.propuesta_id IS NOT DISTINCT FROM n.propuesta_id
                        ORDER BY e.canal, e.id
                      ) x
           ), '[]') AS entregas
      FROM preboletas.notificaciones n
      JOIN core.colaboradores c ON c.id = n.destinatario_id
      LEFT JOIN preboletas.incidencias i ON i.id = n.incidencia_id
"""


def avisos(
    con: Conexion, usuario: Usuario, *, todos: bool, limite: int, desplazamiento: int = 0
) -> tuple[list[dict[str, Any]], int]:
    """Mis avisos de la campana (o, para un Admin, los de todos). Devuelve la página pedida y el total."""
    if todos and not usuario.es_admin:
        raise AccesoDenegado("Solo un Admin ve todos los envíos.")
    where = "n.canal = 'app'" + ("" if todos else " AND n.destinatario_id = %s")
    params: list[Any] = [] if todos else [usuario.colaborador_id]
    total = con.execute(f"SELECT count(*) AS n FROM preboletas.notificaciones n WHERE {where}", params).fetchone()
    filas = con.execute(
        f"{_SELECT_AVISOS} WHERE {where} ORDER BY n.creado_at DESC, n.id DESC LIMIT %s OFFSET %s",
        [*params, limite, desplazamiento],
    ).fetchall()
    lista = [
        {
            **dict(f),
            "folio": folio(f["preboleta_id"]) if f["preboleta_id"] else None,
            "leida": f["leida_at"] is not None,
        }
        for f in filas
    ]
    return lista, int(total["n"]) if total else 0


def avisos_sin_leer(con: Conexion, usuario: Usuario) -> int:
    fila = con.execute(
        "SELECT count(*) AS n FROM preboletas.notificaciones WHERE destinatario_id = %s AND canal = 'app' "
        "AND leida_at IS NULL",
        (usuario.colaborador_id,),
    ).fetchone()
    return int(fila["n"]) if fila else 0


def marcar_leidos(con: Conexion, usuario: Usuario, ids: list[int] | None, hasta_id: int | None = None) -> int:
    """
    Marca como leídos mis avisos: los indicados (`ids`), todos hasta un id (`hasta_id`, el más nuevo que vio la
    persona: incluye los viejos que no cabían en la lista) o, sin ninguno de los dos, todos los míos.
    """
    if ids is not None and hasta_id is not None:
        raise SolicitudInvalida("Manda «ids» o «hasta_id», no los dos.", codigo="validacion")
    filtro = ""
    params: list[Any] = [usuario.colaborador_id]
    if ids is not None:
        filtro = " AND id = ANY(%s)"
        params.append(ids)
    elif hasta_id is not None:
        filtro = " AND id <= %s"
        params.append(hasta_id)
    cursor = con.execute(
        "UPDATE preboletas.notificaciones SET leida_at = now() WHERE destinatario_id = %s AND canal = 'app' "
        f"AND leida_at IS NULL{filtro}",
        params,
    )
    return cursor.rowcount


def registrar_dispositivo(con: Conexion, usuario: Usuario, token: str, plataforma: str, nombre: str | None) -> None:
    """
    Token de Expo de un teléfono. Un token pertenece a una sola persona: si otra lo tenía
    (se cambió de cuenta en el mismo teléfono), pasa a quien lo registra ahora.
    """
    con.execute(
        """
        INSERT INTO preboletas.dispositivos_push (colaborador_id, token, plataforma, nombre_dispositivo)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (token) DO UPDATE
           SET colaborador_id = EXCLUDED.colaborador_id, plataforma = EXCLUDED.plataforma,
               nombre_dispositivo = EXCLUDED.nombre_dispositivo, activo = true, desactivado_at = NULL,
               motivo_baja = NULL, ultimo_uso_at = now()
        """,
        (usuario.colaborador_id, token, plataforma, nombre),
    )


def baja_dispositivo(con: Conexion, usuario: Usuario, token: str) -> None:
    con.execute(
        "UPDATE preboletas.dispositivos_push SET activo = false, desactivado_at = now(), motivo_baja = 'cierre_sesion' "
        "WHERE token = %s AND colaborador_id = %s AND activo",
        (token, usuario.colaborador_id),
    )


# ----------------------------------------------------------------------
# Resumen de pendientes (los números de las pestañas)
# ----------------------------------------------------------------------
def resumen(con: Conexion, usuario: Usuario) -> dict[str, Any]:
    """
    Lo que la persona tiene por resolver (mismas reglas que las listas de cada pantalla) y los kg que
    entraron hoy en las preboletas que puede ver.
    """
    incidencias = 0
    if usuario.es_comprador or usuario.es_admin:
        fila = con.execute(
            "SELECT count(*) AS n FROM preboletas.incidencias WHERE estado = 'pendiente' "
            "AND tipo IN ('sobre_entrega', 'faltante')"
        ).fetchone()
        incidencias = int(fila["n"]) if fila else 0
    conciliaciones = sum(
        int(f["n"])
        for f in con.execute(
            "SELECT tipo, unidad_negocio_id, count(*) AS n FROM preboletas.v_conciliacion GROUP BY 1, 2"
        ).fetchall()
        if usuario.puede_conciliar(f["tipo"], f["unidad_negocio_id"])
    )
    propuestas = sum(
        int(f["n"])
        for f in con.execute(
            "SELECT unidad_negocio_id, propuesto_por_id = %s AS propia, count(*) AS n "
            "FROM preboletas.propuestas_precio WHERE estado = 'pendiente' GROUP BY 1, 2",
            (usuario.colaborador_id,),
        ).fetchall()
        if usuario.tiene_permiso(PERMISO_AUTORIZAR, f["unidad_negocio_id"]) and (not f["propia"] or usuario.es_admin)
    )
    return {
        "incidencias": incidencias,
        "conciliaciones": conciliaciones,
        "propuestas": propuestas,
        "avisos_sin_leer": avisos_sin_leer(con, usuario),
        "kg_recibidos_hoy": kg_recibidos_hoy(con, usuario),
    }


def kg_recibidos_hoy(con: Conexion, usuario: Usuario) -> float:
    """
    Peso neto de las boletas completadas HOY (2da pesada en el día de México) ligadas a cargas no canceladas,
    con la misma visibilidad que la lista de preboletas: Admin todo, Comprador las suyas, Basculista su unidad.
    Cuenta lo que entra hoy de preboletas atrasadas; no cuenta cargas de otros días.
    """
    visible, params = filtro_visibilidad(usuario, "p")
    fila = con.execute(
        "SELECT COALESCE(sum(r.peso_neto), 0) AS kg FROM preboletas.v_recepciones r "
        "JOIN preboletas.preboletas p ON p.id = r.preboleta_id "
        "WHERE NOT r.cancelada AND r.estado_boleta = 'completada' "
        "AND (r.segunda_pesada_at AT TIME ZONE 'America/Mexico_City')::date = core.hoy() "
        f"AND {visible}",
        params,
    ).fetchone()
    return float(fila["kg"]) if fila else 0.0


def precio_del_dia(
    con: Conexion, usuario: Usuario, unidad_negocio_id: int, producto_codigo: str, fecha: date
) -> dict[str, Any]:
    """
    Precio del día y tolerancia de una fruta en una unidad, para capturar una preboleta.
    Lo consultan compradores, Admin y quien captura precios en esa unidad.
    """
    if not (usuario.es_comprador or usuario.es_admin or usuario.tiene_permiso("precios_diarios", unidad_negocio_id)):
        raise AccesoDenegado("Consultan el precio del día los compradores, los Admin y quien captura precios.")
    fila = con.execute(
        """
        SELECT pd.precio_kg, pd.tipo_pago_id, tp.nombre AS tipo_pago, tp.clave AS tipo_pago_clave,
               t.tolerancia_pct
          FROM (SELECT 1) x
          LEFT JOIN preboletas.precios_diarios pd ON pd.unidad_negocio_id = %s AND pd.producto_codigo = %s
               AND pd.fecha = %s
          LEFT JOIN preboletas.tipos_pago tp ON tp.id = pd.tipo_pago_id
          LEFT JOIN preboletas.tolerancias t ON t.unidad_negocio_id = %s AND t.producto_codigo = %s
        """,
        (unidad_negocio_id, producto_codigo, fecha, unidad_negocio_id, producto_codigo),
    ).fetchone()
    assert fila is not None
    return {"unidad_negocio_id": unidad_negocio_id, "producto_codigo": producto_codigo, "fecha": fecha, **dict(fila)}
