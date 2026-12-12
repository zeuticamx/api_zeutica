# Seguimiento de cotizaciones: catálogo cerrado + detalle libre de OTROS. BD falsa, sin MySQL.
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from servicios import cotizacion_seguimiento as cs
from routers import cotizacionesBack


def test_normaliza_catalogo_y_vacio():
    assert cs.normalizar_seguimiento(" pagado ", "ignorado") == ("PAGADO", None)
    assert cs.normalizar_seguimiento("", "x") == (None, None)
    assert cs.normalizar_seguimiento(None, None) == (None, None)
    assert cs.normalizar_seguimiento("otros", " a   b ") == ("OTROS", "a b")


@pytest.mark.parametrize("valor,otros", [("LLAMAR", None), ("OTROS", ""), ("OTROS", "x" * 256)])
def test_invalidos_dan_422(valor, otros):
    with pytest.raises(Exception) as e:
        cs.normalizar_seguimiento(valor, otros)
    assert e.value.status_code == 422


class _Cur:
    def __init__(self, db): self.db, self.rowcount = db, 1
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, q, p=None):
        self.db.ejecutados.append((" ".join(q.split()), p))
        self.rowcount = self.db.filas


class _DB:
    def __init__(self): self.ejecutados, self.filas = [], 1
    def cursor(self): return _Cur(self)
    def commit(self): pass
    def rollback(self): pass
    def close(self): pass


@pytest.fixture
def api(monkeypatch):
    db = _DB()
    monkeypatch.setattr(cotizacionesBack, "get_db_connection", lambda: db)
    monkeypatch.setattr(cotizacionesBack.mov_reg, "registrar_movimiento", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(cotizacionesBack.router)
    return TestClient(app), db


def test_edicion_retirada_da_410_y_no_toca_bd(api):
    # El seguimiento del envío se edita en Órdenes de venta; esta ruta ya no escribe.
    client, db = api
    for cuerpo in ({"codigo_cotizacion": "ZTC-1", "seguimiento": "otros", "seguimiento_otros": "x"},
                   {"codigo_cotizacion": "ZTC-1", "seguimiento": None}):
        assert client.post("/cotizaciones/seguimiento", json=cuerpo).status_code == 410
    assert db.ejecutados == []
