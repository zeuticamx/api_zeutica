# La relación de factura salió de Cotizaciones: POST /relacionFactura responde 410 y no toca la BD.
# El flujo nuevo (PATCH /ordenes-venta/{folio}/factura) se prueba en test_ordenes_venta_router.py.
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import cotizacionesBack


def test_relacion_factura_retirada_da_410_sin_tocar_la_bd(monkeypatch):
    def _no_debe_abrirse():
        raise AssertionError("no debe abrir conexión")
    monkeypatch.setattr(cotizacionesBack, "get_db_connection", _no_debe_abrirse)
    app = FastAPI()
    app.include_router(cotizacionesBack.router)
    r = TestClient(app).post("/relacionFactura", json=[
        {"id": 1, "codigo_cotizacion": "ZTC-1", "relacion_factura": "F-100", "usuario": "ana"}])
    assert r.status_code == 410
    assert "Órdenes de venta" in r.json()["detail"]
