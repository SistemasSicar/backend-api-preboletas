"""
Preboletas: la negociación de fruta con un proveedor.

El ESTADO no se guarda: lo calcula la vista v_preboletas (pendiente, en_bascula, en_proceso,
terminado, cancelada), igual que la marca `con_incidencia` de las terminadas. Proveedor y fruta se
validan en Dataverse ANTES de abrir la transacción (la ruta lo hace) y se guardan con su nombre de ese
momento (foto histórica).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from app.bd import Conexion
from app.config import CLAVE_APP, Configuracion
from app.errores import AccesoDenegado, Conflicto, NoEncontrado, SolicitudInvalida
from app.integraciones.dataverse import Fruta, Proveedor
from app.servicios import cantidad, propuestas, recepciones
from app.servicios.comun import (
    Operacion,
    admins,
    cargar_preboleta,
    dinero,
    exigir_no_cancelada,
    folio,
    hoy,
    id_de_folio,
    kilos,
    nombre_colaborador,
    nombre_tipo_pago,
    nombre_unidad,
    patron_contiene,
    precio_txt,
)
from app.usuario import PERMISO_AUTORIZAR, ROL_ADMIN, ROL_COMPRADOR, Usuario


# ----------------------------------------------------------------------
# Visibilidad
# ----------------------------------------------------------------------
def filtro_visibilidad(usuario: Usuario, alias: str = "v") -> tuple[str, list[Any]]:
    """Admin: todas. Comprador: las suyas. Basculista: las de su unidad. Lo demás no existe (404)."""
    if usuario.es_admin:
        return "true", []
    partes: list[str] = []
    params: list[Any] = []
    if usuario.es_comprador:
        partes.append(f"{alias}.comprador_id = %s")
        params.append(usuario.colaborador_id)
    if usuario.es_basculista:
        partes.append(f"{alias}.unidad_negocio_id = %s")
        params.append(usuario.unidad_negocio_id)
    return ("(" + " OR ".join(partes) + ")") if partes else "false", params


def filtro_propuestas(usuario: Usuario, pp: str = "pp", p: str = "p") -> tuple[str, list[Any]]:
    """
    Propuestas de precio que puede ver el usuario (D2), en SQL: la misma regla que Usuario.puede_ver_propuesta.
    `pp` es el alias de propuestas_precio y `p` el de la preboleta (comprador dueño).
    """
    if usuario.es_admin:
        return "true", []
    unidades = sorted(u for permiso, u in usuario.permisos if permiso == PERMISO_AUTORIZAR)
    return (
        f"({pp}.unidad_negocio_id = ANY(%s) OR {pp}.propuesto_por_id = %s OR {p}.comprador_id = %s)",
        [unidades, usuario.colaborador_id, usuario.colaborador_id],
    )


def filtro_movimientos_de_propuestas(usuario: Usuario, m: str = "m") -> tuple[str, list[Any]]:
    """Movimientos de una propuesta (propuesta_precio, _autorizada, _rechazada, _cancelada): los mismos que la ven."""
    if usuario.es_admin:
        return "true", []
    visible, params = filtro_propuestas(usuario, "ppm", "pbm")
    return (
        f"({m}.propuesta_id IS NULL OR EXISTS (SELECT 1 FROM preboletas.propuestas_precio ppm "
        f"JOIN preboletas.preboletas pbm ON pbm.id = ppm.preboleta_id WHERE ppm.id = {m}.propuesta_id AND {visible}))",
        params,
    )


def cargar_visible(con: Conexion, usuario: Usuario, preboleta_id: int, *, bloquear: bool = False) -> dict[str, Any]:
    pb = con.execute(
        "SELECT * FROM preboletas.preboletas WHERE id = %s" + (" FOR UPDATE" if bloquear else ""), (preboleta_id,)
    ).fetchone()
    if pb is None or not usuario.puede_ver_preboleta(pb["comprador_id"], pb["unidad_negocio_id"]):
        raise NoEncontrado("La preboleta no existe.")
    return dict(pb)


# ----------------------------------------------------------------------
# Lista
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Filtros:
    unidad_negocio_id: int | None = None
    comprador_id: int | None = None
    proveedor_cuenta: str | None = None
    desde: date | None = None
    hasta: date | None = None
    estados: tuple[str, ...] = ()
    atrasadas: bool = False
    con_incidencia: bool = False
    limite: int = 100
    folio: str | None = None
    # Nombre o cuenta, «contiene» (proveedor_cuenta es la cuenta exacta).
    proveedor: str | None = None
    producto_codigo: str | None = None
    # A qué fecha aplican `desde` y `hasta`: la programada (fecha_llegada) o el día de México en que se creó.
    tipo_fecha: Literal["llegada", "creacion"] = "llegada"

    @property
    def sin_filtros(self) -> bool:
        """
        Sin filtros = las programadas para hoy más las atrasadas. La unidad no cuenta como filtro, ni
        `tipo_fecha` sin fechas.
        """
        return not (
            self.comprador_id
            or self.proveedor_cuenta
            or self.desde
            or self.hasta
            or self.estados
            or self.atrasadas
            or self.con_incidencia
            or self.folio
            or self.proveedor
            or self.producto_codigo
        )


# Regla única de «atrasada» (alias v = v_preboletas): su fecha de llegada ya pasó y sigue abierta.
# La usan el campo `atrasada` de la lista y del detalle, la lista por omisión y el filtro `atrasadas`.
ATRASADA_SQL = "(v.fecha_llegada < core.hoy() AND v.cerrada_at IS NULL)"

_SELECT_LISTA = f"""
    SELECT v.*, u.nombre AS unidad, COALESCE(c.nombre, c.correo) AS comprador, tc.nombre AS tipo_caja,
           {ATRASADA_SQL} AS atrasada, tpe.clave AS tipo_pago_clave
      FROM preboletas.v_preboletas v
      JOIN core.unidades_negocio u ON u.id = v.unidad_negocio_id
      JOIN core.colaboradores c ON c.id = v.comprador_id
      JOIN preboletas.tipos_caja tc ON tc.id = v.tipo_caja_id
      LEFT JOIN preboletas.tipos_pago tpe ON tpe.id = v.tipo_pago_id_efectivo
"""


# Siempre de la más reciente a la más antigua: primero las de hoy (la recién creada arriba), luego las atrasadas.
_ORDEN_LISTA = "fecha_llegada DESC, id DESC"


def _condiciones(usuario: Usuario, f: Filtros) -> tuple[str, list[Any]]:
    """WHERE (alias v) de lo que el usuario puede ver y cumple los filtros. Lo usan la lista y la exportación."""
    if f.desde and f.hasta and f.desde > f.hasta:
        raise SolicitudInvalida("La fecha «desde» no puede ser posterior a «hasta».")
    visible, params = filtro_visibilidad(usuario)
    condiciones = [visible]
    if f.unidad_negocio_id is not None:
        condiciones.append("v.unidad_negocio_id = %s")
        params.append(f.unidad_negocio_id)
    if f.sin_filtros:
        condiciones.append(f"(v.fecha_llegada = core.hoy() OR {ATRASADA_SQL})")
    else:
        if f.comprador_id is not None:
            condiciones.append("v.comprador_id = %s")
            params.append(f.comprador_id)
        if f.proveedor_cuenta:
            condiciones.append("v.proveedor_cuenta = %s")
            params.append(f.proveedor_cuenta)
        if f.folio:
            preboleta_id = id_de_folio(f.folio)
            if preboleta_id is None:
                raise SolicitudInvalida(f"«{f.folio}» no es un folio. Escribe PB-0012 o 12.")
            condiciones.append("v.id = %s")
            params.append(preboleta_id)
        if f.proveedor:
            condiciones.append("(v.proveedor_nombre ILIKE %s ESCAPE '\\' OR v.proveedor_cuenta ILIKE %s ESCAPE '\\')")
            params += [patron_contiene(f.proveedor)] * 2
        if f.producto_codigo:
            condiciones.append("v.producto_codigo = %s")
            params.append(f.producto_codigo)
        por_creacion = f.tipo_fecha == "creacion"
        if f.desde:
            condiciones.append(
                "v.creado_at >= (%s::date::timestamp AT TIME ZONE 'America/Mexico_City')"
                if por_creacion
                else "v.fecha_llegada >= %s"
            )
            params.append(f.desde)
        if f.hasta:
            condiciones.append(
                "v.creado_at < ((%s::date + 1)::timestamp AT TIME ZONE 'America/Mexico_City')"
                if por_creacion
                else "v.fecha_llegada <= %s"
            )
            params.append(f.hasta)
        if f.estados:
            condiciones.append("v.estado = ANY(%s)")
            params.append(list(f.estados))
        if f.atrasadas:
            condiciones.append(ATRASADA_SQL)
        if f.con_incidencia:
            condiciones.append("v.con_incidencia")
    return " AND ".join(condiciones), params


def listar(con: Conexion, usuario: Usuario, f: Filtros) -> dict[str, Any]:
    where, params = _condiciones(usuario, f)
    # Las atrasadas se cuentan sobre todas las que cumplen los filtros, no solo sobre las que caben en el límite.
    total = con.execute(
        f"SELECT count(*) AS n, count(*) FILTER (WHERE {ATRASADA_SQL}) AS atrasadas "
        f"FROM preboletas.v_preboletas v WHERE {where}",
        params,
    ).fetchone()
    filas = con.execute(
        f"SELECT x.* FROM ({_SELECT_LISTA} WHERE {where}) x ORDER BY {_ORDEN_LISTA} LIMIT %s", [*params, f.limite]
    ).fetchall()
    elementos = [{**dict(r), "folio": folio(r["id"])} for r in filas]
    _contar_propuestas_visibles(con, usuario, elementos)
    return {
        "elementos": elementos,
        "total": int(total["n"]) if total else 0,
        "limite": f.limite,
        "sin_filtros": f.sin_filtros,
        "atrasadas": int(total["atrasadas"]) if total else 0,
    }


# Más filas que esto no se exportan (400): nunca se corta en silencio.
MAX_FILAS_EXPORTAR = 10_000


def ve_totales(usuario: Usuario) -> bool:
    """Totales en dinero de la lista: Admin y Comprador. El basculista ve el precio, no los totales (lote 4, D5)."""
    return usuario.es_admin or usuario.es_comprador


def para_exportar(con: Conexion, usuario: Usuario, f: Filtros) -> list[dict[str, Any]]:
    """
    TODAS las preboletas que cumplen los filtros (sin `limite`), con la visibilidad y el orden de la lista. Las
    fechas *_mx van en hora de México, sin zona. Los totales solo van en las propias (o todas, para un Admin): quien
    es comprador y basculista a la vez no los recibe de las demás de su unidad.
    """
    where, params = _condiciones(usuario, f)
    total = con.execute(f"SELECT count(*) AS n FROM preboletas.v_preboletas v WHERE {where}", params).fetchone()
    n = int(total["n"]) if total else 0
    if n > MAX_FILAS_EXPORTAR:
        raise SolicitudInvalida(
            f"El filtro da {n:,} preboletas y el máximo para exportar es {MAX_FILAS_EXPORTAR:,}. Acota las fechas.",
            codigo="demasiadas_filas",
        )
    filas = con.execute(
        f"""
        SELECT x.*, x.primera_carga_at AT TIME ZONE 'America/Mexico_City' AS primera_carga_mx,
               x.creado_at AT TIME ZONE 'America/Mexico_City' AS creado_mx,
               x.cerrada_at AT TIME ZONE 'America/Mexico_City' AS cerrada_mx
          FROM ({_SELECT_LISTA} WHERE {where}) x
         ORDER BY {_ORDEN_LISTA}
        """,
        params,
    ).fetchall()
    elementos = [{**dict(r), "folio": folio(r["id"])} for r in filas]
    _contar_propuestas_visibles(con, usuario, elementos)
    for e in elementos:
        if not usuario.es_dueno(e["comprador_id"]):
            e["total_estimado"] = e["total_recibido"] = None
    return elementos


def frutas_visibles(con: Conexion, usuario: Usuario) -> list[dict[str, Any]]:
    """Frutas de las preboletas que el usuario puede ver (para el filtro), con su nombre más reciente. Sin Dataverse."""
    visible, params = filtro_visibilidad(usuario, "p")
    filas = con.execute(
        f"""
        SELECT DISTINCT ON (p.producto_codigo) p.producto_codigo AS codigo, p.producto_nombre AS nombre
          FROM preboletas.preboletas p
         WHERE {visible}
         ORDER BY p.producto_codigo, p.id DESC
        """,
        params,
    ).fetchall()
    return [dict(f) for f in filas]


def _contar_propuestas_visibles(con: Conexion, usuario: Usuario, elementos: list[dict[str, Any]]) -> None:
    """`propuestas_pendientes` de v_preboletas cuenta todas; aquí solo las que el usuario puede ver (D2)."""
    if usuario.es_admin or not elementos:
        return
    visible, params = filtro_propuestas(usuario)
    filas = con.execute(
        f"""
        SELECT pp.preboleta_id, count(*) AS n
          FROM preboletas.propuestas_precio pp
          JOIN preboletas.preboletas p ON p.id = pp.preboleta_id
         WHERE pp.preboleta_id = ANY(%s) AND pp.estado = 'pendiente' AND {visible}
         GROUP BY 1
        """,
        [[e["id"] for e in elementos], *params],
    ).fetchall()
    cuenta = {int(f["preboleta_id"]): int(f["n"]) for f in filas}
    for e in elementos:
        e["propuestas_pendientes"] = cuenta.get(int(e["id"]), 0)


# ----------------------------------------------------------------------
# Detalle
# ----------------------------------------------------------------------
def detalle(con: Conexion, cfg: Configuracion, usuario: Usuario, preboleta_id: int) -> dict[str, Any]:
    cargar_visible(con, usuario, preboleta_id)
    pb = con.execute(
        f"""
        SELECT v.*, u.nombre AS unidad, COALESCE(c.nombre, c.correo) AS comprador, tc.nombre AS tipo_caja,
               {ATRASADA_SQL} AS atrasada,
               pd.tipo_pago_id AS tipo_pago_dia_id, tpd.nombre AS tipo_pago_dia,
               COALESCE(cp.nombre, cp.correo) AS creado_por, COALESCE(cc.nombre, cc.correo) AS cerrada_por,
               up.nombre AS proveedor_unidad, tpe.clave AS tipo_pago_clave
          FROM preboletas.v_preboletas v
          JOIN core.unidades_negocio u ON u.id = v.unidad_negocio_id
          JOIN core.colaboradores c ON c.id = v.comprador_id
          JOIN preboletas.tipos_caja tc ON tc.id = v.tipo_caja_id
          LEFT JOIN preboletas.precios_diarios pd ON pd.unidad_negocio_id = v.unidad_negocio_id
               AND pd.producto_codigo = v.producto_codigo AND pd.fecha = v.fecha_llegada
          LEFT JOIN preboletas.tipos_pago tpd ON tpd.id = pd.tipo_pago_id
          LEFT JOIN core.colaboradores cp ON cp.id = v.creado_por_id
          LEFT JOIN core.colaboradores cc ON cc.id = v.cerrada_por_id
          LEFT JOIN core.unidades_negocio up ON up.id = v.proveedor_unidad_id
          LEFT JOIN preboletas.tipos_pago tpe ON tpe.id = v.tipo_pago_id_efectivo
         WHERE v.id = %s
        """,
        (preboleta_id,),
    ).fetchone()
    assert pb is not None
    datos = {**dict(pb), "folio": folio(preboleta_id), "qr_url": cfg.url_qr(str(pb["qr_token"]))}
    # Propuestas de precio y sus movimientos: solo para quien puede verlas (D2).
    prop_visible, prop_params = filtro_propuestas(usuario)
    mov_visible, mov_params = filtro_movimientos_de_propuestas(usuario)

    recepciones = con.execute(
        f"""
        SELECT vr.*, COALESCE(c.nombre, c.correo) AS basculista,
               EXISTS (SELECT 1 FROM preboletas.slots_bascula s WHERE s.recepcion_id = vr.recepcion_id) AS en_bascula,
               EXISTS (SELECT 1 FROM preboletas.propuestas_precio pp
                         JOIN preboletas.preboletas p ON p.id = pp.preboleta_id
                        WHERE pp.recepcion_id = vr.recepcion_id AND pp.estado = 'pendiente'
                          AND {prop_visible}) AS propuesta_pendiente,
               EXISTS (SELECT 1 FROM preboletas.incidencias i
                        WHERE i.recepcion_id = vr.recepcion_id AND i.estado = 'pendiente'
                          AND i.tipo IN ('proveedor_distinto', 'cambio_proveedor')) AS por_conciliar
          FROM preboletas.v_recepciones vr
          JOIN core.colaboradores c ON c.id = vr.basculista_id
         WHERE vr.preboleta_id = %s
         ORDER BY vr.ingreso_at, vr.recepcion_id
        """,
        [*prop_params, preboleta_id],
    ).fetchall()
    incidencias = con.execute(
        """
        SELECT i.id, i.tipo, i.estado, i.recepcion_id, i.boleta_id, b.folio AS boleta_folio,
               i.cajas_acumuladas, i.cajas_limite, i.cajas_diferencia, i.proveedor_esperado, i.proveedor_boleta,
               i.comentario, i.creado_at, i.resuelto_at, COALESCE(c.nombre, c.correo) AS resuelto_por
          FROM preboletas.incidencias i
          LEFT JOIN core.boletas b ON b.id = i.boleta_id
          LEFT JOIN core.colaboradores c ON c.id = i.resuelto_por_id
         WHERE i.preboleta_id = %s
         ORDER BY i.creado_at DESC, i.id DESC
        """,
        (preboleta_id,),
    ).fetchall()
    props = con.execute(
        _SELECT_PROPUESTAS
        + f" WHERE pp.preboleta_id = %s AND {prop_visible} ORDER BY pp.propuesto_at DESC, pp.id DESC",
        [preboleta_id, *prop_params],
    ).fetchall()
    datos["propuestas_pendientes"] = sum(1 for p in props if p["estado"] == "pendiente")
    movs = con.execute(
        f"""
        SELECT m.id, m.ocurrido_at, m.tipo, tm.nombre AS tipo_nombre, tm.badge, tm.color, m.descripcion,
               m.colaborador_id, COALESCE(c.nombre, c.correo, 'Sistema') AS quien, b.folio AS boleta_folio
          FROM preboletas.movimientos m
          JOIN preboletas.tipos_movimiento tm ON tm.clave = m.tipo
          LEFT JOIN core.colaboradores c ON c.id = m.colaborador_id
          LEFT JOIN core.boletas b ON b.id = m.boleta_id
         WHERE m.preboleta_id = %s AND {mov_visible}
         ORDER BY m.ocurrido_at DESC, m.id DESC
         LIMIT 30
        """,
        [preboleta_id, *mov_params],
    ).fetchall()
    slot = con.execute(
        """
        SELECT s.recepcion_id, r.preboleta_id, p.comprador_id
          FROM preboletas.slots_bascula s
          LEFT JOIN preboletas.recepciones r ON r.id = s.recepcion_id
          LEFT JOIN preboletas.preboletas p ON p.id = r.preboleta_id
         WHERE s.unidad_negocio_id = %s
        """,
        (pb["unidad_negocio_id"],),
    ).fetchone()
    ocupada = bool(slot and slot["recepcion_id"])
    otra_visible = bool(
        ocupada and slot is not None and usuario.puede_ver_preboleta(slot["comprador_id"], pb["unidad_negocio_id"])
    )
    abierta = pb["cerrada_at"] is None
    cancelada = pb["estado"] == "cancelada"
    dueno = usuario.es_dueno(pb["comprador_id"])
    con_boletas = pb["cargas"] > pb["cargas_sin_boleta"]  # Las cargas canceladas no cuentan en ninguna.
    opera = usuario.puede_operar_bascula(pb["unidad_negocio_id"])
    for r in recepciones:
        # Las mismas reglas de recepciones.cancelar_entrada.
        suelta = r["boleta_id"] is None and not r["cancelada"] and not r["por_conciliar"] and abierta
        r["puede_cancelar"] = opera if r["en_bascula"] else (usuario.es_admin and suelta)
    # Solo a quien podría cancelarla: a los demás no se les dice nada.
    podria_cancelar = dueno and abierta
    impedimento = impedimento_cancelar(con, usuario, preboleta_id) if podria_cancelar else None
    return {
        "preboleta": datos,
        "recepciones": [dict(r) for r in recepciones],
        "incidencias": [dict(i) for i in incidencias],
        "propuestas": [_propuesta(p) for p in props],
        "movimientos": [dict(m) for m in movs],
        "bascula": {
            "ocupada": ocupada,
            "recepcion_id": slot["recepcion_id"] if otra_visible and slot else None,
            "preboleta_id": slot["preboleta_id"] if otra_visible and slot else None,
            "folio": folio(slot["preboleta_id"]) if otra_visible and slot and slot["preboleta_id"] else None,
            "es_esta_preboleta": bool(ocupada and slot and slot["preboleta_id"] == preboleta_id),
        },
        "acciones": {
            "proponer_precio": dueno and abierta,
            "proponer_precio_carga": dueno and not cancelada,
            "multiples_cargas": dueno and abierta,
            "cerrar_a_mano": dueno and abierta and con_boletas,
            "cancelar": podria_cancelar and impedimento is None,
            "cambiar_comprador": usuario.es_admin and not cancelada,
            "operar_bascula": opera and not cancelada,
            "editar": dueno and pb["estado"] == "pendiente",
        },
        "impedimento_cancelar": {"codigo": impedimento.codigo, "mensaje": impedimento.mensaje} if impedimento else None,
    }


_SELECT_PROPUESTAS = """
    SELECT pp.*, COALESCE(cp.nombre, cp.correo) AS propuesto_por, COALESCE(cr.nombre, cr.correo) AS resuelto_por,
           tpp.nombre AS tipo_pago_propuesto, tpd.nombre AS tipo_pago_dia, tpa.nombre AS tipo_pago_actual,
           tpd.clave AS tipo_pago_dia_clave, b.folio AS boleta_folio,
           p.proveedor_nombre, p.comprador_id, u.nombre AS unidad
      FROM preboletas.propuestas_precio pp
      JOIN preboletas.preboletas p ON p.id = pp.preboleta_id
      JOIN core.unidades_negocio u ON u.id = pp.unidad_negocio_id
      JOIN core.colaboradores cp ON cp.id = pp.propuesto_por_id
      LEFT JOIN core.colaboradores cr ON cr.id = pp.resuelto_por_id
      LEFT JOIN preboletas.tipos_pago tpp ON tpp.id = pp.tipo_pago_propuesto_id
      LEFT JOIN preboletas.tipos_pago tpd ON tpd.id = pp.tipo_pago_dia_id
      LEFT JOIN preboletas.tipos_pago tpa ON tpa.id = pp.tipo_pago_actual_id
      LEFT JOIN preboletas.recepciones r ON r.id = pp.recepcion_id
      LEFT JOIN core.boletas b ON b.id = r.boleta_id
"""
SELECT_PROPUESTAS = _SELECT_PROPUESTAS


def _propuesta(p: Any) -> dict[str, Any]:
    d = dict(p)
    d["folio"] = folio(d["preboleta_id"])
    # En Precio Pactado el precio del día es el tope: superarlo se marca (no se bloquea).
    d["supera_tope"] = bool(
        d["tipo_pago_dia_clave"] == "pactado"
        and d["precio_propuesto_kg"] is not None
        and d["precio_dia_kg"] is not None
        and d["precio_propuesto_kg"] > d["precio_dia_kg"]
    )
    return d


propuesta_a_dict = _propuesta


# ----------------------------------------------------------------------
# Alta y cambios
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class DatosNueva:
    unidad_negocio_id: int
    tipo_caja_id: int
    tipo_negociacion: str  # kilos | cajas
    cantidad: Decimal
    fecha_llegada: date | None
    comprador_id: int | None
    multiples_cargas: bool
    precio_kg: Decimal | None
    tipo_pago_id: int | None
    motivo: str | None


def validar_comprador_asignable(con: Conexion, usuario: Usuario, colaborador_id: int) -> None:
    """
    A quién puede asignar un Admin una preboleta (al crearla o al cambiar el comprador):
      * a sí mismo (el Admin puede ser comprador de su propia preboleta);
      * a otra persona solo si tiene el rol Comprador en Preboletas y NO el rol Admin, aunque tenga los dos.
    """
    if colaborador_id == usuario.colaborador_id:
        return
    fila = con.execute(
        """
        SELECT COALESCE(array_agg(ca.rol), '{}') AS roles
          FROM core.colaborador_acceso ca JOIN core.apps a ON a.id = ca.app_id AND a.clave = %s
         WHERE ca.colaborador_id = %s
        """,
        (CLAVE_APP, colaborador_id),
    ).fetchone()
    roles = set(fila["roles"]) if fila else set()
    if ROL_ADMIN in roles:
        raise SolicitudInvalida(
            "Un Admin no puede asignar la preboleta a otro Admin. Elige un comprador.", codigo="comprador_es_admin"
        )
    if ROL_COMPRADOR not in roles:
        raise SolicitudInvalida("Elige un comprador.", codigo="comprador_no_valido")


def calcular_cajas(tipo_negociacion: str, cantidad: Decimal, kg_por_caja: Decimal) -> int:
    """
    Cajas negociadas, o equivalentes si fue en kilos: ROUND(kg / kg_por_caja), redondeando
    las mitades hacia arriba igual que round() de PostgreSQL (la base lo revisa con un CHECK).
    """
    if tipo_negociacion == "kilos":
        return int((cantidad / kg_por_caja).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return int(cantidad)


def cajas_validas(tipo_negociacion: str, cantidad: Decimal, kg_por_caja: Decimal) -> int:
    """Valida la cantidad (mayor a 0; entera si son cajas) y devuelve las cajas negociadas o equivalentes."""
    if cantidad <= 0:
        raise SolicitudInvalida("Captura una cantidad mayor a 0.")
    if tipo_negociacion == "cajas" and cantidad != cantidad.to_integral_value():
        raise SolicitudInvalida("Las cajas se capturan en número entero.")
    cajas = calcular_cajas(tipo_negociacion, cantidad, kg_por_caja)
    if cajas <= 0:
        raise SolicitudInvalida("La cantidad no alcanza ni una caja.")
    return cajas


def caja_permitida(
    con: Conexion, tipo_caja_id: int, producto_codigo: str, producto_nombre: str, unidad_negocio_id: int
) -> dict[str, Any]:
    """
    La caja debe existir, estar activa y estar permitida para la fruta (tipos_caja_productos) y para la
    unidad (tipos_caja_unidades). Se revisa al crear y, al editar, solo si cambia la caja: las preboletas
    ya creadas conservan su caja aunque después se quite la fruta o la unidad.
    """
    caja = con.execute(
        """
        SELECT tc.id, tc.nombre, tc.kg_por_caja, tc.activo,
               EXISTS (SELECT 1 FROM preboletas.tipos_caja_productos x
                        WHERE x.tipo_caja_id = tc.id AND x.producto_codigo = %(fruta)s) AS para_fruta,
               EXISTS (SELECT 1 FROM preboletas.tipos_caja_unidades x
                        WHERE x.tipo_caja_id = tc.id AND x.unidad_negocio_id = %(unidad)s) AS para_unidad,
               (SELECT nombre FROM core.unidades_negocio WHERE id = %(unidad)s) AS unidad
          FROM preboletas.tipos_caja tc
         WHERE tc.id = %(caja)s
        """,
        {"fruta": producto_codigo, "unidad": unidad_negocio_id, "caja": tipo_caja_id},
    ).fetchone()
    if caja is None or not caja["activo"]:
        raise SolicitudInvalida("Elige una caja activa.")
    nombre = str(caja["nombre"]).lower()
    if not caja["para_fruta"]:
        raise SolicitudInvalida(f"La {nombre} no está permitida para {producto_nombre}.", codigo="caja_no_permitida")
    if not caja["para_unidad"]:
        raise SolicitudInvalida(f"La {nombre} no está permitida en {caja['unidad']}.", codigo="caja_no_permitida")
    return dict(caja)


def tolerancia_vigente(con: Conexion, unidad_negocio_id: int, producto_codigo: str, producto_nombre: str) -> Decimal:
    """Tolerancia global de la fruta en la unidad. Sin ella no se crea la preboleta ni se le pone esa fruta."""
    fila = con.execute(
        "SELECT tolerancia_pct FROM preboletas.tolerancias WHERE unidad_negocio_id = %s AND producto_codigo = %s",
        (unidad_negocio_id, producto_codigo),
    ).fetchone()
    if fila is None:
        raise SolicitudInvalida(
            f"No hay tolerancia global de {producto_nombre} en {nombre_unidad(con, unidad_negocio_id)}. "
            "Pídela al Admin.",
            codigo="sin_tolerancia",
        )
    return Decimal(fila["tolerancia_pct"])


def validar_fecha_llegada(con: Conexion, usuario: Usuario, fecha: date | None) -> None:
    """Comprador: hoy o después (hora de México). Admin: cualquier fecha, también pasadas. Vacía = hoy."""
    if fecha is not None and not usuario.es_admin and fecha < hoy(con):
        raise SolicitudInvalida("Solo un Admin puede usar una fecha pasada.", codigo="fecha_pasada")


def crear(op: Operacion, usuario: Usuario, d: DatosNueva, proveedor: Proveedor, fruta: Fruta) -> tuple[int, int | None]:
    """Devuelve (id de la preboleta, id de la propuesta de precio si se creó)."""
    con = op.con
    if not (usuario.es_comprador or usuario.es_admin):
        raise AccesoDenegado("Solo compradores y Admin crean preboletas.")
    validar_fecha_llegada(con, usuario, d.fecha_llegada)
    if con.execute("SELECT 1 FROM core.unidades_negocio WHERE id = %s", (d.unidad_negocio_id,)).fetchone() is None:
        raise SolicitudInvalida("Elige la unidad.")
    caja = caja_permitida(con, d.tipo_caja_id, fruta.codigo, fruta.nombre, d.unidad_negocio_id)
    tolerancia = tolerancia_vigente(con, d.unidad_negocio_id, fruta.codigo, fruta.nombre)
    cajas = cajas_validas(d.tipo_negociacion, d.cantidad, caja["kg_por_caja"])

    comprador = usuario.colaborador_id
    if d.comprador_id is not None and d.comprador_id != usuario.colaborador_id:
        if not usuario.es_admin:
            raise AccesoDenegado("Solo un Admin crea preboletas para otro comprador.")
        validar_comprador_asignable(con, usuario, d.comprador_id)
        comprador = d.comprador_id
    # El sitio que trae el proveedor en D365 solo se guarda si es una unidad conocida.
    sitio = proveedor.sitio
    if (
        sitio is not None
        and con.execute("SELECT 1 FROM core.unidades_negocio WHERE id = %s", (sitio,)).fetchone() is None
    ):
        sitio = None

    fila = con.execute(
        """
        INSERT INTO preboletas.preboletas
            (unidad_negocio_id, proveedor_cuenta, proveedor_nombre, proveedor_unidad_id, comprador_id, creado_por_id,
             fecha_llegada, tipo_negociacion, tipo_caja_id, kg_por_caja, kg_negociados, cajas_negociadas,
             tolerancia_pct, multiples_cargas, producto_codigo, producto_nombre)
        VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, core.hoy()), %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            d.unidad_negocio_id,
            proveedor.cuenta,
            proveedor.nombre,
            sitio,
            comprador,
            usuario.colaborador_id,
            d.fecha_llegada,
            d.tipo_negociacion,
            caja["id"],
            caja["kg_por_caja"],
            d.cantidad if d.tipo_negociacion == "kilos" else None,
            cajas,
            tolerancia,
            d.multiples_cargas,
            fruta.codigo,
            fruta.nombre,
        ),
    ).fetchone()
    assert fila is not None
    pb = dict(fila)
    f = folio(pb["id"])
    op.mov(
        "preboleta_creada",
        pb["unidad_negocio_id"],
        f"{f} para {proveedor.nombre}: {cajas} cajas ({pb['cajas_minimas']}–{pb['cajas_maximas']}), "
        f"tolerancia {pb['tolerancia_pct']:g}%",
        preboleta_id=pb["id"],
    )
    if sitio is not None and sitio != pb["unidad_negocio_id"]:
        op.mov(
            "unidad_preboleta",
            pb["unidad_negocio_id"],
            f"{f}: el proveedor trae {nombre_unidad(con, sitio)} en D365 y se eligió "
            f"{nombre_unidad(con, pb['unidad_negocio_id'])}",
            preboleta_id=pb["id"],
        )
    cantidad.evento_preboleta(op, pb, estado="pendiente")
    prop = propuestas.precio_al_crear(op, usuario, pb, d.precio_kg, d.tipo_pago_id, d.motivo)
    return int(pb["id"]), prop


# ----------------------------------------------------------------------
# Editar (solo pendiente: sin cargas activas y sin camión en báscula)
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class DatosEdicion:
    """Todo opcional: vacío = no cambia."""

    tipo_negociacion: str | None = None  # kilos | cajas
    cantidad: Decimal | None = None
    tipo_caja_id: int | None = None
    fecha_llegada: date | None = None
    # Ya validada en Dataverse, y solo si es distinta a la de la preboleta (ver cambia_fruta).
    fruta: Fruta | None = None

    @property
    def vacia(self) -> bool:
        return (
            self.tipo_negociacion is None
            and self.cantidad is None
            and self.tipo_caja_id is None
            and self.fecha_llegada is None
            and self.fruta is None
        )


# Estado de v_preboletas → (código 409, mensaje). Solo "pendiente" se puede editar.
_NO_EDITABLE = {
    "en_bascula": ("preboleta_en_bascula", "La preboleta tiene un camión en báscula: ya no se puede editar."),
    "en_proceso": ("preboleta_con_cargas", "La preboleta ya tiene cargas: ya no se puede editar."),
    "terminado": ("preboleta_cerrada", "La preboleta está cerrada: ya no se puede editar."),
    "cancelada": ("preboleta_cancelada", "La preboleta está cancelada: ya no se puede editar."),
}


def _cantidad_txt(tipo_negociacion: str, kg: Decimal | None, cajas: int) -> str:
    return kilos(kg) if tipo_negociacion == "kilos" else f"{cajas:,} cajas"


def _kg(valor: Decimal) -> str:
    """18.00 → 18; 18.50 → 18.5."""
    return f"{Decimal(valor).normalize():f}"


def _precio_txt(con: Conexion, precio: Decimal | None, tipo: int | None) -> str:
    if precio is None and tipo is None:
        return "sin precio"
    return f"{nombre_tipo_pago(con, tipo)} {precio_txt(con, precio, tipo)}"


def _precio_quitado(con: Conexion, pb: dict[str, Any]) -> str:
    """Lo propio de la preboleta que se quita al cambiar la fruta, para la bitácora. Vacío = seguía al día."""
    partes = []
    if pb["precio_pactado_kg"] is not None:
        partes.append(f"el precio autorizado {dinero(pb['precio_pactado_kg'])}/kg")
    if pb["tipo_pago_id"] is not None:
        partes.append(f"el tipo de pago autorizado ({nombre_tipo_pago(con, pb['tipo_pago_id'])})")
    if not partes:
        return ""
    return f"; se quita{'n' if len(partes) > 1 else ''} {' y '.join(partes)} y sigue el del día"


def _vigente(con: Conexion, preboleta_id: int) -> dict[str, Any]:
    fila = con.execute(
        "SELECT estado, precio_kg_efectivo, tipo_pago_id_efectivo FROM preboletas.v_preboletas WHERE id = %s",
        (preboleta_id,),
    ).fetchone()
    assert fila is not None
    return dict(fila)


def _editable_por(con: Conexion, usuario: Usuario, preboleta_id: int) -> dict[str, Any]:
    """La preboleta, si el usuario la ve (404) y puede editarla: su comprador o un Admin (403)."""
    pb = cargar_visible(con, usuario, preboleta_id)
    if not usuario.es_dueno(pb["comprador_id"]):
        raise AccesoDenegado("Solo su comprador o un Admin editan la preboleta.", codigo="sin_permiso")
    return pb


def cambia_fruta(con: Conexion, usuario: Usuario, preboleta_id: int, producto_codigo: str) -> bool:
    """
    Si la edición pide OTRA fruta. La ruta lo revisa antes de ir a Dataverse: así no se consulta por alguien sin
    permiso, y editar lo demás funciona aunque Dataverse no responda.
    """
    return bool(_editable_por(con, usuario, preboleta_id)["producto_codigo"] != producto_codigo)


def _motivo_precio(cambia_fruta: bool, cambia_fecha: bool) -> str:
    if cambia_fruta and cambia_fecha:
        return "de fruta y de fecha"
    return "de fruta" if cambia_fruta else "de fecha"


def editar(op: Operacion, usuario: Usuario, preboleta_id: int, d: DatosEdicion) -> None:
    """
    Cambia cantidad y tipo de negociación, caja, fecha de llegada y fruta de una preboleta PENDIENTE.
    Mínimo y máximo los recalcula la base con la tolerancia de la propia preboleta. El precio no se
    copia: v_preboletas lo toma del día de la fecha de llegada y la fruta si la preboleta no tiene precio
    propio, así que solo se registra el movimiento si cambió el precio o el tipo vigentes.

    Otra fruta = otra negociación: toma la tolerancia vigente de esa fruta, la caja (cambie o no) debe estar
    permitida para ella, se quitan el precio y el tipo de pago propios y se cancela la propuesta pendiente.
    """
    con = op.con
    actual = _editable_por(con, usuario, preboleta_id)
    if d.vacia:
        raise SolicitudInvalida("Indica qué quieres cambiar.")
    # Orden de candados en todo el sistema: báscula → carga → preboleta. Con la báscula tomada no
    # puede entrar un camión de esta preboleta mientras se revisa su estado.
    recepciones.bloquear_slot(con, actual["unidad_negocio_id"])
    pb = cargar_preboleta(con, preboleta_id, bloquear=True)
    antes = _vigente(con, preboleta_id)
    if antes["estado"] in _NO_EDITABLE:
        codigo, mensaje = _NO_EDITABLE[antes["estado"]]
        raise Conflicto(mensaje, codigo=codigo)

    tipo_neg = d.tipo_negociacion or str(pb["tipo_negociacion"])
    if tipo_neg != pb["tipo_negociacion"] and d.cantidad is None:
        raise SolicitudInvalida("Al cambiar entre kilos y cajas, captura también la cantidad.")
    u = int(pb["unidad_negocio_id"])
    otra_fruta = d.fruta is not None and d.fruta.codigo != pb["producto_codigo"]
    fruta = d.fruta if d.fruta is not None and otra_fruta else Fruta(pb["producto_codigo"], pb["producto_nombre"])
    tolerancia = tolerancia_vigente(con, u, fruta.codigo, fruta.nombre) if otra_fruta else pb["tolerancia_pct"]
    caja_id, kg_por_caja, caja_nombre = int(pb["tipo_caja_id"]), Decimal(pb["kg_por_caja"]), None
    if d.tipo_caja_id is not None and d.tipo_caja_id != caja_id:
        caja = caja_permitida(con, d.tipo_caja_id, fruta.codigo, fruta.nombre, u)
        caja_id, kg_por_caja, caja_nombre = int(caja["id"]), Decimal(caja["kg_por_caja"]), str(caja["nombre"])
    elif otra_fruta:
        # La misma caja debe servir para la nueva fruta. Conserva sus kg por caja (foto de la preboleta).
        caja_permitida(con, caja_id, fruta.codigo, fruta.nombre, u)
    if d.cantidad is not None:
        valor = d.cantidad
    elif tipo_neg == "kilos":
        valor = Decimal(pb["kg_negociados"])
    else:
        valor = Decimal(pb["cajas_negociadas"])
    cajas = cajas_validas(tipo_neg, valor, kg_por_caja)
    kg = valor if tipo_neg == "kilos" else None
    fecha: date = d.fecha_llegada or pb["fecha_llegada"]
    if fecha != pb["fecha_llegada"]:
        validar_fecha_llegada(con, usuario, fecha)

    cambia_tipo = tipo_neg != pb["tipo_negociacion"]
    if tipo_neg == "kilos":
        cambia_cantidad = cambia_tipo or kg != pb["kg_negociados"]
    else:
        cambia_cantidad = cambia_tipo or cajas != pb["cajas_negociadas"]
    cambia_caja = caja_id != pb["tipo_caja_id"]
    cambia_fecha = fecha != pb["fecha_llegada"]
    if not (cambia_cantidad or cambia_caja or cambia_fecha or otra_fruta):
        return

    if otra_fruta:
        # La propuesta era para la otra fruta. Va antes del UPDATE: si alguien la está resolviendo, 409 y nada cambia.
        propuestas.cancelar_pendientes(op, pb, f"cambió la fruta a {fruta.nombre}")
    fila = con.execute(
        """
        UPDATE preboletas.preboletas
           SET tipo_negociacion = %s, kg_negociados = %s, cajas_negociadas = %s,
               tipo_caja_id = %s, kg_por_caja = %s, fecha_llegada = %s,
               producto_codigo = %s, producto_nombre = %s, producto_id = %s, tolerancia_pct = %s,
               precio_pactado_kg = %s, tipo_pago_id = %s
         WHERE id = %s
        RETURNING *
        """,
        (
            tipo_neg,
            kg,
            cajas,
            caja_id,
            kg_por_caja,
            fecha,
            fruta.codigo,
            fruta.nombre,
            None if otra_fruta else pb["producto_id"],
            tolerancia,
            None if otra_fruta else pb["precio_pactado_kg"],
            None if otra_fruta else pb["tipo_pago_id"],
            pb["id"],
        ),
    ).fetchone()
    assert fila is not None
    nueva = dict(fila)
    despues = _vigente(con, preboleta_id)

    f = folio(pb["id"])
    rango = ""
    if any(nueva[c] != pb[c] for c in ("cajas_negociadas", "cajas_minimas", "cajas_maximas")):
        rango = (
            f"; cajas {pb['cajas_negociadas']:,} ({pb['cajas_minimas']:,}–{pb['cajas_maximas']:,}) → "
            f"{nueva['cajas_negociadas']:,} ({nueva['cajas_minimas']:,}–{nueva['cajas_maximas']:,})"
        )

    def foto(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "tipo_negociacion": p["tipo_negociacion"],
            "kg_negociados": p["kg_negociados"],
            "cajas_negociadas": p["cajas_negociadas"],
            "cajas_minimas": p["cajas_minimas"],
            "cajas_maximas": p["cajas_maximas"],
        }

    if otra_fruta:
        tol = ""
        if nueva["tolerancia_pct"] != pb["tolerancia_pct"]:
            tol = f"; tolerancia {_kg(pb['tolerancia_pct'])}% → {_kg(nueva['tolerancia_pct'])}%"
        op.mov(
            "fruta_preboleta",
            u,
            f"{f}: fruta {pb['producto_nombre']} → {fruta.nombre}{tol}{rango}{_precio_quitado(con, pb)}",
            preboleta_id=pb["id"],
            datos={
                k: {
                    "producto_codigo": p["producto_codigo"],
                    "producto_nombre": p["producto_nombre"],
                    "tolerancia_pct": p["tolerancia_pct"],
                    "precio_pactado_kg": p["precio_pactado_kg"],
                    "tipo_pago_id": p["tipo_pago_id"],
                    **foto(p),
                }
                for k, p in (("antes", pb), ("despues", nueva))
            },
        )
    if cambia_tipo:
        op.mov(
            "tipo_negociacion",
            u,
            f"{f}: negociación en {pb['tipo_negociacion']} → en {tipo_neg}",
            preboleta_id=pb["id"],
            datos={"antes": pb["tipo_negociacion"], "despues": tipo_neg},
        )
    if cambia_cantidad:
        op.mov(
            "cantidad_preboleta",
            u,
            f"{f}: cantidad {_cantidad_txt(pb['tipo_negociacion'], pb['kg_negociados'], pb['cajas_negociadas'])} → "
            f"{_cantidad_txt(tipo_neg, kg, cajas)}{rango}",
            preboleta_id=pb["id"],
            datos={"antes": foto(pb), "despues": foto(nueva)},
        )
    if cambia_caja:
        previa = con.execute("SELECT nombre FROM preboletas.tipos_caja WHERE id = %s", (pb["tipo_caja_id"],)).fetchone()
        previa_nombre = str(previa["nombre"]) if previa else f"#{pb['tipo_caja_id']}"
        op.mov(
            "caja_preboleta",
            u,
            f"{f}: caja {previa_nombre} ({_kg(pb['kg_por_caja'])} kg) → {caja_nombre} ({_kg(kg_por_caja)} kg){rango}",
            preboleta_id=pb["id"],
            datos={
                "antes": {"tipo_caja_id": pb["tipo_caja_id"], "kg_por_caja": pb["kg_por_caja"], **foto(pb)},
                "despues": {"tipo_caja_id": caja_id, "kg_por_caja": kg_por_caja, **foto(nueva)},
            },
        )
    if cambia_fecha:
        op.mov(
            "fecha_preboleta",
            u,
            f"{f}: fecha de llegada {pb['fecha_llegada'].isoformat()} → {fecha.isoformat()}",
            preboleta_id=pb["id"],
            datos={"antes": pb["fecha_llegada"], "despues": fecha},
        )
    p0, t0 = antes["precio_kg_efectivo"], antes["tipo_pago_id_efectivo"]
    p1, t1 = despues["precio_kg_efectivo"], despues["tipo_pago_id_efectivo"]
    if (p0, t0) != (p1, t1):  # Solo puede cambiar por otra fecha o por otra fruta.
        pendiente = " (tomará el precio del día cuando se capture)" if p1 is None and t1 is None else ""
        op.mov(
            "precio_preboleta",
            u,
            f"{f}: precio vigente {_precio_txt(con, p0, t0)} → {_precio_txt(con, p1, t1)} "
            f"por el cambio {_motivo_precio(otra_fruta, cambia_fecha)}{pendiente}",
            preboleta_id=pb["id"],
            datos={
                "antes": {"precio_kg": p0, "tipo_pago_id": t0},
                "despues": {"precio_kg": p1, "tipo_pago_id": t1},
            },
        )
    cantidad.evento_preboleta(op, nueva)


# ----------------------------------------------------------------------
# Cancelar (sin ninguna carga vigente)
# ----------------------------------------------------------------------
def impedimento_cancelar(con: Conexion, usuario: Usuario, preboleta_id: int) -> Conflicto | None:
    """
    Qué carga vigente impide cancelar una preboleta abierta (None = se puede). `cancelar` lanza este mismo error y
    el detalle lo muestra desde antes, así el motivo que se ve y el rechazo nunca dicen cosas distintas. El usuario
    solo cambia el texto de la carga suelta: un Admin la puede cancelar él mismo.
    """
    cargas = con.execute(
        """
        SELECT count(*) AS vigentes, count(r.boleta_id) AS con_boleta, count(s.recepcion_id) AS en_bascula
          FROM preboletas.recepciones r
          LEFT JOIN preboletas.slots_bascula s ON s.recepcion_id = r.id
         WHERE r.preboleta_id = %s AND r.cancelada_at IS NULL
        """,
        (preboleta_id,),
    ).fetchone()
    assert cargas is not None
    if cargas["en_bascula"]:
        return Conflicto(
            "Hay un camión de esta preboleta en báscula. Cancela primero la entrada.", codigo="preboleta_en_bascula"
        )
    if cargas["con_boleta"]:
        return Conflicto("Ya tiene boletas ligadas. Ciérrala a mano.", codigo="preboleta_con_boletas")
    if not cargas["vigentes"]:
        return None
    if recepciones.por_conciliar(con, preboleta_id):
        return Conflicto(
            "Su carga está por conciliar. Resuelve primero la conciliación.", codigo="conciliacion_pendiente"
        )
    return Conflicto(
        "Tiene una carga sin boleta: cancélala primero en la lista de cargas."
        if usuario.es_admin
        else "Tiene una carga sin boleta. Pide a un Admin que la revise y la cancele.",
        codigo="carga_sin_boleta",
    )


def cancelar(op: Operacion, usuario: Usuario, preboleta_id: int, motivo: str) -> None:
    """
    La preboleta ya no se va a usar. Queda cerrada como 'cancelada', con su motivo: no se reabre ni se modifica
    y su QR ya no entra a báscula. Solo sin cargas vigentes (las canceladas no cuentan); nunca cancela una carga.
    La entrada a báscula también toma la preboleta: si llega un camión a la vez, uno espera al otro.
    """
    con = op.con
    pb = cargar_visible(con, usuario, preboleta_id, bloquear=True)
    if not usuario.es_dueno(pb["comprador_id"]):
        raise AccesoDenegado("Solo su comprador o un Admin cancelan la preboleta.", codigo="sin_permiso")
    if pb["resultado_cierre"] == "cancelada":
        raise Conflicto("La preboleta ya está cancelada.", codigo="preboleta_cancelada")
    if pb["cerrada_at"] is not None:
        raise Conflicto("La preboleta ya está cerrada: no se puede cancelar.", codigo="preboleta_cerrada")
    impedimento = impedimento_cancelar(con, usuario, pb["id"])
    if impedimento is not None:
        raise impedimento
    motivo = motivo.strip()
    if not motivo:
        raise SolicitudInvalida("El motivo es obligatorio.")

    cantidad.cancelar_incidencias(
        op,
        "preboleta_id = %s AND estado = 'pendiente' AND tipo IN ('sobre_entrega', 'faltante')",
        (pb["id"],),
        "Preboleta cancelada",
    )
    propuestas.cancelar_pendientes(op, pb, "se canceló la preboleta")
    fila = con.execute(
        "UPDATE preboletas.preboletas SET cerrada_at = now(), cerrada_por_id = %s, resultado_cierre = 'cancelada', "
        "motivo_cancelacion = %s WHERE id = %s RETURNING *",
        (usuario.colaborador_id, motivo, pb["id"]),
    ).fetchone()
    assert fila is not None
    pb = dict(fila)
    f = folio(pb["id"])
    op.mov("preboleta_cancelada", pb["unidad_negocio_id"], f"{f} cancelada. Motivo: {motivo}", preboleta_id=pb["id"])
    cantidad.evento_preboleta(op, pb, estado="cancelada")
    op.notificar(
        [pb["comprador_id"], *admins(con)],
        f"{usuario.nombre} canceló {f} ({pb['proveedor_nombre']}). Motivo: {motivo}",
        push="Preboleta cancelada",
        preboleta_id=pb["id"],
        excluir_a_quien_actua=True,
    )


def cambiar_multiples(op: Operacion, usuario: Usuario, preboleta_id: int, activar: bool) -> None:
    pb = cargar_visible(op.con, usuario, preboleta_id, bloquear=True)
    if not usuario.es_dueno(pb["comprador_id"]):
        raise AccesoDenegado("Solo su comprador o un Admin.")
    exigir_no_cancelada(pb)
    if pb["cerrada_at"] is not None:
        raise Conflicto("La preboleta está cerrada.", codigo="preboleta_cerrada")
    if pb["multiples_cargas"] == activar:
        return
    op.con.execute("UPDATE preboletas.preboletas SET multiples_cargas = %s WHERE id = %s", (activar, pb["id"]))
    pb["multiples_cargas"] = activar
    op.mov(
        "multiples_cargas",
        pb["unidad_negocio_id"],
        f"{folio(pb['id'])}: múltiples cargas {'activadas' if activar else 'desactivadas'}",
        preboleta_id=pb["id"],
    )
    cantidad.reevaluar(op, pb)
    cantidad.evento_preboleta(op, pb)


def cambiar_comprador(op: Operacion, usuario: Usuario, preboleta_id: int, nuevo: int) -> None:
    if not usuario.es_admin:
        raise AccesoDenegado("Solo un Admin cambia el comprador.")
    pb = cargar_preboleta(op.con, preboleta_id, bloquear=True)
    exigir_no_cancelada(pb)
    validar_comprador_asignable(op.con, usuario, nuevo)
    antes = int(pb["comprador_id"])
    if antes == nuevo:
        return
    op.con.execute("UPDATE preboletas.preboletas SET comprador_id = %s WHERE id = %s", (nuevo, pb["id"]))
    f = folio(pb["id"])
    nuevo_nombre = nombre_colaborador(op.con, nuevo)
    op.mov(
        "comprador_preboleta",
        pb["unidad_negocio_id"],
        f"{f}: comprador {nombre_colaborador(op.con, antes)} → {nuevo_nombre}",
        preboleta_id=pb["id"],
    )
    op.notificar(
        [antes, nuevo],
        f"{f} cambió de comprador: ahora es de {nuevo_nombre}.",
        push="Cambio de comprador",
        preboleta_id=pb["id"],
    )
    # Se avisa a los dos compradores: el anterior deja de verla y el nuevo empieza a verla.
    cantidad.evento_preboleta(op, pb)
    pb["comprador_id"] = nuevo
    cantidad.evento_preboleta(op, pb)


def publico(con: Conexion, token: str) -> dict[str, Any] | None:
    """Lo que ve el proveedor con el QR: sin cajas, kilos, precios ni comprador."""
    fila = con.execute(
        """
        SELECT p.id, p.proveedor_nombre, p.producto_nombre, p.fecha_llegada, p.cerrada_at IS NOT NULL AS cerrada,
               p.resultado_cierre IS NOT DISTINCT FROM 'cancelada' AS cancelada, u.nombre AS unidad
          FROM preboletas.preboletas p JOIN core.unidades_negocio u ON u.id = p.unidad_negocio_id
         WHERE p.qr_token = %s
        """,
        (token,),
    ).fetchone()
    if fila is None:
        return None
    d = dict(fila)
    d["folio"] = folio(d.pop("id"))
    return d


def por_qr(con: Conexion, usuario: Usuario, token: str) -> int:
    """Para la app móvil: el basculista lee el QR y abre la preboleta de SU unidad."""
    fila = con.execute(
        "SELECT id, unidad_negocio_id, resultado_cierre FROM preboletas.preboletas WHERE qr_token = %s", (token,)
    ).fetchone()
    if fila is None:
        raise NoEncontrado("Ese QR no corresponde a ninguna preboleta.")
    if not usuario.puede_operar_bascula(fila["unidad_negocio_id"]):
        raise Conflicto(
            f"El QR es de una preboleta de {nombre_unidad(con, fila['unidad_negocio_id'])}.", codigo="unidad_distinta"
        )
    if fila["resultado_cierre"] == "cancelada":
        raise Conflicto(f"{folio(fila['id'])} está cancelada: no puede entrar a báscula.", codigo="preboleta_cancelada")
    return int(fila["id"])


# ----------------------------------------------------------------------
# Sugerencia al elegir el proveedor (captura)
# ----------------------------------------------------------------------
def sugerencia_proveedor(con: Conexion, usuario: Usuario, cuenta: str, unidad_d365: int | None) -> dict[str, Any]:
    """
    Qué llenar (editable) en la captura al elegir el proveedor: unidad, fruta, caja y tipo de negociación.
    Una sola consulta a la base, sin ir a Dataverse: la unidad de D365 (`unidad_d365`) la manda el cliente,
    que ya la tiene del resultado de la búsqueda de proveedores.

    - Unidad: la de D365 si es una unidad conocida y opera; si opera no (sin implementar o en pausa), ninguna
      (no se recurre a la última preboleta). Si D365 no trae unidad, la de su última preboleta si opera.
    - Fruta, caja y tipo de negociación (kilos o cajas): los de su última preboleta no cancelada, de cualquier
      comprador. La caja, solo si sigue activa, permitida para esa fruta y permitida en la unidad sugerida; sin unidad
      sugerida, no se sugiere caja. La cantidad nunca se llena.
    Nunca devuelve el folio ni otros datos de esa preboleta: el comprador puede no tener permiso de verla.
    """
    if not (usuario.es_comprador or usuario.es_admin):
        raise AccesoDenegado("Solo compradores y Admin crean preboletas.")
    fila = con.execute(
        """
        WITH ultima AS (
            SELECT p.unidad_negocio_id, p.producto_codigo, p.producto_nombre, p.tipo_caja_id, p.tipo_negociacion
              FROM preboletas.preboletas p
             WHERE p.proveedor_cuenta = %(cuenta)s AND p.resultado_cierre IS DISTINCT FROM 'cancelada'
             ORDER BY p.creado_at DESC, p.id DESC
             LIMIT 1
        )
        SELECT d.id AS d365_id, ucd.inicio_operacion_at IS NOT NULL AS d365_opera,
               ul.unidad_negocio_id AS ultima_unidad_id, ucu.inicio_operacion_at IS NOT NULL AS ultima_unidad_opera,
               ul.producto_codigo, ul.producto_nombre, ul.tipo_caja_id, ul.tipo_negociacion,
               COALESCE(tc.activo AND tcp.tipo_caja_id IS NOT NULL, false) AS caja_valida,
               EXISTS (SELECT 1 FROM preboletas.tipos_caja_unidades x
                        WHERE x.tipo_caja_id = ul.tipo_caja_id AND x.unidad_negocio_id = d.id) AS caja_en_d365,
               EXISTS (SELECT 1 FROM preboletas.tipos_caja_unidades x
                        WHERE x.tipo_caja_id = ul.tipo_caja_id
                          AND x.unidad_negocio_id = ul.unidad_negocio_id) AS caja_en_ultima
          FROM (SELECT 1) uno
          LEFT JOIN core.unidades_negocio d ON d.id = %(d365)s
          LEFT JOIN preboletas.unidades_config ucd ON ucd.unidad_negocio_id = d.id
          LEFT JOIN ultima ul ON true
          LEFT JOIN preboletas.unidades_config ucu ON ucu.unidad_negocio_id = ul.unidad_negocio_id
          LEFT JOIN preboletas.tipos_caja tc ON tc.id = ul.tipo_caja_id
          LEFT JOIN preboletas.tipos_caja_productos tcp
                 ON tcp.tipo_caja_id = ul.tipo_caja_id AND tcp.producto_codigo = ul.producto_codigo
        """,
        {"cuenta": cuenta, "d365": unidad_d365},
    ).fetchone()
    assert fila is not None
    unidad: int | None = None
    origen: str | None = None
    if fila["d365_id"] is not None:  # D365 trae una unidad conocida: manda ella, aunque esté en pausa
        if fila["d365_opera"]:
            unidad, origen = int(fila["d365_id"]), "d365"
    elif fila["ultima_unidad_id"] is not None and fila["ultima_unidad_opera"]:
        unidad, origen = int(fila["ultima_unidad_id"]), "ultima_preboleta"
    en_unidad = {"d365": fila["caja_en_d365"], "ultima_preboleta": fila["caja_en_ultima"]}.get(origen or "", False)
    caja = int(fila["tipo_caja_id"]) if fila["tipo_caja_id"] is not None and fila["caja_valida"] and en_unidad else None
    return {
        "unidad_negocio_id": unidad,
        "unidad_origen": origen,
        "producto_codigo": fila["producto_codigo"],
        "producto_nombre": fila["producto_nombre"],
        "tipo_caja_id": caja,
        "tipo_negociacion": fila["tipo_negociacion"],
        "de_ultima_preboleta": origen == "ultima_preboleta" or fila["producto_codigo"] is not None,
    }
