"""Preboletas, báscula (recepciones) y propuestas de precio por preboleta o por carga."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response, status

from app.dependencias import ServiciosDep, UsuarioActual
from app.errores import RESPUESTAS_COMUNES, AccesoDenegado, NoEncontrado, RespuestaError
from app.esquemas.modelos import (
    Bascula,
    BoletaActualizada,
    CambioComprador,
    CambioMultiples,
    CierreManual,
    CorreccionCajas,
    Creado,
    DetallePreboleta,
    EdicionPreboleta,
    FrutaD365,
    ListaPreboletas,
    Motivo,
    NuevaEntrada,
    NuevaPreboleta,
    NuevaPropuesta,
    Ok,
    PreboletaCreada,
    PreboletaPorQr,
    PropuestaCreada,
)
from app.motor.motor_boletas import procesar_boleta
from app.rutas.comun import en_transaccion, fruta_valida, proveedor_valido
from app.servicios import cantidad, exportacion, preboletas, propuestas, recepciones
from app.servicios.comun import Operacion, folio, hoy
from app.usuario import Usuario

log = logging.getLogger(__name__)

router = APIRouter(tags=["Preboletas y báscula"], responses=RESPUESTAS_COMUNES)
_409: dict[int | str, dict[str, Any]] = {
    409: {"model": RespuestaError, "description": "El estado actual no lo permite (código explica por qué)."}
}


def filtros_lista(
    unidad_negocio_id: int | None = None,
    comprador_id: int | None = None,
    proveedor_cuenta: str | None = None,
    desde: date | None = None,
    hasta: date | None = None,
    estados: list[str] = Query(default=[]),
    atrasadas: bool = Query(
        default=False,
        description="true = solo las atrasadas (fecha de llegada pasada y sin cerrar; "
        "la misma regla del campo `atrasada`). Cuenta como filtro.",
    ),
    con_incidencia: bool = Query(
        default=False,
        description="true = solo las terminadas con la marca `con_incidencia` (sobre-entrega, faltante o cierre a "
        "mano). Cuenta como filtro.",
    ),
    folio: str | None = Query(
        default=None, max_length=20, description="`PB-0012`, `pb 12` o `12` (exacto). Si no es un folio: 400."
    ),
    proveedor: str | None = Query(default=None, max_length=100, description="Nombre o cuenta (contiene)."),
    producto_codigo: str | None = Query(default=None, max_length=40, description="Fruta (número de artículo)."),
    tipo_fecha: Literal["llegada", "creacion"] = Query(
        default="llegada",
        description="A qué fecha aplican `desde` y `hasta`: la programada (`fecha_llegada`) o el día de México en "
        "que se creó. Sola no cuenta como filtro.",
    ),
) -> preboletas.Filtros:
    """Filtros de la lista, compartidos con la exportación. Todos opcionales."""
    return preboletas.Filtros(
        unidad_negocio_id=unidad_negocio_id,
        comprador_id=comprador_id,
        proveedor_cuenta=proveedor_cuenta,
        desde=desde,
        hasta=hasta,
        estados=tuple(estados),
        atrasadas=atrasadas,
        con_incidencia=con_incidencia,
        folio=(folio or "").strip() or None,
        proveedor=(proveedor or "").strip() or None,
        producto_codigo=(producto_codigo or "").strip() or None,
        tipo_fecha=tipo_fecha,
    )


FiltrosLista = Annotated[preboletas.Filtros, Depends(filtros_lista)]


@router.get("/preboletas", response_model=ListaPreboletas, summary="Preboletas visibles para tu rol")
def listar(
    usuario: UsuarioActual,
    servicios: ServiciosDep,
    filtros: FiltrosLista,
    limite: int = Query(default=100, ge=1, le=500),
) -> ListaPreboletas:
    """
    Sin filtros (aparte de la unidad): las programadas para hoy más las atrasadas de días anteriores.
    Con filtros: las más recientes que los cumplan, hasta `limite`. `atrasadas=true` deja solo las atrasadas
    y se combina con los demás filtros.
    Admin ve todas; Comprador, las suyas; Basculista, las de su unidad.
    """
    with servicios.bd.transaccion() as con:
        return ListaPreboletas.model_validate(preboletas.listar(con, usuario, replace(filtros, limite=limite)))


@router.get("/preboletas/frutas", response_model=list[FrutaD365], summary="Frutas de tus preboletas (para filtrar)")
def frutas(usuario: UsuarioActual, servicios: ServiciosDep) -> list[FrutaD365]:
    """Las frutas distintas de las preboletas que puedes ver, con su nombre más reciente. No consulta Dataverse."""
    with servicios.bd.transaccion() as con:
        return [FrutaD365.model_validate(f) for f in preboletas.frutas_visibles(con, usuario)]


@router.get(
    "/preboletas/exportar",
    response_class=Response,
    responses={
        200: {
            "description": "Archivo .xlsx con una fila por preboleta.",
            "content": {exportacion.TIPO_XLSX: {"schema": {"type": "string", "format": "binary"}}},
        },
        400: {"model": RespuestaError, "description": "Filtro inválido, o `demasiadas_filas` (más de 10,000)."},
    },
    summary="Exportar a Excel las preboletas que cumplen los filtros",
)
def exportar(usuario: UsuarioActual, servicios: ServiciosDep, filtros: FiltrosLista) -> Response:
    """
    Los mismos filtros, visibilidad y orden que `GET /preboletas`, sin `limite`: van TODAS las que cumplen.
    Los totales en dinero solo van para Admin y Comprador (quien además es basculista, solo en las suyas).
    """
    with servicios.bd.transaccion() as con:
        filas = preboletas.para_exportar(con, usuario, filtros)
        dia = hoy(con)
    # La conexión ya se soltó: armar el archivo no ocupa el pool.
    archivo = exportacion.preboletas_xlsx(filas, con_totales=preboletas.ve_totales(usuario))
    log.info("Exportación a Excel: colaborador_id=%s filas=%s", usuario.colaborador_id, len(filas))
    return Response(
        archivo,
        media_type=exportacion.TIPO_XLSX,
        headers={"Content-Disposition": f'attachment; filename="Preboletas_{dia.isoformat()}.xlsx"'},
    )


@router.post(
    "/preboletas",
    response_model=PreboletaCreada,
    status_code=status.HTTP_201_CREATED,
    summary="Crear una preboleta (Comprador o Admin)",
    responses={
        400: {
            "model": RespuestaError,
            "description": "validacion, caja_no_permitida, sin_tolerancia, fecha_pasada, comprador_es_admin "
            "(un Admin no asigna la preboleta a otro Admin) o comprador_no_valido (no tiene el rol Comprador).",
        },
    },
)
def crear(datos: NuevaPreboleta, usuario: UsuarioActual, servicios: ServiciosDep) -> PreboletaCreada:
    """
    Valida en Dataverse el proveedor y la fruta (si Dataverse no responde: 503 y no se guarda),
    la caja permitida para la fruta y que exista tolerancia en la unidad. Si el precio o el tipo de
    pago difieren del precio del día, crea una propuesta que requiere autorización.
    `comprador_id` (solo Admin): vacío o el propio = el Admin; otra persona, solo si tiene el rol Comprador
    y no el rol Admin (aunque tenga los dos).
    """
    if not (usuario.es_comprador or usuario.es_admin):
        raise AccesoDenegado("Solo compradores y Admin crean preboletas.")
    proveedor = proveedor_valido(servicios, datos.proveedor_cuenta)
    fruta = fruta_valida(servicios, datos.producto_codigo)
    nueva = preboletas.DatosNueva(
        unidad_negocio_id=datos.unidad_negocio_id,
        tipo_caja_id=datos.tipo_caja_id,
        tipo_negociacion=datos.tipo_negociacion,
        cantidad=datos.cantidad,
        fecha_llegada=datos.fecha_llegada,
        comprador_id=datos.comprador_id,
        multiples_cargas=datos.multiples_cargas,
        precio_kg=datos.precio_kg,
        tipo_pago_id=datos.tipo_pago_id,
        motivo=datos.motivo,
    )
    pb_id, prop_id = en_transaccion(
        servicios, usuario, lambda op: preboletas.crear(op, usuario, nueva, proveedor, fruta)
    )
    return PreboletaCreada(id=pb_id, folio=folio(pb_id), propuesta_id=prop_id)


@router.get("/preboletas/qr/{token}", response_model=PreboletaPorQr, summary="Abrir una preboleta por su QR (báscula)")
def por_qr(token: str, usuario: UsuarioActual, servicios: ServiciosDep) -> PreboletaPorQr:
    """Para la app móvil: el basculista escanea el QR; debe ser de una preboleta de su unidad."""
    with servicios.bd.transaccion() as con:
        pb_id = preboletas.por_qr(con, usuario, _token(token))
    return PreboletaPorQr(preboleta_id=pb_id, folio=folio(pb_id))


@router.get("/preboletas/{preboleta_id}", response_model=DetallePreboleta, summary="Detalle de una preboleta")
def detalle(preboleta_id: int, usuario: UsuarioActual, servicios: ServiciosDep) -> DetallePreboleta:
    """Datos, cargas, incidencias, propuestas, últimos movimientos, estado de la báscula y acciones permitidas."""
    with servicios.bd.transaccion() as con:
        return DetallePreboleta.model_validate(preboletas.detalle(con, servicios.cfg, usuario, preboleta_id))


@router.patch(
    "/preboletas/{preboleta_id}",
    response_model=Ok,
    summary="Editar una preboleta pendiente (su comprador o un Admin)",
    responses={
        400: {
            "model": RespuestaError,
            "description": "validacion, caja_no_permitida, fecha_pasada (solo un Admin usa fechas pasadas), "
            "fruta_inexistente o sin_tolerancia (la nueva fruta no tiene en la unidad).",
        },
        403: {
            "model": RespuestaError,
            "description": "sin_permiso: no es su comprador ni Admin (el basculista nunca edita).",
        },
        409: {
            "model": RespuestaError,
            "description": "No está pendiente: preboleta_con_cargas, preboleta_en_bascula, preboleta_cerrada o "
            "preboleta_cancelada. Al cambiar la fruta: propuesta_en_uso (alguien la está resolviendo; reintentar).",
        },
    },
)
def editar(preboleta_id: int, datos: EdicionPreboleta, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """
    Cambia cantidad y tipo de negociación (kilos o cajas), caja, fecha de llegada y fruta; todo opcional.
    Solo con la preboleta **pendiente**: sin cargas activas (las canceladas no cuentan) y sin camión en báscula.
    Mínimo y máximo se recalculan con la tolerancia de la propia preboleta. Si la preboleta sigue el precio
    del día, al cambiar la fecha toma el del nuevo día (o queda sin precio); con precio propio lo conserva.
    Deja un movimiento por cada campo que cambió, con el valor anterior y el nuevo.

    **Otra fruta:** se valida en Dataverse (si no responde: 503 y nada cambia; editar lo demás no lo consulta).
    La caja, cambie o no, debe estar permitida para ella; toma la tolerancia vigente de esa fruta; se quitan el
    precio y el tipo de pago propios (sigue el del día) y se cancela la propuesta de precio pendiente.
    """
    fruta = None
    if datos.producto_codigo is not None:
        with servicios.bd.transaccion() as con:
            otra = preboletas.cambia_fruta(con, usuario, preboleta_id, datos.producto_codigo)
        if otra:
            fruta = fruta_valida(servicios, datos.producto_codigo)
    edicion = preboletas.DatosEdicion(
        tipo_negociacion=datos.tipo_negociacion,
        cantidad=datos.cantidad,
        tipo_caja_id=datos.tipo_caja_id,
        fecha_llegada=datos.fecha_llegada,
        fruta=fruta,
    )
    if edicion.vacia and datos.producto_codigo is not None:
        return Ok()  # Solo mandó la fruta que ya tiene: nada que cambiar.
    en_transaccion(servicios, usuario, lambda op: preboletas.editar(op, usuario, preboleta_id, edicion))
    return Ok()


@router.patch("/preboletas/{preboleta_id}/multiples-cargas", response_model=Ok, responses=_409)
def multiples(preboleta_id: int, datos: CambioMultiples, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """Activar o quitar 'múltiples cargas' (su comprador o un Admin)."""
    en_transaccion(
        servicios, usuario, lambda op: preboletas.cambiar_multiples(op, usuario, preboleta_id, datos.activar)
    )
    return Ok()


@router.post(
    "/preboletas/{preboleta_id}/cancelar",
    response_model=Ok,
    summary="Cancelar una preboleta sin cargas (su comprador o un Admin)",
    responses={
        403: {"model": RespuestaError, "description": "sin_permiso: no es su comprador ni Admin."},
        409: {
            "model": RespuestaError,
            "description": "preboleta_cancelada, preboleta_cerrada, preboleta_en_bascula (cancela primero la entrada), "
            "preboleta_con_boletas (ciérrala a mano), conciliacion_pendiente, carga_sin_boleta (la revisa y cancela "
            "un Admin) o propuesta_en_uso (alguien está resolviendo su propuesta; reintentar).",
        },
    },
)
def cancelar(preboleta_id: int, datos: Motivo, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """
    Con motivo obligatorio y sin ninguna carga vigente (las canceladas no cuentan). No se deshace: una cancelada no
    se reabre ni se modifica, y su QR ya no entra a báscula. Cancela sus propuestas de precio pendientes.
    """
    en_transaccion(servicios, usuario, lambda op: preboletas.cancelar(op, usuario, preboleta_id, datos.motivo))
    return Ok()


@router.post("/preboletas/{preboleta_id}/cierre-manual", response_model=Ok, responses=_409)
def cierre_manual(preboleta_id: int, datos: CierreManual, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """
    Cerrar a mano con observación obligatoria. Solo con alguna boleta ligada (si no, 409 `cierre_sin_boletas`: se
    cancela). Queda incidencia 'cierre_manual' y, abajo del mínimo, un faltante
    ya autorizado por quien cerró ("Autorizado al cerrar a mano: <observación>"), sin aviso de faltante.
    """

    def accion(op: Operacion) -> None:
        preboletas.cargar_visible(op.con, usuario, preboleta_id)
        cantidad.cierre_manual(op, usuario, preboleta_id, datos.observacion)

    en_transaccion(servicios, usuario, accion)
    return Ok()


@router.patch(
    "/preboletas/{preboleta_id}/comprador",
    response_model=Ok,
    summary="Cambiar el comprador (Admin)",
    responses={
        400: {
            "model": RespuestaError,
            "description": "comprador_es_admin (un Admin no asigna la preboleta a otro Admin) o comprador_no_valido.",
        },
    },
)
def comprador(preboleta_id: int, datos: CambioComprador, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """El nuevo comprador: el propio Admin, o alguien con el rol Comprador y sin el rol Admin."""
    en_transaccion(
        servicios, usuario, lambda op: preboletas.cambiar_comprador(op, usuario, preboleta_id, datos.comprador_id)
    )
    return Ok()


@router.post(
    "/preboletas/{preboleta_id}/propuestas",
    response_model=PropuestaCreada,
    responses=_409,
    summary="Proponer precio o tipo de pago para la preboleta",
)
def proponer(
    preboleta_id: int, datos: NuevaPropuesta, usuario: UsuarioActual, servicios: ServiciosDep
) -> PropuestaCreada:
    """Igual al precio del día: se aplica sin autorización. Distinto: queda pendiente de autorizar."""
    prop = en_transaccion(
        servicios,
        usuario,
        lambda op: _proponer(op, usuario, preboleta_id, None, datos),
    )
    return PropuestaCreada(propuesta_id=prop)


# ----------------------------------------------------------------------
# Báscula
# ----------------------------------------------------------------------
@router.get("/basculas", response_model=list[Bascula], tags=["Preboletas y báscula"], summary="Estado de cada báscula")
def basculas(usuario: UsuarioActual, servicios: ServiciosDep) -> list[Bascula]:
    with servicios.bd.transaccion() as con:
        return [Bascula.model_validate(b) for b in recepciones.basculas(con, usuario)]


@router.post(
    "/preboletas/{preboleta_id}/recepciones",
    response_model=Creado,
    status_code=status.HTTP_201_CREATED,
    responses=_409,
    summary="Indicar peso en báscula (entrada del camión)",
)
def entrada(preboleta_id: int, datos: NuevaEntrada, usuario: UsuarioActual, servicios: ServiciosDep) -> Creado:
    """
    Basculista de la unidad o Admin. Ocupa la báscula hasta la 1ra pesada en D365 (409
    `bascula_ocupada` si ya hay un camión). Si la preboleta estaba terminada, se reabre; una cancelada, no
    (409 `preboleta_cancelada`).
    """

    def accion(op: Operacion) -> int:
        preboletas.cargar_visible(op.con, usuario, preboleta_id)
        return recepciones.registrar_entrada(op, usuario, preboleta_id, datos.cajas, datos.via, datos.multiples_cargas)

    return Creado(id=en_transaccion(servicios, usuario, accion))


@router.post("/recepciones/{recepcion_id}/cancelar", response_model=Ok, responses=_409, summary="Cancelar la entrada")
def cancelar_entrada(recepcion_id: int, datos: Motivo, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """
    Antes de la 1ra pesada (camión aún en báscula): el basculista de la unidad o un Admin. Libera la báscula.
    Fuera de báscula, **solo un Admin** y solo una carga suelta: sin boleta, sin conciliación pendiente y con la
    preboleta abierta. El campo `puede_cancelar` de cada carga dice si aplica.
    """
    en_transaccion(servicios, usuario, lambda op: recepciones.cancelar_entrada(op, usuario, recepcion_id, datos.motivo))
    return Ok()


@router.post("/recepciones/{recepcion_id}/corregir-cajas", response_model=Ok, responses=_409, summary="Corregir cajas")
def corregir_cajas(recepcion_id: int, datos: CorreccionCajas, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    """Mientras la boleta no esté cerrada en D365. Se guardan las cajas originales."""
    en_transaccion(
        servicios, usuario, lambda op: recepciones.corregir_cajas(op, usuario, recepcion_id, datos.cajas, datos.motivo)
    )
    return Ok()


_MENSAJES_ACTUALIZAR = {
    "actualizada": "Boleta {folio} actualizada con los datos de D365.",
    "creada": "Boleta {folio} actualizada con los datos de D365.",
    "sin_cambios": "La boleta {folio} ya estaba al día con D365.",
    "ignorada_atrasada": "D365 trae datos más viejos que los guardados para {folio}: no se aplicaron.",
}


@router.post(
    "/recepciones/{recepcion_id}/actualizar-boleta",
    response_model=BoletaActualizada,
    summary="Actualizar la boleta de la carga desde D365",
    responses={
        400: {"model": RespuestaError, "description": "carga_sin_boleta: aún no tiene boleta ligada."},
        404: {"model": RespuestaError, "description": "La carga no existe, o boleta_no_encontrada en D365."},
        409: {
            "model": RespuestaError,
            "description": "D365 trae la boleta con datos que CoreAPI no puede guardar (boleta_inconsistente, "
            "recid_duplicado, sitio_desconocido...).",
        },
        502: {
            "model": RespuestaError,
            "description": "core_configuracion (llave o CORE_URL), core_error (falla de CoreAPI) o dataverse_*.",
        },
        503: {"model": RespuestaError, "description": "core_no_disponible o dataverse_no_disponible; reintentar."},
    },
)
def actualizar_boleta(recepcion_id: int, usuario: UsuarioActual, servicios: ServiciosDep) -> BoletaActualizada:
    """
    Para cuando se perdió un cambio de la boleta (Power Automate, CoreAPI o esta API estuvieron caídos):
    CoreAPI la relee **en vivo** de Dataverse y la guarda con las mismas reglas que Power Automate.
    Después la boleta pasa por el motor al momento (liga, completa la 2da pesada, evalúa el cierre),
    aunque CoreAPI responda `sin_cambios`: así también se recupera un aviso que esta API no procesó.
    """
    with servicios.bd.transaccion() as con:
        carga = recepciones.boleta_de_la_carga(con, usuario, recepcion_id)
    # Fuera de la transacción: CoreAPI y Dataverse pueden tardar varios segundos.
    resultado = servicios.core.actualizar_boleta(carga["folio"])
    with servicios.bd.transaccion() as con:
        procesar_boleta(con, int(carga["boleta_id"]))
    plantilla = _MENSAJES_ACTUALIZAR.get(resultado, "Boleta {folio} consultada en D365.")
    return BoletaActualizada(folio=carga["folio"], resultado=resultado, mensaje=plantilla.format(folio=carga["folio"]))


@router.post(
    "/recepciones/{recepcion_id}/propuestas",
    response_model=PropuestaCreada,
    responses=_409,
    summary="Proponer precio o tipo de pago para una carga (boleta)",
)
def proponer_carga(
    recepcion_id: int, datos: NuevaPropuesta, usuario: UsuarioActual, servicios: ServiciosDep
) -> PropuestaCreada:
    def accion(op: Operacion) -> int | None:
        fila = op.con.execute(
            "SELECT preboleta_id FROM preboletas.recepciones WHERE id = %s", (recepcion_id,)
        ).fetchone()
        if fila is None:
            raise NoEncontrado("La carga no existe.")
        return _proponer(op, usuario, int(fila["preboleta_id"]), recepcion_id, datos)

    return PropuestaCreada(propuesta_id=en_transaccion(servicios, usuario, accion))


def _proponer(
    op: Operacion, usuario: Usuario, preboleta_id: int, recepcion_id: int | None, datos: NuevaPropuesta
) -> int | None:
    preboletas.cargar_visible(op.con, usuario, preboleta_id)
    return propuestas.proponer(
        op,
        usuario,
        preboleta_id,
        recepcion_id=recepcion_id,
        precio=datos.precio_kg,
        tipo=datos.tipo_pago_id,
        motivo=datos.motivo,
    )


def _token(texto: str) -> str:
    """Acepta el token solo o el enlace completo del QR (…/qr/<token>)."""
    return texto.strip().rstrip("/").rsplit("/", 1)[-1]
