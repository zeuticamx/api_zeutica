from servicios import ventas_sin_descontar_db as db
from servicios import ventas_sin_descontar_logica as logica


def test_armar_grupos_conserva_codigo_crudo_y_prioriza_multiplicador_real():
    r = logica.armar_grupos([
        {"id": 1, "origen": "amazon", "codigo_origen": "X_4", "id_venta": "A1",
         "unidades": 2, "multiplicador": 1, "piezas": 2, "historica": 1,
         "fecha_venta": "2026-12-01"},
        {"id": 2, "origen": "amazon", "codigo_origen": "X_4", "id_venta": "A2",
         "unidades": 2, "multiplicador": 4, "piezas": 8, "historica": 0,
         "fecha_venta": "2026-12-02"},
        {"id": 3, "origen": "amazon", "codigo_origen": "x_4", "id_venta": "A3",
         "unidades": 1, "multiplicador": 4, "piezas": 4, "historica": 0,
         "fecha_venta": "2026-12-03"},
    ])
    assert r["total_grupos"] == 2
    g = next(x for x in r["grupos"] if x["codigo_origen"] == "X_4")
    assert g["piezas"] == 10 and g["multiplicador"] == 4
    assert g["historica"] is True and len(g["ids"]) == 2


class CursorRegistro:
    def __init__(self, ya_pendientes=()):
        self.ya_pendientes = list(ya_pendientes)
        self.rowcount = 0
        self.insertadas = []
        self.query = ""

    def execute(self, query, params=None):
        self.query = query
        if query.startswith("INSERT IGNORE INTO ventas_sin_sku_incidencias"):
            self.insertadas.append(params)
            self.rowcount = 1 if params[2] not in self.ya_pendientes else 0
        else:
            self.rowcount = 0

    def fetchall(self):
        if "SELECT DISTINCT codigo_origen" in self.query:
            return [(x,) for x in self.ya_pendientes]
        return []


def test_registrar_incidencias_idempotente_y_agrupa_por_codigo_crudo():
    cur = CursorRegistro(["ABC_2"])
    items = [
        {"id_venta": "1", "codigo_origen": "ABC_2", "sku_venta": "ABC_2",
         "unidades": 1, "multiplicador": 2, "piezas": 2},
        {"id_venta": "2", "codigo_origen": "abc_3", "sku_venta": "abc_3",
         "unidades": 1, "multiplicador": 3, "piezas": 3},
    ]
    r = db.registrar_incidencias(cur, "amazon", items)
    assert r == {"insertadas": 1, "grupos_nuevos": ["abc_3"]}
    assert cur.insertadas[0][2] == "ABC_2"
    assert cur.insertadas[1][2] == "abc_3"


def test_registrar_y_validar_venta_sin_codigo_externo():
    cur = CursorRegistro()
    r = db.registrar_incidencias(cur, "amazon", [{
        "id_venta": "A1", "codigo_origen": "", "sku_venta": "",
        "unidades": 1, "multiplicador": 1, "piezas": 1,
    }])
    assert r == {"insertadas": 1, "grupos_nuevos": [""]}
    assert db._validar_grupo("amazon", "", [1]) == ("amazon", "", [1])


class CursorTransaccion:
    def __init__(self, incidencias):
        self.incidencias = incidencias
        self.query = ""
        self.params = None
        self.rowcount = 1
        self.ejecutados = []

    def execute(self, query, params=None):
        self.query = " ".join(query.split())
        self.params = params
        self.ejecutados.append((self.query, params))
        self.rowcount = 1

    def fetchall(self):
        if "FROM ventas_sin_sku_incidencias" in self.query and "estado = 'pendiente'" in self.query:
            return self.incidencias
        return []

    def fetchone(self):
        if "FROM productos" in self.query:
            return {"sku": "SKU-REAL", "nombre": "Producto real", "stock_bodega": 2, "costo_total": 5}
        if "FROM ventasRegistro" in self.query:
            sku = self.params[1]
            if sku == "EXTERNO":
                return {"id": 70, "sku": "EXTERNO", "cantidad": 3, "precio": 40, "inventario_descontado": 0}
            return None
        return None

    def close(self):
        pass


class ConnTransaccion:
    def __init__(self, cur):
        self.cur = cur
        self.committed = False
        self.rolled_back = False

    def cursor(self, **kwargs):
        return self.cur

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def _inc(historica=0):
    return {"id": 4, "origen": "amazon", "id_venta": "A1", "codigo_origen": "EXTERNO",
            "sku_venta": "EXTERNO", "producto": "Producto", "unidades": 3,
            "multiplicador": 1, "piezas": 3, "fecha_venta": "2026-12-01",
            "historica": historica}


def test_preview_muestra_stock_negativo_sin_escribir(monkeypatch):
    cur = CursorTransaccion([_inc()])
    conn = ConnTransaccion(cur)
    monkeypatch.setattr(db, "get_db_connection", lambda: conn)
    r = db.previsualizar_grupo("amazon", "EXTERNO", "SKU-REAL", [4])
    assert r["stock_actual"] == 2 and r["stock_resultante"] == -1
    assert r["stock_negativo"] is True and r["lineas"][0]["piezas_a_descontar"] == 3
    assert not conn.committed and not conn.rolled_back
    assert not any(q.startswith("UPDATE ") for q, _ in cur.ejecutados)


def test_aprobar_reclasifica_marca_y_descuenta_piezas(monkeypatch):
    cur = CursorTransaccion([_inc()])
    conn = ConnTransaccion(cur)
    monkeypatch.setattr(db, "get_db_connection", lambda: conn)
    from servicios import mov_reg, ubicacion_oficina
    monkeypatch.setattr(mov_reg, "registrar_movimiento", lambda *a, **k: None)
    monkeypatch.setattr(ubicacion_oficina, "descontar_oficina", lambda *a, **k: None)
    resultado = db.aprobar_grupo("amazon", "EXTERNO", "SKU-REAL", [4], "ventas1")
    assert conn.committed and not conn.rolled_back
    assert resultado["piezas_descontadas"] == 3 and resultado["stock_nuevo"] == -1
    assert any("SET sku = %s, cantidad = %s" in q for q, _ in cur.ejecutados)
    assert any("UPDATE productos SET stock_bodega" in q for q, _ in cur.ejecutados)
    assert any("SET estado = 'aplicada'" in q for q, _ in cur.ejecutados)


def test_aprobar_rechaza_stock_cambiado_desde_preview(monkeypatch):
    cur = CursorTransaccion([_inc()])
    conn = ConnTransaccion(cur)
    monkeypatch.setattr(db, "get_db_connection", lambda: conn)
    try:
        db.aprobar_grupo("amazon", "EXTERNO", "SKU-REAL", [4], "ventas1", stock_esperado=1)
        assert False, "debió pedir una vista previa nueva"
    except db.ErrorVentasSinDescontar as err:
        assert err.status_code == 409 and "stock cambió" in err.detail
    assert conn.rolled_back and not conn.committed
    assert not any(q.startswith("UPDATE ") for q, _ in cur.ejecutados)


def test_historico_con_flag_legacy_sigue_descontandose_al_aprobar():
    class C:
        def execute(self, *args):
            pass

        def fetchone(self):
            return {"id": 1, "sku": "EXTERNO", "cantidad": 3,
                    "precio": 40, "inventario_descontado": 1}

    plan = db._plan_incidencia(C(), _inc(historica=1), "SKU-REAL")
    assert plan["a_descontar"] == 3 and not plan["ya_descontada"]


def test_barrido_historico_inserta_piezas_sin_aplicar_multiplicador(monkeypatch):
    class Cur:
        rowcount = 1
        def __init__(self): self.query = ""; self.params = None; self.writes = []; self.queries = []
        def execute(self, q, p=None):
            self.query, self.params = " ".join(q.split()), p
            self.queries.append(self.query)
            if q.lstrip().startswith("INSERT"):
                self.writes.append((self.query, p))
        def fetchone(self): return None
        def fetchall(self):
            if "FROM ventasRegistro v" in self.query:
                return [{"plataforma": "amazon", "id_ventas": "A1", "sku": "OLD_4",
                         "producto": "Histórico", "cantidad": 12, "fecha": "2026-12-01"}]
            return []
        def close(self): pass

    class Conn(ConnTransaccion):
        def __init__(self, cur):
            super().__init__(cur)

    cur = Cur()
    conn = Conn(cur)
    monkeypatch.setattr(db, "get_db_connection", lambda: conn)
    r = db.ejecutar_barrido_historico_si_falta()
    assert r == {"ya_ejecutado": False, "insertadas": 1}
    query, values = next((q, p) for q, p in cur.writes if "ventas_sin_sku_incidencias" in q)
    assert any("COALESCE(v.es_full, 0) = 0" in q for q in cur.queries)
    assert values[0:4] == ("amazon", "A1", "OLD_4", "OLD_4")
    assert values[5:7] == (12, 12) and values[-1] == "2026-12-01"
    assert "multiplicador, piezas, fecha_venta, estado, historica" in query
    assert "VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,'pendiente',1)" in query
