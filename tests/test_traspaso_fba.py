# Tests de POST /traspaso/fba (baja a Amazon FBA, igual que Mercado Libre FULL pero con
# almacen='FBA'): valida stock, deja historial y avisa; no toca stock_fba ni stock_clean.
import copy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import traspaso


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._resultado = []
        self.rowcount = 0
        self.lastrowid = 0

    def execute(self, query, params=None):
        q = " ".join(query.split())
        db = self.db
        db.ejecutados.append((q, params))
        self._resultado, self.rowcount = [], 0
        if q.startswith("SELECT stock_bodega FROM productos WHERE sku"):
            sku = params[0]
            p = db.productos.get(sku)
            self._resultado = [{"stock_bodega": p["stock_bodega"]}] if p and not p.get("eliminado") else []
        elif q.startswith("UPDATE productos SET stock_bodega = stock_bodega - %s"):
            cantidad, sku, minimo = params
            p = db.productos.get(sku)
            if p and not p.get("eliminado") and (p["stock_bodega"] or 0) >= minimo:
                p["stock_bodega"] -= cantidad
                self.rowcount = 1
        elif q.startswith("INSERT INTO stock_actual (sku, cantidad, usuario, almacen)"):
            sku, cantidad, usuario, almacen = params
            db.pendientes.append({"sku": sku, "cantidad": cantidad, "almacen": almacen, "usuario": usuario})
            self.lastrowid = len(db.movimientos) + len(db.pendientes)
        elif q.startswith("SELECT id, warehouse_id, cantidad FROM stock_ubicacion WHERE sku"):
            self._resultado = [dict(t) for t in db.tarjetas if t["sku"] == params[0]]
        elif q.startswith("UPDATE stock_ubicacion SET cantidad"):
            next(t for t in db.tarjetas if t["id"] == params[1])["cantidad"] = params[0]
        elif q.startswith("INSERT INTO traspasos_piso"):
            db.rastro.append(params)

    def fetchone(self):
        return self._resultado[0] if self._resultado else None

    def fetchall(self):
        return list(self._resultado)

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.productos = {
            "A": {"stock_bodega": 10, "stock_fba": 3, "stock_clean": 2, "eliminado": 0},
            "B": {"stock_bodega": 5, "stock_fba": 0, "stock_clean": 0, "eliminado": 0},
        }
        self.inicial = copy.deepcopy(self.productos)
        self.tarjetas = [
            {"id": 1, "sku": "A", "warehouse_id": "Piso FULL", "cantidad": 100},
            {"id": 2, "sku": "A", "warehouse_id": "PISOfba", "cantidad": 100},
            {"id": 3, "sku": "B", "warehouse_id": "pisofull", "cantidad": 100},
            {"id": 4, "sku": "B", "warehouse_id": "piso fba", "cantidad": 100},
        ]
        self.tarjetas_inicial = copy.deepcopy(self.tarjetas)
        self.rastro = []
        self.movimientos = []
        self.pendientes = []
        self.ejecutados = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, dictionary=False):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self.movimientos.extend(self.pendientes)
        self.pendientes = []
        self.inicial = copy.deepcopy(self.productos)
        self.tarjetas_inicial = copy.deepcopy(self.tarjetas)

    def rollback(self):
        self.rollbacks += 1
        self.productos = copy.deepcopy(self.inicial)
        self.tarjetas = copy.deepcopy(self.tarjetas_inicial)
        self.pendientes = []

    def close(self):
        pass


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(traspaso, "get_db_connection", lambda: base)
    bitacora, avisos = [], []
    monkeypatch.setattr(traspaso.mov_reg, "registrar_movimiento", lambda *a, **k: bitacora.append(a))

    async def _aviso(mensaje):
        avisos.append(mensaje)
    monkeypatch.setattr(traspaso, "send_telegram_alert", _aviso)
    base.bitacora, base.avisos = bitacora, avisos
    return base


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(traspaso.router)
    return TestClient(app)


def lote(*movs, usuario="ana"):
    return {"usuario": usuario, "movimientos": [{"sku": s, "stock_bodega": n} for s, n in movs]}


def test_fba_baja_stock_bodega_y_registra_almacen_fba(client, db):
    r = client.post("/traspaso/fba", json=lote(("A", 4)))
    assert r.status_code == 200
    assert db.productos["A"]["stock_bodega"] == 6
    # Es una baja de producto: no mueve stock_fba ni stock_clean.
    assert db.productos["A"]["stock_fba"] == 3 and db.productos["A"]["stock_clean"] == 2
    assert db.movimientos == [{"sku": "A", "cantidad": -4, "almacen": "FBA", "usuario": "ana"}]
    assert db.commits == 1
    assert db.bitacora and "Amazon FBA" in db.bitacora[0][1] and "(almacen FBA)" in db.bitacora[0][1]
    assert len(db.avisos) == 1 and "Amazon FBA" in db.avisos[0] and "<b>Almacén:</b> FBA" in db.avisos[0]


def test_baja_full_sigue_con_almacen_baja(client, db):
    r = client.post("/traspaso", json=lote(("A", 3)))
    assert r.status_code == 200
    assert db.productos["A"]["stock_bodega"] == 7 and db.productos["A"]["stock_fba"] == 3
    assert db.movimientos == [{"sku": "A", "cantidad": -3, "almacen": "BAJA", "usuario": "ana"}]
    assert "ex-FULL" in db.avisos[0] and "<b>Almacén:</b> BAJA" in db.avisos[0]


def test_fba_stock_insuficiente_da_400_sin_cambios(client, db):
    r = client.post("/traspaso/fba", json=lote(("A", 11)))
    assert r.status_code == 400 and "Disponible: 10" in r.json()["detail"]
    assert db.productos["A"]["stock_bodega"] == 10
    assert db.movimientos == [] and db.commits == 0 and db.rollbacks >= 1 and db.avisos == []


def test_fba_sku_inexistente_o_eliminado_da_404(client, db):
    assert client.post("/traspaso/fba", json=lote(("ZZZ", 1))).status_code == 404
    db.productos["A"]["eliminado"] = 1
    assert client.post("/traspaso/fba", json=lote(("A", 1))).status_code == 404
    assert db.productos["A"]["stock_bodega"] == 10 and db.movimientos == [] and db.commits == 0


def test_fba_sku_repetido_da_422_sin_tocar_bd(client, db):
    r = client.post("/traspaso/fba", json=lote(("A", 1), ("A", 2)))
    assert r.status_code == 422 and "repetido" in r.json()["detail"]
    assert db.ejecutados == [] and db.commits == 0


def test_fba_lote_es_atomico_si_el_segundo_falla(client, db):
    r = client.post("/traspaso/fba", json=lote(("A", 4), ("B", 6)))
    assert r.status_code == 400 and "SKU B" in r.json()["detail"]
    assert db.productos["A"]["stock_bodega"] == 10 and db.productos["B"]["stock_bodega"] == 5
    assert db.movimientos == [] and db.commits == 0 and db.avisos == []


def test_fba_varios_skus_ok(client, db):
    r = client.post("/traspaso/fba", json=lote(("B", 2), ("A", 4)))
    assert r.status_code == 200
    assert db.productos["A"]["stock_bodega"] == 6 and db.productos["B"]["stock_bodega"] == 3
    assert [m["sku"] for m in db.movimientos] == ["A", "B"]
    assert all(m["almacen"] == "FBA" and m["cantidad"] < 0 for m in db.movimientos)


# ---------- Tarjetas Piso FULL / Piso FBA ----------

def cantidades(db, sku):
    return [t["cantidad"] for t in db.tarjetas if t["sku"] == sku]


def test_cada_destino_descuenta_solo_su_tarjeta(client, db):
    assert client.post("/traspaso", json=lote(("A", 3))).status_code == 200
    assert cantidades(db, "A") == [97, 100]
    assert client.post("/traspaso/fba", json=lote(("A", 2))).status_code == 200
    assert cantidades(db, "A") == [97, 98]
    assert db.rastro == [(1, 1, "Piso FULL", "A", 3), (2, 2, "PISOfba", "A", 2)]


def test_tarjeta_insuficiente_no_registra_nada_del_lote(client, db):
    db.tarjetas[2]["cantidad"] = 1   # B en Piso FULL
    db.tarjetas_inicial = copy.deepcopy(db.tarjetas)
    r = client.post("/traspaso", json=lote(("A", 2), ("B", 5)))
    assert r.status_code == 400
    assert "Piso FULL» tiene 1 piezas y el traspaso es de 5 (faltan 4)" in r.json()["detail"]
    assert db.productos["A"]["stock_bodega"] == 10 and cantidades(db, "A") == [100, 100]
    assert db.movimientos == [] and db.commits == 0 and db.avisos == []


def test_sin_tarjeta_de_piso_se_rechaza(client, db):
    db.tarjetas = [t for t in db.tarjetas if t["sku"] != "A"]
    db.tarjetas_inicial = copy.deepcopy(db.tarjetas)
    r = client.post("/traspaso/fba", json=lote(("A", 1)))
    assert r.status_code == 400 and "no tiene tarjeta «Piso FBA»" in r.json()["detail"]
    assert db.productos["A"]["stock_bodega"] == 10 and db.movimientos == []
