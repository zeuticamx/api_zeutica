# Marca de vendida y reapertura de cotizaciones (spec 002, T3), con BD falsa.
# El FOR UPDATE y el UPDATE de cotizacion_viva NO se han probado contra un MySQL real.
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import cotizacionesBack
from servicios import ordenes_venta_db as odb
from servicios.permisos import requerir_gerencia, usuario_autenticado


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._fila = None
        self._filas = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        q = " ".join(query.split())
        self.db.ejecutados.append((q, params))
        self._fila, self._filas, self.rowcount = None, [], 0
        if q.startswith("SELECT usuario, COALESCE(vendido, 0) AS vendido"):
            self._fila = self.db.cotizaciones.get(params[0])
        elif q.startswith("SELECT COALESCE(cancelada, 0) AS cancelada FROM cotizaciones"):
            fila = self.db.cotizaciones.get(params[0])
            self._filas = [{"cancelada": fila["cancelada"]}] if fila else []
        elif q.startswith("SELECT 1 FROM ordenes_venta o"):
            self._filas = [{"1": 1}] if params[0] in self.db.con_orden_activa else []
        elif q.startswith("UPDATE ordenes_venta SET cotizacion_viva = NULL"):
            self.db.liberadas.append(params[0])
            self.rowcount = 1
        elif q.startswith("UPDATE cotizaciones SET vendido"):
            self.db.vendido_set.append(params)
            self.rowcount = 1

    def fetchone(self):
        return self._fila

    def fetchall(self):
        return list(self._filas)


class FakeDB:
    def __init__(self):
        self.cotizaciones = {}
        self.con_orden_activa = set()
        self.liberadas = []
        self.vendido_set = []
        self.ejecutados = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, dictionary=False, buffered=False):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def updates(self):
        return [(q, p) for q, p in self.ejecutados if q.startswith("UPDATE")]


def cot(usuario="ana", vendido=1, cancelada=0):
    return {"usuario": usuario, "vendido": vendido, "cancelada": cancelada}


bitacora = []


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(cotizacionesBack, "get_db_connection", lambda: base)
    monkeypatch.setattr(cotizacionesBack.mov_reg, "registrar_movimiento", lambda *a, **k: bitacora.append(a))
    bitacora.clear()
    return base


def cliente(usuario="gerencia"):
    app = FastAPI()
    app.include_router(cotizacionesBack.router)
    app.dependency_overrides[usuario_autenticado] = lambda: usuario
    return TestClient(app)


@pytest.fixture(autouse=True)
def niveles(monkeypatch):
    monkeypatch.setenv("USUARIOS_GERENCIA", "gerencia")
    from servicios import permisos
    monkeypatch.setattr(permisos, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")


# ---- POST /cotizaciones/vendido ----

def test_marcar_vendida_es_idempotente_aunque_ya_este_vendida(db):
    db.cotizaciones = {"ZTC-1": cot(vendido=1)}
    for _ in range(2):
        r = cliente("ana").post("/cotizaciones/vendido", json={"codigo_cotizacion": "ZTC-1", "vendido": 1})
        assert r.status_code == 200, r.text


def test_desmarcar_vendida_da_409_siempre_incluso_a_gerencia(db):
    db.cotizaciones = {"ZTC-1": cot(vendido=1)}
    for u in ("ana", "gerencia"):
        r = cliente(u).post("/cotizaciones/vendido", json={"codigo_cotizacion": "ZTC-1", "vendido": 0})
        assert r.status_code == 409 and "reabr" in r.json()["detail"]
    assert db.updates() == [] and db.commits == 0


# ---- POST /cotizaciones/{codigo}/reabrir ----

def test_gerencia_reabre_una_vendida_sin_orden_y_queda_en_bitacora(db):
    db.cotizaciones = {"ZTC-1": cot()}
    r = cliente("gerencia").post("/cotizaciones/ZTC-1/reabrir", json={"motivo": " error de captura "})
    assert r.status_code == 200, r.text
    assert any("vendido = 0" in q for q, _ in db.updates())
    assert db.liberadas == ["ZTC-1"] and db.commits == 1
    assert bitacora[0][0] == "gerencia" and "ZTC-1" in bitacora[0][1] and "error de captura" in bitacora[0][1]
    assert bitacora[0][2] == "Cotizaciones"


def test_reabrir_sin_cuerpo_y_motivo_opcional(db):
    db.cotizaciones = {"ZTC-1": cot()}
    assert cliente().post("/cotizaciones/ZTC-1/reabrir").status_code == 200


def test_reabrir_con_solo_ordenes_canceladas_se_permite_y_libera(db):
    db.cotizaciones = {"ZTC-1": cot()}
    db.con_orden_activa = set()  # las que citan la cotización están canceladas
    assert cliente().post("/cotizaciones/ZTC-1/reabrir").status_code == 200
    assert db.liberadas == ["ZTC-1"]


@pytest.mark.parametrize("usuario", ["ana", "dev"])
def test_reabrir_solo_gerencia_ventas_y_developer_dan_403(db, usuario):
    db.cotizaciones = {"ZTC-1": cot(usuario=usuario)}
    r = cliente(usuario).post("/cotizaciones/ZTC-1/reabrir")
    assert r.status_code == 403 and db.updates() == [] and db.ejecutados == []


def test_reabrir_inexistente_da_404(db):
    r = cliente().post("/cotizaciones/NOPE/reabrir")
    assert r.status_code == 404 and db.updates() == []


def test_reabrir_una_no_vendida_da_409(db):
    db.cotizaciones = {"ZTC-1": cot(vendido=0)}
    r = cliente().post("/cotizaciones/ZTC-1/reabrir")
    assert r.status_code == 409 and db.updates() == [] and db.commits == 0


def test_reabrir_una_cancelada_da_409(db):
    db.cotizaciones = {"ZTC-1": cot(vendido=1, cancelada=1)}
    r = cliente().post("/cotizaciones/ZTC-1/reabrir")
    assert r.status_code == 409 and "cancelada" in r.json()["detail"] and db.updates() == []


def test_reabrir_con_orden_activa_da_409(db):
    db.cotizaciones = {"ZTC-1": cot()}
    db.con_orden_activa = {"ZTC-1"}
    r = cliente().post("/cotizaciones/ZTC-1/reabrir")
    assert r.status_code == 409 and "orden" in r.json()["detail"].lower()
    assert db.updates() == [] and db.liberadas == [] and db.commits == 0


def test_reabrir_motivo_demasiado_largo_da_422_sin_consultar(db):
    db.cotizaciones = {"ZTC-1": cot()}
    r = cliente().post("/cotizaciones/ZTC-1/reabrir", json={"motivo": "x" * 501})
    assert r.status_code == 422 and db.ejecutados == []


def test_reabrir_bloquea_la_cotizacion_con_for_update(db):
    db.cotizaciones = {"ZTC-1": cot()}
    cliente().post("/cotizaciones/ZTC-1/reabrir")
    assert db.ejecutados[0][0].endswith("FOR UPDATE")


# ---- servicios/ordenes_venta_db ----

def test_existe_orden_activa_y_liberar_cotizacion_viva():
    base = FakeDB()
    base.con_orden_activa = {"A"}
    cur = FakeCursor(base)
    assert odb.existe_orden_activa(cur, "A") is True
    assert odb.existe_orden_activa(cur, "B") is False
    odb.liberar_cotizacion_viva(cur, "A")
    assert base.liberadas == ["A"]
