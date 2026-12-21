"""Ayudas compartidas por las rutas."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Response

from app.dependencias import Servicios
from app.errores import SolicitudInvalida
from app.integraciones.dataverse import Fruta, Proveedor
from app.servicios.comun import Operacion
from app.usuario import Usuario

ENCABEZADO_TOTAL = "X-Total-Count"

# Documenta en OpenAPI el encabezado con el total de las listas que se cortan (`limite` y `desplazamiento`).
CON_TOTAL: dict[int | str, dict[str, Any]] = {
    200: {
        "headers": {
            ENCABEZADO_TOTAL: {
                "description": "Total de filas que cumplen los filtros, sin `limite` ni `desplazamiento`.",
                "schema": {"type": "integer"},
            }
        }
    }
}


def poner_total(respuesta: Response, total: int) -> None:
    """El cuerpo sigue siendo la lista de siempre; el total viaja en el encabezado (la app no lo lee)."""
    respuesta.headers[ENCABEZADO_TOTAL] = str(total)


def en_transaccion[T](servicios: Servicios, usuario: Usuario | None, accion: Callable[[Operacion], T]) -> T:
    """Ejecuta una acción de negocio en UNA transacción (todo o nada, incluidos bitácora y avisos)."""
    with servicios.bd.transaccion() as con:
        return accion(Operacion(con, usuario))


def fruta_valida(servicios: Servicios, codigo: str) -> Fruta:
    """
    Confirma en Dataverse que la fruta existe y es de SIC con conjunto MP, y devuelve su nombre.
    Se hace ANTES de abrir la transacción (Dataverse puede tardar segundos). Si Dataverse no
    responde, el error 503 sale de aquí y no se guarda nada.
    """
    fruta = servicios.dataverse.fruta(codigo)
    if fruta is None:
        raise SolicitudInvalida(
            "Esa fruta no existe en D365 o no está admitida (conjunto de producción MP).", codigo="fruta_inexistente"
        )
    return fruta


def proveedor_valido(servicios: Servicios, cuenta: str) -> Proveedor:
    proveedor = servicios.dataverse.proveedor(cuenta)
    if proveedor is None:
        raise SolicitudInvalida(
            "Ese proveedor no existe en D365 (o no es de materia prima de SIC).", codigo="proveedor_inexistente"
        )
    return proveedor
