# Backfill de órdenes históricas (spec 002, T6), con BD falsa.
# GET_LOCK, los lotes y el SQL NO se prueban aquí contra MySQL real (ver el script de verificación local).
import copy
import logging
import re

import pytest

from servicios import ordenes_venta_backfill as bf


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._filas = []
        self._fila = None

    def execute(self, query, params=None):
        q = " ".join(query.split())
        db = self.db
        self._filas, self._fila = [], None
        if q.startswith("SELECT GET_LOCK"):
            self._fila = (1 if db.candado_libre else 0,)
        elif q.startswith("SELECT RELEASE_LOCK"):
            db.candado_liberado += 1
            self._fila = (1,)
        elif q.startswith("/*bf:lote*/"):
            ultimo, limite = params
            primeras = {}
            for v in db.ventas:
                if any(o["id_ventas"] == v["id_ventas"] for o in db.ordenes):
                    continue
                primeras.setdefault(v["id_ventas"], v["id"])
            filas = sorted(((i, p) for i, p in primeras.items() if p > ultimo), key=lambda x: x[1])[:limite]
            self._filas = [{"id_ventas": i, "primer": p} for i, p in filas]
        elif q.startswith("/*bf:partidas*/"):
            self._filas = [dict(v) for v in db.ventas if v["id_ventas"] in params]
        elif q.startswith("/*bf:cotizaciones*/"):
            self._filas = [
                {"codigo": c, "costo_envio": d["costo_envio"], "cancelada": d["cancelada"]}
                for c, d in db.cotizaciones.items() if c in params
            ]
        elif q.startswith("SELECT ultimo FROM ordenes_venta_contador"):
            self._fila = {"ultimo": db.contador}
        elif q.startswith("UPDATE ordenes_venta_contador SET ultimo"):
            db.contador = params[0]
        elif q.startswith("INSERT INTO ordenes_venta"):
            folio, idv, cot, flete, usuario, ahora = params
            if db.falla_en == idv:
                raise RuntimeError("fallo simulado")
            db.ordenes.append({"folio": folio, "id_ventas": idv, "cotizacion_codigo": cot, "cotizacion_viva": None,
                               "flete_cotizado": flete, "historica": 1, "creada_por": usuario})
            assert "NULL, %s, 1," in q  # cotizacion_viva NULL e historica 1 en el SQL
        elif q.startswith("/*bf:vendido*/"):
            c = db.cotizaciones.get(params[0])
            if c and not c["cancelada"]:
                c["vendido"] = 1
        elif q.startswith("/*bf:multiples*/"):
            cuenta = {}
            for o in db.ordenes:
                if o["cotizacion_codigo"] in params:
                    cuenta.setdefault(o["cotizacion_codigo"], []).append(o["id_ventas"])
            self._filas = [{"cotizacion_codigo": c, "n": len(v), "ventas": ",".join(v)}
                           for c, v in cuenta.items() if len(v) > 1]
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
        self.cerrada = False

    def cursor(self, *a, **k):
        return FakeCursor(self.db)

    def commit(self):
        self.db.confirmado = self.db.snapshot()

    def rollback(self):
        self.db.restaurar(self.db.confirmado)

    def close(self):
        self.cerrada = True


class FakeDB:
    def __init__(self):
        self.ventas = []
        self.ordenes = []
        self.cotizaciones = {}
        self.contador = 0
        self.candado_libre = True
        self.candado_liberado = 0
        self.falla_en = None
        self.confirmado = self.snapshot()

    def snapshot(self):
        return copy.deepcopy((self.ordenes, self.cotizaciones, self.contador))

    def restaurar(self, s):
        self.ordenes, self.cotizaciones, self.contador = copy.deepcopy(s)

    def venta(self, idv, plataforma="Directo", comprador="Cliente", estatus="activa", cot=None):
        self.ventas.append({"id": len(self.ventas) + 1, "id_ventas": str(idv), "plataforma": plataforma,
                            "nombreComprador": comprador, "estatus": estatus, "cotizacion": cot})

    def cot(self, codigo, envio=None, cancelada=0):
        self.cotizaciones[codigo] = {"costo_envio": envio, "cancelada": cancelada, "vendido": 0}


@pytest.fixture
def db(monkeypatch):
    d = FakeDB()
    monkeypatch.setattr(bf, "get_db_connection", lambda: FakeConn(d))
    return d


def _folios(db):
    return [(o["folio"], o["id_ventas"]) for o in db.ordenes]


def test_crea_una_orden_por_venta_con_folios_consecutivos_y_cronologicos(db):
    db.venta(100)
    db.venta(100)  # segunda partida de la misma venta: una sola orden
    db.venta(200)
    db.venta(300)
    r = bf.ejecutar_backfill()
    assert _folios(db) == [("OV-0001", "100"), ("OV-0002", "200"), ("OV-0003", "300")]
    assert r["creadas"] == 3 and db.contador == 3
    assert all(o["historica"] == 1 and o["cotizacion_viva"] is None for o in db.ordenes)


def test_continua_el_contador_de_las_ventas_en_vivo(db):
    db.contador = 41
    db.venta(1)
    bf.ejecutar_backfill()
    assert db.ordenes[0]["folio"] == "OV-0042"


def test_idempotente_correr_dos_veces_no_duplica_ni_cambia_folios(db):
    for i in (1, 2, 3):
        db.venta(i)
    bf.ejecutar_backfill()
    antes = copy.deepcopy(db.ordenes)
    r = bf.ejecutar_backfill()
    assert db.ordenes == antes and r["creadas"] == 0 and db.contador == 3


def test_lotes_de_tamano_fijo_recorren_todo(db):
    for i in range(1, 8):
        db.venta(i)
    r = bf.ejecutar_backfill(tam_lote=3)
    assert r["creadas"] == 7 and r["lotes"] == 3
    assert [f for f, _ in _folios(db)] == [f"OV-{n:04d}" for n in range(1, 8)]


def test_sin_candado_no_hace_nada_y_no_falla(db):
    db.candado_libre = False
    db.venta(1)
    r = bf.ejecutar_backfill()
    assert r["omitido"] is True and db.ordenes == [] and db.contador == 0


def test_libera_el_candado_al_terminar(db):
    db.venta(1)
    bf.ejecutar_backfill()
    assert db.candado_liberado == 1


def test_ventas_que_no_son_del_portal_se_omiten(db):
    db.venta(1, plataforma="Mercado Libre")
    db.venta(2, plataforma="amazon")
    db.venta(3, plataforma="BODEGA", comprador="USO DE BODEGA")
    db.venta(4, comprador="Cleanest Choice")
    db.venta(5, plataforma="Local")
    r = bf.ejecutar_backfill()
    assert _folios(db) == [("OV-0001", "5")] and r["omitidas"] == 4


def test_venta_no_activa_crea_orden_cancelada_sin_vender_la_cotizacion(db):
    db.cot("ZTC-1")
    db.venta(1, estatus="cancelada", cot="ZTC-1")
    bf.ejecutar_backfill()
    assert len(db.ordenes) == 1 and db.ordenes[0]["cotizacion_codigo"] == "ZTC-1"
    assert db.cotizaciones["ZTC-1"]["vendido"] == 0  # solo ventas activas venden la cotización


def test_cotizacion_existente_copia_flete_incluso_cero_y_queda_vendida(db):
    db.cot("ZTC-1", envio=0)
    db.cot("ZTC-2", envio=None)
    db.venta(1, cot=" ztc-1 ")
    db.venta(2, cot="ZTC-2")
    bf.ejecutar_backfill()
    por = {o["id_ventas"]: o for o in db.ordenes}
    assert por["1"]["cotizacion_codigo"] == "ZTC-1" and por["1"]["flete_cotizado"] == 0
    assert por["2"]["flete_cotizado"] is None
    assert db.cotizaciones["ZTC-1"]["vendido"] == 1 and db.cotizaciones["ZTC-2"]["vendido"] == 1


def test_cotizacion_inexistente_crea_orden_sin_cotizacion(db):
    db.venta(1, cot="NO-EXISTE")
    bf.ejecutar_backfill()
    o = db.ordenes[0]
    assert o["cotizacion_codigo"] is None and o["flete_cotizado"] is None


def test_cotizacion_cancelada_no_se_toca_ni_hereda_flete(db):
    db.cot("ZTC-9", envio=500, cancelada=1)
    db.venta(1, cot="ZTC-9")
    bf.ejecutar_backfill()
    o = db.ordenes[0]
    assert o["cotizacion_codigo"] == "ZTC-9" and o["flete_cotizado"] is None
    assert db.cotizaciones["ZTC-9"]["vendido"] == 0 and db.cotizaciones["ZTC-9"]["cancelada"] == 1


def test_varias_ventas_por_cotizacion_dan_varias_ordenes_y_un_aviso(db, caplog):
    db.cot("ZTC-5")
    db.venta(10, cot="ZTC-5")
    db.venta(11, cot="ZTC-5")
    with caplog.at_level(logging.WARNING, logger="zeutica.ordenes_backfill"):
        bf.ejecutar_backfill()
    assert len(db.ordenes) == 2 and all(o["cotizacion_viva"] is None for o in db.ordenes)
    avisos = [r.getMessage() for r in caplog.records if "ZTC-5" in r.getMessage()]
    assert len(avisos) == 1 and "10" in avisos[0] and "11" in avisos[0]


def test_un_lote_fallido_hace_rollback_y_no_impide_los_demas_ni_el_siguiente_arranque(db):
    for i in range(1, 7):
        db.venta(i)
    db.falla_en = "4"  # cae en el segundo lote (tam 3)
    r = bf.ejecutar_backfill(tam_lote=3)
    assert r["lotes_fallidos"] == 1 and r["lotes"] == 1
    assert [i for _, i in _folios(db)] == ["1", "2", "3"] and db.contador == 3  # el contador se revirtió
    db.falla_en = None
    r2 = bf.ejecutar_backfill(tam_lote=3)  # siguiente arranque
    assert [i for _, i in _folios(db)] == ["1", "2", "3", "4", "5", "6"]
    assert [f for f, _ in _folios(db)] == [f"OV-{n:04d}" for n in range(1, 7)] and r2["creadas"] == 3


def test_el_candado_se_libera_aunque_falle(db):
    db.venta(1)
    db.falla_en = "1"
    bf.ejecutar_backfill()
    assert db.candado_liberado == 1


def test_se_detiene_tras_varios_lotes_fallidos_seguidos(db):
    for i in range(1, 11):
        db.venta(i)
    # todos los lotes fallan: simulamos con un id que cae en cada lote
    class Siempre(str):
        def __eq__(self, otro):
            return True
        __hash__ = str.__hash__
    db.falla_en = Siempre("x")
    r = bf.ejecutar_backfill(tam_lote=2)
    assert r["lotes_fallidos"] == bf.MAX_LOTES_FALLIDOS_SEGUIDOS and db.ordenes == []


def test_el_lifespan_lanza_el_backfill_en_segundo_plano():
    texto = open("main.py", encoding="utf-8").read()
    assert re.search(r"ordenes_venta_backfill", texto) and "create_task" in texto
