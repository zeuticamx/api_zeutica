# Devoluciones con reingreso: las piezas regresan también a la tarjeta «Oficina» del SKU.
import asyncio

from routers import productos


class Cursor:
    def __init__(self, tarjetas):
        self.tarjetas, self.sql, self.rowcount, self._res = tarjetas, [], 1, []

    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        if sql.startswith("SELECT stock_bodega"):
            self._res = [{"stock_bodega": 5}]
        elif "FROM stock_ubicacion" in sql:
            self._res = list(self.tarjetas)

    def fetchone(self):
        return self._res[0] if self._res else None

    def fetchall(self):
        return self._res

    def close(self):
        pass


class Conn:
    def __init__(self, cursor):
        self.c, self.commits = cursor, 0

    def cursor(self, **kw):
        return self.c

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def devolver(monkeypatch, tarjetas, reingreso=True):
    cursor = Cursor(tarjetas)
    conn = Conn(cursor)
    bitacora = []

    async def sin_telegram(*a, **kw):
        pass

    monkeypatch.setattr(productos, "get_db_connection", lambda: conn)
    monkeypatch.setattr(productos.mov_reg, "registrar_movimiento", lambda *a: bitacora.append(a[1]))
    monkeypatch.setattr(productos, "send_telegram_alert", sin_telegram)
    datos = productos.DevolucionSchema(sku="GEL", producto="Gel", cantidad=3, plataforma="Amazon",
                                       reingreso=reingreso, usuario="ana")
    respuesta = asyncio.run(productos.registrar_devolucion("GEL", datos))
    escrituras = [(s, p) for s, p in cursor.sql if "stock_ubicacion" in s and not s.startswith("SELECT")]
    return respuesta, escrituras, conn, bitacora


def test_suma_a_la_oficina_mas_antigua_aunque_este_mal_escrita(monkeypatch):
    tarjetas = [{"id": 1, "warehouse_id": "A1", "cantidad": 9},
                {"id": 4, "warehouse_id": "0FIC1NA ", "cantidad": -1},
                {"id": 7, "warehouse_id": "Oficina", "cantidad": 8}]
    respuesta, escrituras, conn, bitacora = devolver(monkeypatch, tarjetas)
    assert escrituras == [("UPDATE stock_ubicacion SET cantidad = %s WHERE id = %s", (2, 4))]
    assert respuesta["oficina"]["nuevo"] == 2 and not respuesta["oficina"]["creada"]
    assert conn.commits == 1 and "Oficina -1->2" in bitacora[0]


def test_crea_la_tarjeta_si_no_existe(monkeypatch):
    respuesta, escrituras, _, bitacora = devolver(monkeypatch, [{"id": 1, "warehouse_id": "A1", "cantidad": 1}])
    assert len(escrituras) == 1 and escrituras[0][0].startswith("INSERT INTO stock_ubicacion")
    assert escrituras[0][1] == ("GEL", "Oficina", 3)
    assert respuesta["oficina"]["creada"] and "tarjeta creada" in bitacora[0]


def test_sin_reingreso_no_toca_tarjetas(monkeypatch):
    respuesta, escrituras, _, _ = devolver(monkeypatch, [], reingreso=False)
    assert escrituras == [] and respuesta["oficina"] is None
