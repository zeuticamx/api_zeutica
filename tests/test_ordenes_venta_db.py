# Migraciones y contador de folio de órdenes de venta (spec 002, T1), con BD falsa.
# El SQL (CREATE/ALTER/FOR UPDATE) NO se ha probado contra un MySQL real.
import pytest

from servicios import ordenes_venta_db as odb


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._fila = None
        self._filas = []

    def execute(self, query, params=None):
        q = " ".join(query.split())
        self.db.ejecutados.append((q, params))
        self._fila, self._filas = None, []
        if q.startswith("CREATE TABLE IF NOT EXISTS"):
            nombre = q.split()[5]
            self.db.tablas.add(nombre)
        elif q.startswith("INSERT IGNORE INTO ordenes_venta_contador"):
            if self.db.contador is None:
                self.db.contador = 0
        elif "FROM information_schema.COLUMNS" in q:
            tabla = params[0]
            self._filas = [(c,) for c in sorted(self.db.columnas.get(tabla, set()))]
        elif q.startswith("ALTER TABLE"):
            partes = q.split()
            tabla = partes[2]
            if partes[3:5] == ["ADD", "COLUMN"]:
                self.db.columnas.setdefault(tabla, set()).add(partes[5])
        elif q.startswith("SELECT ultimo FROM ordenes_venta_contador"):
            self.db.candados += 1 if q.endswith("FOR UPDATE") else 0
            self._fila = (self.db.contador,) if self.db.contador is not None else None
        elif q.startswith("UPDATE ordenes_venta_contador SET ultimo"):
            self.db.contador = params[0]

    def fetchone(self):
        return self._fila

    def fetchall(self):
        return list(self._filas)

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.tablas = set()
        self.columnas = {"crm_interacciones": {"id", "cliente_id"}, "cotizaciones": {"codigo", "seguimiento"}}
        self.contador = None
        self._contador_confirmado = None
        self.candados = 0
        self.ejecutados = []
        self.commits = 0
        self.rollbacks = 0
        self.cerrada = False

    def cursor(self, *a, **k):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self._contador_confirmado = self.contador

    def rollback(self):
        self.rollbacks += 1
        self.contador = self._contador_confirmado

    def close(self):
        self.cerrada = True

    def sqls(self, prefijo):
        return [q for q, _ in self.ejecutados if q.startswith(prefijo)]


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(odb, "get_db_connection", lambda: base)
    return base


# ---------- Migración ----------

def test_crea_tablas_columnas_e_indices(db):
    odb.asegurar_tablas_ordenes()
    assert {"ordenes_venta", "ordenes_venta_contador"} <= db.tablas
    assert "cotizacion_codigo" in db.columnas["crm_interacciones"]
    assert "seguimiento_volcado" in db.columnas["cotizaciones"]
    assert db.commits >= 1 and db.cerrada
    # contador inicializado con una fila en 0
    assert db.contador == 0


def test_ddl_de_ordenes_tiene_las_columnas_y_unicos(db):
    odb.asegurar_tablas_ordenes()
    ddl = next(q for q in db.sqls("CREATE TABLE IF NOT EXISTS ordenes_venta (") if "folio" in q)
    for col in ("folio", "id_ventas", "cotizacion_codigo", "cotizacion_viva", "flete_cotizado",
                "factura_enviada", "factura_enviada_por", "factura_enviada_fecha",
                "entregada_mostrador", "mostrador_por", "mostrador_fecha",
                "historica", "creada_por", "fecha_creada"):
        assert col in ddl, col
    assert "UNIQUE KEY uq_ov_folio (folio)" in ddl
    assert "UNIQUE KEY uq_ov_id_ventas (id_ventas)" in ddl
    assert "UNIQUE KEY uq_ov_cotizacion_viva (cotizacion_viva)" in ddl
    assert "DECIMAL" in ddl


def test_repetir_no_falla_ni_repite_alter(db):
    odb.asegurar_tablas_ordenes()
    alters = len(db.sqls("ALTER TABLE"))
    assert alters >= 2
    db.contador = 7  # el contador ya avanzó: no se reinicia
    odb.asegurar_tablas_ordenes()
    assert len(db.sqls("ALTER TABLE")) == alters
    assert db.contador == 7


def test_si_la_columna_ya_existe_no_hace_alter(db):
    db.columnas["crm_interacciones"].add("cotizacion_codigo")
    db.columnas["cotizaciones"].add("seguimiento_volcado")
    db.columnas["ordenes_venta"] = {"seguimiento_envio", "seguimiento_envio_detalle", "seguimiento_envio_por",
                                    "seguimiento_envio_fecha", "seguimiento_envio_version",
                                    "despachado", "despachado_por", "despachado_fecha"}
    odb.asegurar_tablas_ordenes()
    assert db.sqls("ALTER TABLE") == []


def test_hace_rollback_y_cierra_si_falla(db, monkeypatch):
    def falla(self, query, params=None):
        raise RuntimeError("boom")
    monkeypatch.setattr(FakeCursor, "execute", falla)
    with pytest.raises(RuntimeError):
        odb.asegurar_tablas_ordenes()
    assert db.cerrada


# ---------- Folio ----------

def test_siguiente_folio_incrementa_y_toma_el_candado(db):
    db.contador = 0
    c = db.cursor()
    assert odb.siguiente_folio(c) == "OV-0001"
    assert odb.siguiente_folio(c) == "OV-0002"
    assert db.contador == 2
    assert db.candados == 2
    lecturas = [q for q in db.sqls("SELECT ultimo") if q.endswith("FOR UPDATE")]
    assert len(lecturas) == 2


def test_folio_sin_tope_de_cuatro_digitos(db):
    db.contador = 9999
    assert odb.siguiente_folio(db.cursor()) == "OV-10000"


def test_rollback_no_incrementa_el_contador(db):
    db.contador = 4
    db.commit()
    assert odb.siguiente_folio(db.cursor()) == "OV-0005"
    db.rollback()
    assert db.contador == 4
    assert odb.siguiente_folio(db.cursor()) == "OV-0005"


def test_contador_inexistente_da_error_claro(db):
    db.contador = None
    with pytest.raises(RuntimeError):
        odb.siguiente_folio(db.cursor())


def test_siguiente_folio_acepta_cursor_de_diccionario(db):
    db.contador = 2
    c = db.cursor()
    original = c.fetchone
    c.fetchone = lambda: {"ultimo": original()[0]}
    assert odb.siguiente_folio(c) == "OV-0003"


def test_agrega_columnas_de_seguimiento_de_envio(db):
    odb.asegurar_tablas_ordenes()
    assert "seguimiento_envio" in db.columnas["ordenes_venta"]
    assert "seguimiento_envio_version" in db.columnas["ordenes_venta"]


def test_agrega_columnas_de_despachado(db):
    odb.asegurar_tablas_ordenes()
    for col in ("despachado", "despachado_por", "despachado_fecha"):
        assert col in db.columnas["ordenes_venta"]


def test_guardar_seguimiento_sube_la_version(db):
    c = db.cursor()
    odb.guardar_seguimiento_envio(c, "OV-0001", {"valor": "ENTREGADO", "detalle": None, "por": "ana", "fecha": None})
    sql = db.sqls("UPDATE ordenes_venta SET seguimiento_envio")[0]
    assert "seguimiento_envio_version" in sql and "+ 1" in sql
