# Próxima acción por folio en GET /consulta/cotizacion (spec 002, T4): solo el armado,
# con cursor falso; «hoy» entra por parámetro.
from datetime import date, datetime

import mysql.connector

from routers import cotizacionesBack as cb

HOY = date(2026, 12, 6)


class Cursor:
    def __init__(self, filas=None, error=None):
        self.filas, self.error = filas or [], error

    def execute(self, q, p=None):
        if self.error:
            raise self.error

    def fetchall(self):
        return self.filas


def _fila(id, folio, fecha, accion, cuando):
    return {"id": id, "cotizacion_codigo": folio, "fecha": datetime(2026, 12, fecha), "proxima_accion": accion,
            "proxima_fecha": cuando, "seguimiento_cerrado": 0}


def test_agrega_proxima_accion_por_folio_con_vencida():
    cots = [{"codigo_cotizacion": "ZTC-1"}, {"codigo_cotizacion": "ZTC-2"}, {"codigo_cotizacion": "ZTC-3"}]
    filas = [
        _fila(1, "ZTC-1", 1, "Llamar", date(2026, 12, 5)),   # vencida
        _fila(2, "ZTC-2", 2, "Enviar", date(2026, 12, 6)),   # hoy: no vencida
    ]
    cb._agregar_proxima_accion(Cursor(filas), cots, HOY)
    assert (cots[0]["proxima_accion"], cots[0]["proxima_fecha"], cots[0]["proxima_vencida"]) == ("Llamar", "2026-12-05", True)
    assert cots[1]["proxima_vencida"] is False and cots[1]["proxima_fecha"] == "2026-12-06"
    assert (cots[2]["proxima_accion"], cots[2]["proxima_fecha"], cots[2]["proxima_vencida"]) == (None, None, False)


def test_consulta_cotizacion_devuelve_cliente_id(monkeypatch):
    # GET /consulta/cotizacion expone cliente_id (NULL en históricas sin ligar).
    import asyncio

    base = {"id": 1, "codigo_cotizacion": "ZTC-1", "relacion_factura": None, "metodo_pago": None,
            "forma_pago": None, "fecha_pago": None, "empresa": "ACME", "fecha": datetime(2026, 12, 1),
            "subtotal": 1, "total": 1, "firma_envio": None, "vendido": 0, "seguimiento": None,
            "seguimiento_otros": None, "fecha_vencimiento": None, "usuario": "ana", "cancelada": 0,
            "fecha_cancelada": None, "cancelada_por": None, "motivo_cancelacion": None,
            "nombre_producto": "X"}
    filas = [dict(base, cliente_id=7), dict(base, id=2, codigo_cotizacion="ZTC-2", cliente_id=None)]
    sql = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, q, p=None): sql.append(q)
        def fetchall(self): return filas if len(sql) == 1 else []

    class Con:
        def cursor(self, **k): return Cur()
        def close(self): pass

    monkeypatch.setattr(cb, "get_db_connection", lambda: Con())
    r = asyncio.run(cb.consulta_cotizacion())
    por_id = {c["id"]: c["cliente_id"] for c in r["cotizaciones"]}
    assert por_id == {1: 7, 2: None}
    assert "c.cliente_id" in sql[0]


def test_si_la_consulta_falla_no_rompe_el_listado():
    cots = [{"codigo_cotizacion": "ZTC-1"}]
    cb._agregar_proxima_accion(Cursor(error=mysql.connector.Error("sin columna")), cots, HOY)
    assert cots[0]["proxima_accion"] is None and cots[0]["proxima_vencida"] is False
