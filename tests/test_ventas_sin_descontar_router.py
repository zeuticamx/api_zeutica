from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import ventas_sin_descontar as router
from servicios.permisos import usuario_autenticado


class CursorNivel:
    def __init__(self, nivel):
        self.nivel = nivel

    def execute(self, *args):
        pass

    def fetchone(self):
        return (self.nivel,)

    def close(self):
        pass


class ConexionNivel:
    def __init__(self, nivel):
        self.cur = CursorNivel(nivel)

    def cursor(self):
        return self.cur

    def close(self):
        pass


def cliente(usuario="ventas1"):
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[usuario_autenticado] = lambda: usuario
    return TestClient(app)


def test_lecturas_devuelven_grupos_y_equivalencias(monkeypatch):
    monkeypatch.setattr(router.db, "listar_grupos", lambda: {"grupos": [{"codigo_origen": "X"}]})
    monkeypatch.setattr(router.db, "listar_equivalencias", lambda: [{"codigo_origen": "X"}])
    c = cliente()
    assert c.get("/ventas-sin-descontar").json()["grupos"][0]["codigo_origen"] == "X"
    assert c.get("/ventas-sin-descontar/equivalencias").json()[0]["codigo_origen"] == "X"


def test_developer_puede_previsualizar_pero_no_aprobar(monkeypatch):
    monkeypatch.setattr(router, "get_db_connection", lambda: ConexionNivel("developer"))
    monkeypatch.setattr(router.db, "previsualizar_grupo", lambda *a: {"stock_resultante": -2})
    llamado = []
    monkeypatch.setattr(router.db, "aprobar_grupo", lambda *a: llamado.append(a))
    c = cliente("dev")
    payload = {"origen": "amazon", "codigo_origen": "RAW", "sku_destino": "SKU", "ids": [1]}
    assert c.post("/ventas-sin-descontar/preview", json=payload).status_code == 200
    r = c.post("/ventas-sin-descontar/aprobar", json=payload)
    assert r.status_code == 403 and not llamado


def test_usuario_ventas_puede_aprobar_con_actor_de_sesion(monkeypatch):
    monkeypatch.setattr(router, "get_db_connection", lambda: ConexionNivel("ventas"))
    monkeypatch.setattr(router.db, "aprobar_grupo", lambda *a: {
        "piezas_descontadas": 3, "sku_destino": "SKU", "cambios_oficina": [],
    })

    async def procesar(*args):
        return None

    from servicios import ubicacion_oficina
    monkeypatch.setattr(ubicacion_oficina, "procesar_cambios", procesar)
    c = cliente("ventas1")
    payload = {"origen": "amazon", "codigo_origen": "RAW", "sku_destino": "SKU", "ids": [1]}
    r = c.post("/ventas-sin-descontar/aprobar", json=payload)
    assert r.status_code == 200
    assert r.json()["piezas_descontadas"] == 3


def test_payload_rechaza_ids_vacios():
    c = cliente()
    r = c.post("/ventas-sin-descontar/aprobar", json={
        "origen": "amazon", "codigo_origen": "RAW", "sku_destino": "SKU", "ids": [],
    })
    assert r.status_code == 422
