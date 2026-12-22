"""
Exportar la lista de preboletas a Excel (.xlsx).

Solo arma el archivo: qué filas y qué datos puede ver cada quien lo decide `preboletas.para_exportar`, con
las mismas reglas de la lista. No usa la base, así la conexión se suelta antes de generar el archivo.

Los textos van con write_string: un proveedor llamado «=1+1» no se vuelve fórmula y «01» conserva el cero.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from typing import Any, Literal

import xlsxwriter

from app.servicios.comun import NOMBRE_ESTADO_PB

TIPO_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

Formato = Literal["texto", "fecha", "fecha_hora", "entero", "kilos", "dinero", "precio", "porcentaje"]
_FORMATOS: dict[Formato, str] = {
    "texto": "@",
    "fecha": "dd/mm/yyyy",
    "fecha_hora": "dd/mm/yyyy hh:mm",
    "entero": "#,##0",
    "kilos": "#,##0.00",
    "dinero": "$#,##0.00",
    "precio": "$#,##0.00##",  # El precio por kilo admite hasta 4 decimales.
    "porcentaje": '0.00"%"',  # La tolerancia se guarda como 10, no como 0.10.
}


@dataclass(frozen=True)
class Columna:
    titulo: str
    valor: Callable[[dict[str, Any]], Any]
    formato: Formato = "texto"
    ancho: int = 12


def _campo(nombre: str) -> Callable[[dict[str, Any]], Any]:
    return lambda f: f[nombre]


def _si_no(nombre: str) -> Callable[[dict[str, Any]], Any]:
    return lambda f: "Sí" if f[nombre] else "No"


# Las fechas *_mx ya vienen en hora de México y sin zona (Excel no guarda zonas).
_COLUMNAS = (
    Columna("Folio", _campo("folio"), ancho=11),
    Columna("Estado", lambda f: NOMBRE_ESTADO_PB.get(f["estado"], f["estado"]), ancho=14),
    Columna("Incidencia", _si_no("con_incidencia"), ancho=12),
    Columna("Atrasada", _si_no("atrasada"), ancho=10),
    Columna("Unidad", _campo("unidad"), ancho=13),
    Columna("Cuenta", _campo("proveedor_cuenta"), ancho=11),
    Columna("Proveedor", _campo("proveedor_nombre"), ancho=38),
    Columna("Fruta", _campo("producto_nombre"), ancho=18),
    Columna("Comprador", _campo("comprador"), ancho=26),
    Columna("Fecha programada", _campo("fecha_llegada"), "fecha", 17),
    Columna("Llegada real", _campo("primera_carga_mx"), "fecha_hora", 17),
    Columna("Creada", _campo("creado_mx"), "fecha_hora", 17),
    Columna("Cerrada", _campo("cerrada_mx"), "fecha_hora", 17),
    Columna("Negociada en", lambda f: "Kilos" if f["tipo_negociacion"] == "kilos" else "Cajas", ancho=13),
    Columna("Caja", _campo("tipo_caja"), ancho=18),
    Columna("Kg por caja", _campo("kg_por_caja"), "kilos"),
    Columna("Kg negociados", _campo("kg_negociados_efectivos"), "kilos", 15),
    Columna("Cajas negociadas", _campo("cajas_negociadas"), "entero", 17),
    Columna("Tolerancia", _campo("tolerancia_pct"), "porcentaje"),
    Columna("Cajas mínimas", _campo("cajas_minimas"), "entero", 15),
    Columna("Cajas máximas", _campo("cajas_maximas"), "entero", 15),
    Columna("Cargas", _campo("cargas"), "entero", 9),
    Columna("Cajas acumuladas", _campo("cajas_acumuladas"), "entero", 17),
    Columna("Kg recibidos", _campo("kg_recibidos"), "kilos", 14),
    Columna("Precio por kg", _campo("precio_kg_efectivo"), "precio", 14),
    Columna("Tipo de pago", _campo("tipo_pago_efectivo"), ancho=20),
    Columna("Precio propio", _si_no("precio_personalizado"), ancho=14),
)
# Solo para Admin y Comprador (D5 del lote 4): la lista no le muestra totales al basculista.
_TOTALES = (
    Columna("Total estimado", _campo("total_estimado"), "dinero", 17),
    Columna("Total recibido", _campo("total_recibido"), "dinero", 17),
)
_PENDIENTES = (
    Columna("Incidencias pendientes", _campo("incidencias_pendientes"), "entero", 22),
    Columna("Propuestas pendientes", _campo("propuestas_pendientes"), "entero", 22),
)


def preboletas_xlsx(filas: list[dict[str, Any]], *, con_totales: bool) -> bytes:
    """Una hoja con una fila por preboleta, encabezado fijo y autofiltro. Un valor vacío deja la celda vacía."""
    columnas = (*_COLUMNAS, *(_TOTALES if con_totales else ()), *_PENDIENTES)
    memoria = BytesIO()
    with xlsxwriter.Workbook(memoria, {"in_memory": True}) as libro:
        hoja = libro.add_worksheet("Preboletas")
        titulo = libro.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#00833E"})
        formatos = {clave: libro.add_format({"num_format": f}) for clave, f in _FORMATOS.items()}
        for c, col in enumerate(columnas):
            hoja.set_column(c, c, col.ancho)
            hoja.write_string(0, c, col.titulo, titulo)
        for r, fila in enumerate(filas, start=1):
            for c, col in enumerate(columnas):
                valor = col.valor(fila)
                if valor is None:
                    continue
                if col.formato == "texto":
                    hoja.write_string(r, c, str(valor), formatos["texto"])
                elif isinstance(valor, date | datetime):
                    hoja.write_datetime(r, c, valor, formatos[col.formato])
                else:
                    hoja.write_number(r, c, float(valor), formatos[col.formato])
        hoja.freeze_panes(1, 1)
        hoja.autofilter(0, 0, len(filas), len(columnas) - 1)
    return memoria.getvalue()
