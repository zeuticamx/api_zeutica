# Duplicar cotización con precio vigente: router con una BD falsa en memoria.
# Sin MySQL: el cursor falso interpreta las pocas consultas del endpoint.
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from servicios import cotizacion_service as cs
from servicios.permisos import usuario_autenticado
from routers import cotizacionesBack


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._fila = None
        self._filas = []
        self.lastrowid = 0
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        q = " ".join(query.split())
        self.db.sql.append((q, params))
        self._fila, self._filas, self.rowcount = None, [], 0
        if q.startswith("SELECT * FROM cotizaciones WHERE codigo_cotizacion"):
            self._fila = self.db.cotizaciones.get(params[0])
        elif q.startswith("SELECT * FROM cotizacion_items"):
            self._filas = list(self.db.items.get(params[0], []))
        elif q.startswith("SELECT sku, nombre, precio"):
            self._filas = [p for k, p in self.db.productos.items() if k in params]
        elif q.startswith("SELECT id FROM clientes"):
            self._fila = {"id": params[0]} if params[0] in self.db.clientes else None
        elif q.startswith("SELECT codigo_cotizacion FROM cotizaciones"):
            self._fila = self.db.ultimo or None
        elif q.startswith("INSERT INTO cotizaciones"):
            self.lastrowid = 77
            self.db.inserts.append((q, params))
        elif q.startswith("SELECT nombres, apellido_paterno"):
            self._fila = None

    def executemany(self, query, data):
        self.db.sql.append((" ".join(query.split()), data))
        self.db.detalle = list(data)

    def fetchone(self):
        return self._fila

    def fetchall(self):
        return list(self._filas)

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.cotizaciones = {}
        self.items = {}
        self.productos = {}
        self.clientes = set()
        self.ultimo = {"codigo_cotizacion": "ZTC-100"}
        self.sql = []
        self.inserts = []
        self.detalle = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, *a, **k):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def actualizaciones(self):
        return [(q, p) for q, p in self.sql if q.startswith("UPDATE")]

    def insert_detalle(self):
        return [q for q, _ in self.sql if q.startswith("INSERT INTO cotizacion_items")]


def cot(cliente_id=5, descuento=10, costo_envio=250):
    return {
        "id": 1, "codigo_cotizacion": "ZTC-9", "empresa": "Cliente SA", "atencion": "Ana",
        "email": "ana@x.com", "domicilio": "Calle 1", "telefono": "555", "forma_pago": "03",
        "metodo_pago": "PUE", "comentarios": "nota", "subtotal": 200.0, "costo_envio": costo_envio,
        "total": 522.0, "usuario": "ana", "cliente_id": cliente_id,
        "descuento_porcentaje": descuento,
    }


FILAS = [
    {"id": 10, "cotizacion_id": 1, "sku": "A-1", "nombre_producto": "Viejo", "cantidad": 2,
     "precio_unitario": 100.0, "total_linea": 200.0, "lista_precio": "precio_2"},
]


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    base.cotizaciones = {"ZTC-9": cot()}
    base.items = {1: [dict(f) for f in FILAS]}
    base.productos = {"A-1": {"sku": "A-1", "nombre": "Producto A", "precio": 100.0,
                              "precio_2": 120.0, "precio_3": 140.0, "eliminado": 0}}
    base.clientes = {5}
    monkeypatch.setattr(cotizacionesBack, "get_db_connection", lambda: base)
    monkeypatch.setattr(cotizacionesBack.mov_reg, "registrar_movimiento", lambda *a, **k: bitacora.append(a))
    monkeypatch.setattr(cotizacionesBack, "obtener_nombre_asesor", lambda conn, usuario: "Ana Pérez")
    monkeypatch.setattr(cotizacionesBack, "generar_pdf_cotizacion", lambda cot: b"%PDF-falso")
    monkeypatch.setattr(cotizacionesBack, "send_telegram_alert", _telegram)
    # Para que el INSERT escriba las columnas nuevas del duplicado.
    monkeypatch.setattr(cs, "_COLUMNA_CLIENTE_ID", True)
    monkeypatch.setattr(cs, "_COLUMNA_DESCUENTO_PORCENTAJE", True)
    monkeypatch.setattr(cs, "_COLUMNA_LISTA_PRECIO", True)
    bitacora.clear()
    return base


async def _telegram(*a, **k):
    bitacora.append(("telegram",) + a)


bitacora = []


def cliente(usuario="beto"):
    app = FastAPI()
    app.include_router(cotizacionesBack.router)
    app.dependency_overrides[usuario_autenticado] = lambda: usuario
    return TestClient(app)


def test_simular_devuelve_el_plan_sin_escribir(db):
    r = cliente().post("/cotizaciones/ZTC-9/duplicar?simular=true")
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["simulacion"] is True
    assert cuerpo["items"][0]["precio_anterior"] == 100.0
    assert cuerpo["items"][0]["precio_nuevo"] == 120.0
    assert cuerpo["items"][0]["lista_precio"] == "precio_2"
    assert cuerpo["total"] == 540.56  # 240 - 10 % = 216 + 250 envío + 16 % IVA
    assert db.inserts == [] and db.actualizaciones() == []
    assert not any(q.startswith("INSERT INTO cotizacion_items") for q, _ in db.sql)


def test_simular_es_el_valor_por_defecto(db):
    r = cliente().post("/cotizaciones/ZTC-9/duplicar")
    assert r.status_code == 200 and r.json()["simulacion"] is True
    assert db.inserts == []


def test_duplicar_inserta_con_folio_nuevo_precios_vigentes_y_bitacora(db):
    r = cliente("beto").post("/cotizaciones/ZTC-9/duplicar?simular=false")
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["simulacion"] is False
    assert cuerpo["codigo_cotizacion"] == "ZTC-101" and cuerpo["id"] == 77

    (q, vals), = db.inserts
    columnas = q[q.index("(") + 1:q.index(")")].split(", ")
    fila = dict(zip(columnas, vals))
    assert fila["codigo_cotizacion"] == "ZTC-101"
    assert fila["usuario"] == "beto"            # la copia es de quien duplica
    assert fila["cliente_id"] == 5
    assert fila["descuento_porcentaje"] == 10.0
    assert fila["subtotal"] == 216.0 and fila["total"] == 540.56

    detalle = db.detalle[0]
    assert detalle[4] == 120.0                  # precio vigente de la lista B
    assert detalle[6] == "precio_2"
    assert db.detalle == [(77, "A-1", "Producto A", 2, 120.0, 240.0, "precio_2")]

    assert db.actualizaciones() == []            # la original no se toca
    assert any("Duplicó la cotización ZTC-9 como ZTC-101" in a[1] for a in bitacora if a[0] == "beto")


def test_duplicar_manda_telegram(db, monkeypatch):
    enviados = []
    monkeypatch.setattr(cotizacionesBack, "_avisar_telegram", enviados.append)
    r = cliente().post("/cotizaciones/ZTC-9/duplicar?simular=false")
    assert r.status_code == 200
    assert enviados and "Cotización duplicada" in enviados[0] and "ZTC-101" in enviados[0]


def test_sku_eliminado_se_omite_y_avisa(db):
    db.productos["A-1"]["eliminado"] = 1
    r = cliente().post("/cotizaciones/ZTC-9/duplicar?simular=true")
    cuerpo = r.json()
    assert cuerpo["items"] == [] and cuerpo["omitidas"][0]["sku"] == "A-1"
    assert "eliminado" in cuerpo["omitidas"][0]["motivo"]


def test_todas_omitidas_al_confirmar_da_409_sin_insertar(db):
    db.items[1][0]["sku"] = "NO-EXISTE"
    r = cliente().post("/cotizaciones/ZTC-9/duplicar?simular=false")
    assert r.status_code == 409
    assert db.inserts == [] and "se puede volver a cotizar" in r.json()["detail"]


def test_cliente_eliminado_no_bloquea_y_avisa(db):
    db.clientes = set()
    r = cliente().post("/cotizaciones/ZTC-9/duplicar?simular=true")
    cuerpo = r.json()
    assert r.status_code == 200 and cuerpo["cliente_id"] is None
    assert any("cliente" in a.lower() for a in cuerpo["avisos"])


def test_cotizacion_inexistente_da_404(db):
    r = cliente().post("/cotizaciones/ZTC-404/duplicar")
    assert r.status_code == 404 and db.inserts == []


def test_sin_items_da_409(db):
    db.items[1] = []
    r = cliente().post("/cotizaciones/ZTC-9/duplicar?simular=false")
    assert r.status_code == 409


def test_developer_no_puede_duplicar(db, monkeypatch):
    monkeypatch.setattr(cotizacionesBack, "nivel_usuario", lambda usuario: "developer")
    r = cliente("dev").post("/cotizaciones/ZTC-9/duplicar?simular=false")
    assert r.status_code == 403
    assert db.sql == [] and db.inserts == []
