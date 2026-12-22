# Hoja de inventario físico en PDF: lógica pura y ruta (BD falsa).
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import productos
from servicios.hoja_inventario_logica import SIN_UBICACION, armar_hoja, orden_natural
from servicios.pdf_inventario import generar_pdf_inventario
from servicios.permisos import usuario_autenticado

CATALOGO = [
    {"sku": "BOLECO17", "nombre": "Bolsa Eco", "stock_bodega": 100, "eliminado": 0},
    {"sku": "GEL", "nombre": "Gel", "stock_bodega": 3, "eliminado": 0},
    {"sku": "NUEVO", "nombre": "Sin tarjetas", "stock_bodega": 0, "eliminado": None},
    {"sku": "VIEJO", "nombre": "Borrado", "stock_bodega": 0, "eliminado": 1},
]


def _t(sku, ubicacion, cantidad, cama=0):
    return {"sku": sku, "warehouse_id": ubicacion, "cama": cama, "cantidad": cantidad}


TARJETAS = [
    _t("BOLECO17", "A10", 1), _t("BOLECO17", "A2", 3), _t("BOLECO17", "Oficina", 0),
    _t("GEL", " a2 ", 0), _t("GEL", "0ficina", -2), _t("NUEVO", "OFICINA", 0),
    _t("VIEJO", "A2", 5), _t("HUERFANO", "B1", 4),
]


def _armar(**kw):
    return armar_hoja(CATALOGO, TARJETAS, productos.multiplo_ubicacion, **kw)


def test_orden_natural():
    assert sorted(["A10", "A2", "10", "A-1", "b1"], key=orden_natural) == ["10", "A2", "A10", "A-1", "b1"]


def test_por_sku_con_reglas():
    bloques = {b["titulo"]: b for b in _armar()}
    assert set(bloques) == {"BOLECO17", "GEL", "NUEVO", "HUERFANO"}  # eliminado fuera, huérfano dentro
    bol = bloques["BOLECO17"]["filas"]
    assert [(f["ubicacion"], f["piezas"]) for f in bol] == [("A2", 60), ("A10", 20)]  # Oficina en 0 oculta
    gel = bloques["GEL"]["filas"]
    assert [(f["ubicacion"], f["cantidad"], f["piezas"]) for f in gel] == [("a2", 0, 0), ("Oficina", -2, -2)]
    assert bloques["NUEVO"]["filas"][0]["ubicacion"] == SIN_UBICACION
    assert bloques["NUEVO"]["filas"][0]["cantidad"] is None


def test_filtro_de_skus_ignora_mayusculas_y_excluye_huerfanos():
    assert [b["titulo"] for b in _armar(skus=[" gel ", "VIEJO"])] == ["GEL"]


def test_por_ubicacion_junta_variantes_y_deja_sin_ubicacion_al_final():
    grupos = _armar(agrupar="ubicacion")
    assert [g["titulo"].lower() for g in grupos] == ["a2", "a10", "b1", "oficina", SIN_UBICACION.lower()]
    assert [f["sku"] for f in grupos[0]["filas"]] == ["BOLECO17", "GEL"]


@pytest.mark.parametrize("agrupar,ciego", [("sku", False), ("sku", True), ("ubicacion", False)])
def test_pdf_de_varias_paginas(agrupar, ciego):
    catalogo = [{"sku": f"S{i}", "nombre": "Nombre largo — ñ " * 8, "stock_bodega": i, "eliminado": 0}
                for i in range(80)]
    tarjetas = [_t("S0", f"C{n}", n) for n in range(100)]  # un bloque más alto que la hoja
    bloques = armar_hoja(catalogo, tarjetas, productos.multiplo_ubicacion, agrupar=agrupar)
    pdf = generar_pdf_inventario(bloques, fecha="01/01/2026 10:00", usuario="ana",
                                 agrupar=agrupar, ciego=ciego, filtros="Categoría: X")
    assert pdf.startswith(b"%PDF")
    assert pdf.count(b"/Type /Page\n") > 1


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.filas = []

    def execute(self, query, params=None):
        self.db.ejecutados.append(query)
        self.filas = CATALOGO if "FROM productos" in query else TARJETAS

    def fetchall(self):
        return [dict(f) for f in self.filas]

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.ejecutados = []

    def cursor(self, dictionary=False):
        return FakeCursor(self)

    def close(self):
        pass


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(productos, "get_db_connection", lambda: base)
    return base


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(productos.router)
    app.dependency_overrides[usuario_autenticado] = lambda: "ana"
    return TestClient(app)


def test_ruta_entrega_pdf_y_solo_lee(client, db):
    r = client.post("/inventario/hoja-conteo", json={})
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert "inventario-fisico-" in r.headers["content-disposition"]
    assert r.content.startswith(b"%PDF")
    assert all(q.startswith("SELECT") for q in db.ejecutados)


def test_ruta_sin_coincidencias_da_404(client, db):
    assert client.post("/inventario/hoja-conteo", json={"skus": ["NADA"]}).status_code == 404


@pytest.mark.parametrize("cuerpo", [{"skus": []}, {"agrupar": "otro"}, {"filtros": "x" * 201}])
def test_ruta_valida_el_cuerpo(client, db, cuerpo):
    assert client.post("/inventario/hoja-conteo", json=cuerpo).status_code == 422
    assert db.ejecutados == []
