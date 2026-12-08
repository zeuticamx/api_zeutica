# Volcado del seguimiento anterior (spec 002, T7), con BD falsa.
# GET_LOCK, los lotes y el SQL NO se prueban aquí contra MySQL real (ver el script de verificación local).
import copy
import datetime
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import cotizacionesBack
from servicios import cotizacion_seguimiento_volcado as sv
from servicios.permisos import usuario_autenticado


def _valor(c):
    return str(c.get("seguimiento") or "").strip()


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._filas = []
        self._fila = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        q = " ".join(query.split())
        db = self.db
        self._filas, self._fila, self.rowcount = [], None, 0
        if q.startswith("SELECT GET_LOCK"):
            self._fila = (1 if db.candado_libre else 0,)
        elif q.startswith("SELECT RELEASE_LOCK"):
            db.candado_liberado += 1
            self._fila = (1,)
        elif q.startswith("/*sv:sin_valor*/"):
            for c in db.cotizaciones:
                if c["seguimiento_volcado"] is None and not _valor(c):
                    c["seguimiento_volcado"] = 2
                    self.rowcount += 1
        elif q.startswith("/*sv:lote*/"):
            ultimo, limite = params
            self._filas = [
                dict(c) for c in sorted(db.cotizaciones, key=lambda c: c["id"])
                if c["seguimiento_volcado"] is None and c["cliente_id"] is not None and _valor(c) and c["id"] > ultimo
            ][:limite]
        elif q.startswith("/*sv:marcar*/"):
            for c in db.cotizaciones:
                if c["id"] == params[0] and c["seguimiento_volcado"] is None:
                    c["seguimiento_volcado"] = 1
                    self.rowcount = 1
        elif q.startswith("/*sv:nota*/"):
            assert "'nota'" in q and "seguimiento_cerrado" in q and ", 1," in q
            cliente_id, vendedor, fecha, notas, codigo = params
            if db.falla_en == codigo:
                raise RuntimeError("fallo simulado")
            db.notas.append({"cliente_id": cliente_id, "vendedor": vendedor, "fecha": fecha, "notas": notas,
                             "cotizacion_codigo": codigo})
        elif q.startswith("/*sv:estado*/"):
            cs = db.cotizaciones
            self._fila = {
                "pendientes_con_cliente": sum(1 for c in cs if c["seguimiento_volcado"] is None
                                              and c["cliente_id"] is not None and _valor(c)),
                "sin_cliente": sum(1 for c in cs if c["seguimiento_volcado"] is None
                                   and c["cliente_id"] is None and _valor(c)),
                "volcadas": sum(1 for c in cs if c["seguimiento_volcado"] == 1),
            }
        else:
            raise AssertionError(f"SQL no previsto: {q}")

    def fetchone(self):
        return self._fila

    def fetchall(self):
        return list(self._filas)

    def close(self):
        pass


class FakeConn:
    def __init__(self, db):
        self.db = db
        self.commits = 0

    def cursor(self, *a, **k):
        return FakeCursor(self.db)

    def commit(self):
        self.commits += 1
        self.db.confirmado = copy.deepcopy((self.db.cotizaciones, self.db.notas))

    def rollback(self):
        self.db.cotizaciones, self.db.notas = copy.deepcopy(self.db.confirmado)

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.cotizaciones = []
        self.notas = []
        self.candado_libre = True
        self.candado_liberado = 0
        self.falla_en = None
        self.confirmado = ([], [])

    def cot(self, id, codigo=None, cliente=1, seg="ESPERANDO", otros=None, usuario="ana",
            fecha=datetime.datetime(2026, 3, 1, 10, 0), marca=None):
        self.cotizaciones.append({
            "id": id, "codigo_cotizacion": codigo or f"ZTC-{id}", "cliente_id": cliente, "seguimiento": seg,
            "seguimiento_otros": otros, "usuario": usuario, "fecha": fecha, "seguimiento_volcado": marca,
        })
        self.confirmado = copy.deepcopy((self.cotizaciones, self.notas))

    def marca(self, id):
        return next(c["seguimiento_volcado"] for c in self.cotizaciones if c["id"] == id)


@pytest.fixture
def db(monkeypatch):
    d = FakeDB()
    monkeypatch.setattr(sv, "get_db_connection", lambda: FakeConn(d))
    return d


def test_vuelca_la_nota_con_los_datos_de_la_cotizacion_y_la_marca(db):
    db.cot(1, "ZTC-1", cliente=7, seg="ENVIADO", usuario="ana", fecha=datetime.datetime(2026, 1, 5, 9, 30))
    r = sv.volcar_pendientes()
    assert r["volcadas"] == 1 and db.marca(1) == 1
    assert db.notas == [{"cliente_id": 7, "vendedor": "ana", "fecha": datetime.datetime(2026, 1, 5, 9, 30),
                         "notas": "Seguimiento previo: ENVIADO", "cotizacion_codigo": "ZTC-1"}]


def test_usa_la_fecha_de_creacion_y_no_la_de_ejecucion(db):
    db.cot(1, fecha=datetime.datetime(2020, 2, 2, 8, 0))
    sv.volcar_pendientes()
    assert db.notas[0]["fecha"] == datetime.datetime(2020, 2, 2, 8, 0)
    assert db.notas[0]["fecha"].year != datetime.datetime.now().year


def test_otros_lleva_el_detalle(db):
    db.cot(1, seg="OTROS", otros="Esperando visto bueno de compras")
    sv.volcar_pendientes()
    assert db.notas[0]["notas"] == "Seguimiento previo: OTROS - Esperando visto bueno de compras"


def test_texto_libre_antiguo_se_vuelca_tal_cual(db):
    db.cot(1, seg="  le hablo el martes  ")
    sv.volcar_pendientes()
    assert db.notas[0]["notas"] == "Seguimiento previo: le hablo el martes"


def test_sin_valor_se_marca_2_y_no_crea_nota(db):
    db.cot(1, seg=None)
    db.cot(2, seg="   ")
    db.cot(3, seg="", cliente=None)  # sin valor, aunque no tenga cliente, no hay nada que volcar
    r = sv.volcar_pendientes()
    assert [db.marca(i) for i in (1, 2, 3)] == [2, 2, 2] and db.notas == [] and r["sin_valor"] == 3


def test_sin_cliente_queda_null_y_sin_nota(db):
    db.cot(1, cliente=None, seg="PAGADO")
    r = sv.volcar_pendientes()
    assert db.marca(1) is None and db.notas == [] and r["volcadas"] == 0


def test_idempotente_aunque_la_nota_se_edite_o_se_elimine(db):
    db.cot(1)
    db.cot(2, seg="PAGADO")
    sv.volcar_pendientes()
    db.notas.clear()  # el usuario eliminó las notas desde el CRM
    r = sv.volcar_pendientes()
    assert db.notas == [] and r["volcadas"] == 0
    assert db.marca(1) == 1 and db.marca(2) == 1


def test_ya_marcada_por_otra_sesion_no_inserta(db):
    db.cot(1)
    # Simula que otra sesión marca entre la lectura del lote y la marca propia.
    conn = FakeConn(db)
    fila = dict(db.cotizaciones[0])
    db.cotizaciones[0]["seguimiento_volcado"] = 1
    assert sv._volcar_una(conn, fila, datetime.datetime(2026, 1, 1)) is False
    assert db.notas == []


def test_no_toca_la_cartera_ni_cierra_seguimientos(db):
    # El FakeCursor lanza AssertionError con cualquier SQL fuera de la lista: no hay UPDATE a crm_interacciones,
    # ni crm_cartera, ni historial de etapas. La nota nace cerrada y sin próxima acción.
    db.cot(1)
    sv.volcar_pendientes()
    assert db.notas and set(db.notas[0]) == {"cliente_id", "vendedor", "fecha", "notas", "cotizacion_codigo"}


def test_lotes_recorren_todo(db):
    for i in range(1, 8):
        db.cot(i)
    r = sv.volcar_pendientes(tam_lote=3)
    assert r["volcadas"] == 7 and len(db.notas) == 7


def test_sin_candado_no_hace_nada_y_no_falla(db):
    db.candado_libre = False
    db.cot(1)
    r = sv.volcar_pendientes()
    assert r["omitido"] is True and db.notas == [] and db.marca(1) is None


def test_libera_el_candado_al_terminar(db):
    db.cot(1)
    sv.volcar_pendientes()
    assert db.candado_liberado == 1


def test_un_fallo_hace_rollback_de_esa_cotizacion_y_sigue_con_las_demas(db):
    db.cot(1, "ZTC-1")
    db.cot(2, "ZTC-2")
    db.falla_en = "ZTC-1"
    r = sv.volcar_pendientes()
    assert r["fallidas"] == 1 and r["volcadas"] == 1
    assert db.marca(1) is None  # sin nota no queda marcada: se reintenta en el siguiente arranque
    assert db.marca(2) == 1 and [n["cotizacion_codigo"] for n in db.notas] == ["ZTC-2"]


def test_se_detiene_tras_fallos_seguidos(db, monkeypatch):
    for i in range(1, 8):
        db.cot(i, f"ZTC-{i}")
    monkeypatch.setattr(db, "falla_en", None)
    # Todas fallan al insertar la nota: se corta a los 3 fallos seguidos.
    original = FakeCursor.execute

    def falla_nota(self, query, params=None):
        if " ".join(query.split()).startswith("/*sv:nota*/"):
            raise RuntimeError("x")
        return original(self, query, params)

    monkeypatch.setattr(FakeCursor, "execute", falla_nota)
    r = sv.volcar_pendientes()
    assert r["fallidas"] == 3 and r["volcadas"] == 0


def test_cotizacion_sin_autor_usa_vendedor_de_sistema(db):
    db.cot(1, usuario=None)
    sv.volcar_pendientes()
    assert db.notas[0]["vendedor"] == "sistema"


def test_el_log_registra_el_cierre(db, caplog):
    db.cot(1)
    with caplog.at_level(logging.INFO, logger="zeutica.seguimiento_volcado"):
        sv.volcar_pendientes()
    assert any("COMPLETO" in m for m in caplog.messages)


def test_estado_cuenta_pendientes_sin_cliente_y_volcadas(db):
    db.cot(1)
    db.cot(2)
    db.cot(3, cliente=None)
    db.cot(4, seg=None, marca=2)
    db.cot(5, marca=1)
    est = sv.contar_estado(FakeCursor(db))
    assert est == {"pendientes_con_cliente": 2, "sin_cliente": 1, "volcadas": 1}
    sv.volcar_pendientes()
    assert sv.contar_estado(FakeCursor(db)) == {"pendientes_con_cliente": 0, "sin_cliente": 1, "volcadas": 3}


# ---- GET /cotizaciones/seguimiento-volcado/estado ----

@pytest.fixture
def api(db, monkeypatch):
    monkeypatch.setattr(cotizacionesBack, "get_db_connection", lambda: FakeConn(db))
    monkeypatch.setenv("USUARIOS_GERENCIA", "gerencia")
    from servicios import permisos
    monkeypatch.setattr(permisos, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")

    def cliente(usuario):
        app = FastAPI()
        app.include_router(cotizacionesBack.router)
        app.dependency_overrides[usuario_autenticado] = lambda: usuario
        return TestClient(app)
    return cliente


def test_estado_gerencia_ve_los_tres_conteos(api, db):
    db.cot(1)
    db.cot(2, cliente=None)
    db.cot(3, marca=1)
    r = api("gerencia").get("/cotizaciones/seguimiento-volcado/estado")
    assert r.status_code == 200
    assert r.json() == {"pendientes_con_cliente": 1, "sin_cliente": 1, "volcadas": 1}


def test_estado_ventas_403_y_developer_puede_leer(api, db):
    assert api("ana").get("/cotizaciones/seguimiento-volcado/estado").status_code == 403
    assert api("dev").get("/cotizaciones/seguimiento-volcado/estado").status_code == 200


def test_la_ruta_fija_esta_registrada():
    assert "/cotizaciones/seguimiento-volcado/estado" in [r.path for r in cotizacionesBack.router.routes]
