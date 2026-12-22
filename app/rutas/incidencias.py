"""Incidencias de cantidad, conciliación de boletas y autorización de propuestas de precio."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Query, Response

from app.dependencias import ServiciosDep, UsuarioActual
from app.errores import RESPUESTAS_COMUNES, RespuestaError
from app.esquemas.modelos import (
    CandidataConciliacion,
    Descartar,
    DetalleConciliacion,
    DetalleIncidencia,
    IncidenciaCantidad,
    ListaConciliaciones,
    Ok,
    PropuestaLista,
    Resolucion,
    Vinculada,
    Vincular,
)
from app.rutas.comun import CON_TOTAL, en_transaccion, poner_total
from app.servicios import cantidad, conciliacion, consultas, propuestas

router = APIRouter(responses=RESPUESTAS_COMUNES)
TipoIncidenciaCantidad = Literal["sobre_entrega", "faltante", "cierre_manual"]
_409: dict[int | str, dict[str, Any]] = {
    409: {"model": RespuestaError, "description": "Ya resuelta, o la boleta ya está ligada."}
}
Decision = Literal["autorizar", "rechazar"]
_ESTADO = {"autorizar": "autorizada", "rechazar": "rechazada"}


# ----------------------------------------------------------------------
# Incidencias de cantidad
# ----------------------------------------------------------------------
@router.get(
    "/incidencias",
    response_model=list[IncidenciaCantidad],
    tags=["Incidencias"],
    responses=CON_TOTAL,
    summary="Incidencias de cantidad y cierres a mano (todas las unidades)",
)
def incidencias(
    usuario: UsuarioActual,
    servicios: ServiciosDep,
    respuesta: Response,
    estado: str | None = Query(default=None, description="pendiente, autorizada, rechazada, registrada, cancelada"),
    desde: date | None = Query(default=None, description="Día de México (por fecha de creación)."),
    hasta: date | None = Query(default=None, description="Día de México, incluido."),
    unidad_negocio_id: int | None = None,
    comprador_id: int | None = Query(default=None, description="Comprador dueño de la preboleta."),
    tipos: list[TipoIncidenciaCantidad] = Query(default=[]),
    proveedor: str | None = Query(default=None, max_length=100, description="Nombre o cuenta (contiene)."),
    limite: int = Query(default=300, ge=1, le=500),
    desplazamiento: int = Query(default=0, ge=0),
) -> list[IncidenciaCantidad]:
    """
    Las ve y resuelve cualquier comprador (de cualquier unidad) o un Admin. Nunca frenan la báscula.
    Pendientes primero. **Las fechas no esconden las pendientes**: solo filtran las ya resueltas, registradas o
    canceladas. El total que cumple los filtros viaja en `X-Total-Count`.
    """
    filtros = consultas.FiltrosIncidencias(
        estado=estado,
        desde=desde,
        hasta=hasta,
        unidad_negocio_id=unidad_negocio_id,
        comprador_id=comprador_id,
        tipos=tuple(tipos),
        proveedor=proveedor,
        limite=limite,
        desplazamiento=desplazamiento,
    )
    with servicios.bd.transaccion() as con:
        filas, total = consultas.incidencias_cantidad(con, usuario, filtros)
    poner_total(respuesta, total)
    return [IncidenciaCantidad.model_validate(i) for i in filas]


@router.get(
    "/incidencias/{incidencia_id}",
    response_model=DetalleIncidencia,
    tags=["Incidencias"],
    summary="Una incidencia de cantidad o cierre a mano (para revisarla y resolverla)",
)
def incidencia(incidencia_id: int, usuario: UsuarioActual, servicios: ServiciosDep) -> DetalleIncidencia:
    """Compradores y Admin. 404 si no existe o es de conciliación (esas están en `/conciliaciones/{id}`)."""
    with servicios.bd.transaccion() as con:
        return DetalleIncidencia.model_validate(consultas.incidencia_cantidad(con, usuario, incidencia_id))


@router.post(
    "/incidencias/{incidencia_id}/{decision}",
    response_model=Ok,
    tags=["Incidencias"],
    responses=_409,
    summary="Autorizar o rechazar una sobre-entrega o un faltante",
)
def resolver_incidencia(
    incidencia_id: int, decision: Decision, datos: Resolucion, usuario: UsuarioActual, servicios: ServiciosDep
) -> Ok:
    en_transaccion(
        servicios,
        usuario,
        lambda op: cantidad.resolver_incidencia_cantidad(
            op, usuario, incidencia_id, _ESTADO[decision], datos.comentario
        ),
    )
    return Ok()


# ----------------------------------------------------------------------
# Conciliación de boletas
# ----------------------------------------------------------------------
@router.get(
    "/conciliaciones",
    response_model=ListaConciliaciones,
    tags=["Conciliación"],
    summary="Boletas pendientes de conciliar y las últimas resueltas",
)
def conciliaciones(
    usuario: UsuarioActual,
    servicios: ServiciosDep,
    proveedor: str | None = Query(
        default=None,
        max_length=100,
        description="Nombre o cuenta del proveedor de la boleta, o folio de la boleta (contiene).",
    ),
) -> ListaConciliaciones:
    """
    Admin y compradores: todas las unidades. Basculista: su unidad. Con `proveedor`, filtra las pendientes y las
    resueltas (las últimas 50 que cumplen el filtro).
    """
    with servicios.bd.transaccion() as con:
        return ListaConciliaciones.model_validate(conciliacion.listar(con, usuario, proveedor))


@router.get(
    "/conciliaciones/{incidencia_id}",
    response_model=DetalleConciliacion,
    tags=["Conciliación"],
    summary="Detalle de una boleta por conciliar, con sugerencias de preboletas y cargas sin boleta",
)
def conciliacion_detalle(incidencia_id: int, usuario: UsuarioActual, servicios: ServiciosDep) -> DetalleConciliacion:
    """
    `preboletas` son las sugerencias: primero la preboleta que esperaba el motor y luego las no terminadas del
    proveedor de la boleta en su unidad (hasta 10, las más recientes primero). Si ese proveedor no tiene abiertas,
    sus 2 más recientes. `motivo` dice por qué sale cada una. Las demás se buscan en
    `GET /conciliaciones/{id}/preboletas`. `cargas_sin_boleta` son todas las de la unidad (también sirven para lo
    que se encuentre buscando).
    """
    with servicios.bd.transaccion() as con:
        return DetalleConciliacion.model_validate(conciliacion.detalle(con, usuario, incidencia_id))


@router.get(
    "/conciliaciones/{incidencia_id}/preboletas",
    response_model=list[CandidataConciliacion],
    tags=["Conciliación"],
    summary="Buscar preboletas para ligar la boleta (folio o proveedor, en la unidad de la boleta)",
)
def conciliacion_buscar(
    incidencia_id: int,
    usuario: UsuarioActual,
    servicios: ServiciosDep,
    buscar: str = Query(default="", max_length=100, description="Folio (PB-0123 o 123), nombre o cuenta."),
    limite: int = Query(default=20, ge=1, le=50),
) -> list[CandidataConciliacion]:
    """
    Solo preboletas de la unidad de la boleta. Los caracteres `%`, `_` y `\\` se buscan como texto.
    404 si no ves la conciliación; lista vacía si no puedes resolverla ahora (ya resuelta o sin permiso) o si
    no escribiste nada. Sus cargas sin boleta vienen en el detalle (`cargas_sin_boleta`).
    """
    with servicios.bd.transaccion() as con:
        filas = conciliacion.buscar_preboletas(con, usuario, incidencia_id, buscar, limite)
    return [CandidataConciliacion.model_validate(f) for f in filas]


@router.post(
    "/conciliaciones/{incidencia_id}/vincular",
    response_model=Vinculada,
    tags=["Conciliación"],
    responses=_409,
    summary="Ligar la boleta a una carga existente o a una carga nueva",
)
def vincular(incidencia_id: int, datos: Vincular, usuario: UsuarioActual, servicios: ServiciosDep) -> Vinculada:
    """
    El cambio de proveedor lo concilia solo el basculista de la unidad o un Admin; lo demás, también
    cualquier comprador. Si la preboleta estaba cerrada, se reabre y se vuelve a evaluar su cierre.
    """
    recepcion_id = en_transaccion(
        servicios,
        usuario,
        lambda op: conciliacion.vincular(
            op,
            usuario,
            incidencia_id,
            preboleta_id=datos.preboleta_id,
            recepcion_id=datos.recepcion_id,
            cajas_nueva_carga=datos.cajas_nueva_carga,
            comentario=datos.comentario,
        ),
    )
    return Vinculada(recepcion_id=recepcion_id)


@router.post(
    "/conciliaciones/{incidencia_id}/descartar",
    response_model=Ok,
    tags=["Conciliación"],
    responses=_409,
    summary="Marcar la boleta como no relacionada a ninguna preboleta",
)
def descartar(incidencia_id: int, datos: Descartar, usuario: UsuarioActual, servicios: ServiciosDep) -> Ok:
    en_transaccion(servicios, usuario, lambda op: conciliacion.descartar(op, usuario, incidencia_id, datos.comentario))
    return Ok()


# ----------------------------------------------------------------------
# Propuestas de precio
# ----------------------------------------------------------------------
@router.get(
    "/propuestas",
    response_model=list[PropuestaLista],
    tags=["Propuestas"],
    responses=CON_TOTAL,
    summary="Propuestas de precio",
)
def lista_propuestas(
    usuario: UsuarioActual,
    servicios: ServiciosDep,
    respuesta: Response,
    estado: str | None = Query(default=None, description="pendiente, autorizada, rechazada, cancelada, resuelta_sola"),
    limite: int = Query(default=300, ge=1, le=500),
    desplazamiento: int = Query(default=0, ge=0),
) -> list[PropuestaLista]:
    """
    Solo las que puedes ver: Admin, `autorizar_precios` en la unidad de la propuesta, quien la propuso y el
    comprador dueño de la preboleta. Cada fila indica si tú puedes autorizarla (`puede_resolver`).
    Pendientes primero; el total visible viaja en `X-Total-Count`.
    """
    with servicios.bd.transaccion() as con:
        filas, total = consultas.propuestas(con, usuario, estado, limite=limite, desplazamiento=desplazamiento)
    poner_total(respuesta, total)
    return [PropuestaLista.model_validate(p) for p in filas]


@router.post(
    "/propuestas/{propuesta_id}/{decision}",
    response_model=Ok,
    tags=["Propuestas"],
    responses=_409,
    summary="Autorizar o rechazar una propuesta",
)
def resolver_propuesta(
    propuesta_id: int, decision: Decision, datos: Resolucion, usuario: UsuarioActual, servicios: ServiciosDep
) -> Ok:
    """Requiere autorizar_precios en la unidad (o Admin). Nadie autoriza la suya, salvo un Admin."""
    en_transaccion(
        servicios,
        usuario,
        lambda op: propuestas.resolver(op, usuario, propuesta_id, _ESTADO[decision], datos.comentario),
    )
    return Ok()
