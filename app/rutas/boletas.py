"""Boletas de D365 y su vínculo con las preboletas (solo lectura)."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Query, Response

from app.dependencias import ServiciosDep, UsuarioActual
from app.errores import RESPUESTAS_COMUNES
from app.esquemas.modelos import BoletaLista
from app.rutas.comun import CON_TOTAL, poner_total
from app.servicios import boletas

router = APIRouter(tags=["Boletas"], responses=RESPUESTAS_COMUNES)


@router.get("/boletas", response_model=list[BoletaLista], responses=CON_TOTAL, summary="Boletas de D365 y su vínculo")
def listar(
    usuario: UsuarioActual,
    servicios: ServiciosDep,
    respuesta: Response,
    desde: date | None = Query(
        default=None,
        description="Día de México de la 1ra pesada (sin ella: creación en D365 o, si tampoco, recepción).",
    ),
    hasta: date | None = Query(default=None, description="Día de México, incluido."),
    unidad_negocio_id: int | None = None,
    proveedor: str | None = Query(default=None, max_length=100, description="Nombre o cuenta (contiene)."),
    limite: int = Query(default=50, ge=1, le=200),
    desplazamiento: int = Query(default=0, ge=0),
) -> list[BoletaLista]:
    """
    Admin ve todas; Basculista, las de su unidad; Comprador, las de su unidad y las ligadas a sus preboletas en
    cualquier unidad. Si la preboleta no es visible para ti, va `vinculo = ligada` sin folio. El total que cumple
    los filtros viaja en `X-Total-Count`.
    """
    filtros = boletas.FiltrosBoletas(
        desde=desde,
        hasta=hasta,
        unidad_negocio_id=unidad_negocio_id,
        proveedor=(proveedor or "").strip() or None,
        limite=limite,
        desplazamiento=desplazamiento,
    )
    with servicios.bd.transaccion() as con:
        filas, total = boletas.listar(con, usuario, filtros)
    poner_total(respuesta, total)
    return [BoletaLista.model_validate(b) for b in filas]
