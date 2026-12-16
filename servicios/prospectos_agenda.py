"""Seguimientos pendientes de prospectos para Mis Seguimientos y el calendario.

Un prospecto tiene UNA acción pendiente: la de su seguimiento más reciente (fecha DESC, id DESC)
siempre que no esté eliminado, no esté cerrado (`seguimiento_cerrado = 0`) y traiga `proxima_fecha`.
Es la misma regla que usa POST /prospectos/{id}/convertir al migrar el historial al CRM.
Los prospectos convertidos (`etapa = 'convertido'`) ya viven en crm_interacciones y no se incluyen.

El SQL se comparte entre GET /crm/agenda y GET /crm/seguimientos (routers/crm.py).
"""
from typing import List, Optional

from servicios import crm_busqueda

_COLUMNAS = """ps.id AS seguimiento_id, p.id AS prospecto_id, p.nombre AS prospecto,
       p.empresa, p.telefono, p.email, p.vendedor, p.etapa,
       ps.tipo, ps.resultado, ps.notas, ps.proxima_accion, ps.proxima_fecha, ps.fecha,
       ps.seguimiento_cerrado"""

_SQL = """
SELECT {columnas}
FROM prospectos_seguimientos ps
JOIN prospectos p ON p.id = ps.prospecto_id
WHERE p.eliminado = 0 AND p.etapa <> 'convertido'
  AND ps.eliminado = 0 AND ps.seguimiento_cerrado = 0 AND ps.proxima_fecha IS NOT NULL
  AND ps.id = (
      SELECT ps2.id FROM prospectos_seguimientos ps2
      WHERE ps2.prospecto_id = ps.prospecto_id AND ps2.eliminado = 0
      ORDER BY ps2.fecha DESC, ps2.id DESC LIMIT 1
  )
  {extra}
ORDER BY ps.proxima_fecha, ps.id
"""


def pendientes(
    cursor,
    vendedor: Optional[str] = None,
    tipos: Optional[List[str]] = None,
    desde=None,
    hasta=None,
    q: Optional[str] = None,
):
    """Filas de seguimientos pendientes de prospectos (no eliminados, no convertidos).

    vendedor: dueño del prospecto · tipos: lista de tipos de seguimiento · desde/hasta: rango de
    proxima_fecha (inclusive) · q: búsqueda de texto (nombre, empresa, próxima acción, notas,
    teléfono, email)."""
    where: list = []
    params: list = []
    if vendedor:
        where.append("p.vendedor = %s")
        params.append(vendedor)
    if tipos:
        where.append("ps.tipo IN (" + ", ".join(["%s"] * len(tipos)) + ")")
        params += list(tipos)
    if desde is not None:
        where.append("ps.proxima_fecha >= %s")
        params.append(desde)
    if hasta is not None:
        where.append("ps.proxima_fecha <= %s")
        params.append(hasta)
    busqueda = crm_busqueda.fragmento_busqueda(
        q, ["p.nombre", "p.empresa", "ps.proxima_accion", "ps.notas", "CAST(p.telefono AS CHAR)", "p.email"])
    if busqueda:
        where.append(busqueda[0])
        params += busqueda[1]
    extra = ("AND " + " AND ".join(where)) if where else ""
    cursor.execute(_SQL.format(columnas=_COLUMNAS, extra=extra), tuple(params))
    return cursor.fetchall()
