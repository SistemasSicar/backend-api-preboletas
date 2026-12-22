"""
Boletas de báscula de D365 (core.boletas, solo lectura) con su preboleta o su conciliación.

Quién ve cuáles (lote 4, D1): Admin, todas; los demás, las de su unidad; el comprador, además, las ligadas a
sus preboletas en cualquier unidad. El folio de la preboleta solo va si quien consulta puede ver esa preboleta.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from app.bd import Conexion
from app.errores import SolicitudInvalida
from app.servicios.comun import TIPOS_CONCILIACION, folio, patron_contiene
from app.usuario import Usuario

# Fecha de la boleta: su 1ra pesada. Sin ella, cuándo se creó en D365 o cuándo llegó (así una sin peso no desaparece).
_FECHA = "COALESCE(b.primera_pesada_at, b.d365_creado_at, b.recibido_at)"

# recepciones.boleta_id es único: los LEFT JOIN no repiten boletas.
_DESDE = """
      FROM core.boletas b
      LEFT JOIN preboletas.recepciones r ON r.boleta_id = b.id
      LEFT JOIN preboletas.preboletas p ON p.id = r.preboleta_id
"""


@dataclass(frozen=True)
class FiltrosBoletas:
    desde: date | None = None
    hasta: date | None = None
    unidad_negocio_id: int | None = None
    proveedor: str | None = None
    limite: int = 50
    desplazamiento: int = 0


def _visibles(usuario: Usuario) -> tuple[str, list[Any]]:
    if usuario.es_admin:
        return "true", []
    if usuario.es_comprador:
        return "(b.unidad_negocio_id = %s OR p.comprador_id = %s)", [usuario.unidad_negocio_id, usuario.colaborador_id]
    return "b.unidad_negocio_id = %s", [usuario.unidad_negocio_id]


def listar(con: Conexion, usuario: Usuario, f: FiltrosBoletas) -> tuple[list[dict[str, Any]], int]:
    """Las boletas que cumplen los filtros, de la más reciente a la más antigua, y el total."""
    if f.desde and f.hasta and f.desde > f.hasta:
        raise SolicitudInvalida("La fecha «desde» no puede ser posterior a «hasta».")
    visible, params = _visibles(usuario)
    condiciones = [visible]
    if f.unidad_negocio_id is not None:
        condiciones.append("b.unidad_negocio_id = %s")
        params.append(f.unidad_negocio_id)
    if f.proveedor:
        condiciones.append("(b.proveedor_nombre ILIKE %s ESCAPE '\\' OR b.proveedor_cuenta ILIKE %s ESCAPE '\\')")
        params += [patron_contiene(f.proveedor)] * 2
    if f.desde:
        condiciones.append(f"{_FECHA} >= (%s::date::timestamp AT TIME ZONE 'America/Mexico_City')")
        params.append(f.desde)
    if f.hasta:
        condiciones.append(f"{_FECHA} < ((%s::date + 1)::timestamp AT TIME ZONE 'America/Mexico_City')")
        params.append(f.hasta)
    where = " AND ".join(condiciones)
    total = con.execute(f"SELECT count(*) AS n {_DESDE} WHERE {where}", params).fetchone()
    # Primero la página y después lo demás: el vínculo se calcula solo para las filas que se devuelven.
    # «En operación» es la misma regla del motor (motor_boletas._en_operacion).
    filas = con.execute(
        f"""
        WITH pagina AS (
            SELECT b.*, {_FECHA} AS fecha, r.preboleta_id, p.comprador_id, p.unidad_negocio_id AS preboleta_unidad_id
            {_DESDE}
             WHERE {where}
             ORDER BY {_FECHA} DESC, b.id DESC
             LIMIT %s OFFSET %s
        )
        SELECT x.id, x.folio, x.unidad_negocio_id, u.nombre AS unidad, x.proveedor_cuenta, x.proveedor_nombre,
               x.placas, x.peso_bruto, x.tara, x.peso_neto, x.estado, x.estado_d365_codigo, x.primera_pesada_at,
               x.segunda_pesada_at, x.requiere_revision, x.preboleta_id, x.comprador_id, x.preboleta_unidad_id,
               i.id AS incidencia_id, i.estado AS incidencia_estado,
               uc.inicio_operacion_at IS NULL OR COALESCE(x.primera_pesada_at < uc.inicio_operacion_at, false)
                   AS fuera_de_operacion
          FROM pagina x
          JOIN core.unidades_negocio u ON u.id = x.unidad_negocio_id
          LEFT JOIN preboletas.unidades_config uc ON uc.unidad_negocio_id = x.unidad_negocio_id
          LEFT JOIN LATERAL (
              SELECT i.id, i.estado
                FROM preboletas.incidencias i
               WHERE i.boleta_id = x.id AND i.tipo = ANY(%s) AND i.estado IN ('pendiente', 'descartada')
               ORDER BY (i.estado = 'pendiente') DESC, i.id DESC
               LIMIT 1
          ) i ON true
         ORDER BY x.fecha DESC, x.id DESC
        """,
        [*params, f.limite, f.desplazamiento, list(TIPOS_CONCILIACION)],
    ).fetchall()
    return [_con_vinculo(usuario, dict(b)) for b in filas], int(total["n"]) if total else 0


def _con_vinculo(usuario: Usuario, b: dict[str, Any]) -> dict[str, Any]:
    preboleta_id: int | None = b["preboleta_id"]
    if preboleta_id is not None:
        vinculo = "ligada"
    elif b["incidencia_estado"] == "pendiente":
        vinculo = "por_conciliar"
    elif b["incidencia_estado"] == "descartada":
        vinculo = "no_relacionada"
    elif b["fuera_de_operacion"]:
        vinculo = "fuera_de_operacion"
    else:
        vinculo = "sin_vincular"
    visible = preboleta_id is not None and usuario.puede_ver_preboleta(b["comprador_id"], b["preboleta_unidad_id"])
    return {
        **b,
        "vinculo": vinculo,
        "preboleta_id": preboleta_id if visible else None,
        "preboleta_folio": folio(preboleta_id) if visible and preboleta_id is not None else None,
        "conciliacion_id": b["incidencia_id"] if preboleta_id is None else None,
    }
