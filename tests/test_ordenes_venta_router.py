# API de Órdenes de venta (spec 002, T5). BD falsa en memoria: interpreta las pocas consultas del router
# e identifica los filtros por los marcadores /*f:...*/ y /*q*/ del SQL. La semántica real del SQL
# (EXISTS, LIKE, agregados) se verifica aparte contra MySQL de pruebas.
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from servicios import ordenes_venta_logica as lg
from servicios.permisos import usuario_autenticado
from routers import ordenes_venta


def _norm(v):
    return str(v or "").strip().upper()


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._filas = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    # --- semántica de los filtros (misma lógica pura que usa el router; el SQL real se prueba en MySQL) ---
    def _partidas(self, o):
        return [p for p in self.db.partidas if str(p["id_ventas"]).strip() == o["id_ventas"]]

    def _guias(self, o):
        return [g for g in self.db.guias if o.get("cotizacion_codigo") and _norm(g["codigo_cotizacion"]) == o["cotizacion_codigo"]]

    def _cumple(self, o, filtro, patron):
        ps = self._partidas(o)
        estado = lg.estado_orden(p["estatus"] for p in ps)
        fac = lg.estado_factura_orden(ps)
        gs = self._guias(o)
        if filtro == "por_facturar" and not lg.por_facturar(fac["facturable"], fac["folio"], estado):
            return False
        if filtro == "por_despachar" and not lg.por_despachar(gs, o["entregada_mostrador"], estado):
            return False
        if filtro == "en_transito" and not (estado == "activa" and lg.en_transito(gs)):
            return False
        if patron is not None:
            campos = [o["folio"], o.get("cotizacion_codigo")] + [p["nombreComprador"] for p in ps] \
                + [p.get("factura") for p in ps] + [g["tracking_number"] for g in gs]
            if not any(patron in str(c or "").lower() for c in campos):
                return False
        return True

    def execute(self, query, params=None):
        q = " ".join(query.split())
        params = params or ()
        self.db.ejecutados.append((q, params))
        self._filas = []
        self.rowcount = 0
        if q.startswith("SELECT COUNT(*) AS n FROM ordenes_venta o") or q.startswith("SELECT o.* FROM ordenes_venta o WHERE /*f:"):
            filtro = q.split("/*f:")[1].split("*/")[0]
            patron = None
            if "/*q*/" in q:
                patron = str(params[0]).strip("%").replace("\\%", "%").replace("\\_", "_").replace("\\\\", "\\").lower()
            ords = [o for o in sorted(self.db.ordenes, key=lambda x: -x["id"]) if self._cumple(o, filtro, patron)]
            if q.startswith("SELECT COUNT"):
                self._filas = [{"n": len(ords)}]
            else:
                lim, off = params[-2], params[-1]
                self._filas = ords[off:off + lim]
        elif q.startswith("SELECT o.* FROM ordenes_venta o WHERE o.folio"):
            self._filas = [o for o in self.db.ordenes if o["folio"] == params[0]]
        elif q.startswith("SELECT o.* FROM ordenes_venta o WHERE o.cotizacion_codigo"):
            self._filas = sorted([o for o in self.db.ordenes if o.get("cotizacion_codigo") == params[0]], key=lambda x: -x["id"])
        elif q.startswith("SELECT v.id, TRIM(CAST(v.id_ventas"):
            self._filas = [p for p in self.db.partidas if str(p["id_ventas"]).strip() in params]
        elif q.startswith("SELECT TRIM(a.id_ventas)"):
            self._filas = [a for a in self.db.abonos if str(a["id_ventas"]).strip() in params and a["saldo_abonado"] > 0]
        elif q.startswith("SELECT g.id, g.codigo_cotizacion"):
            self._filas = [g for g in self.db.guias if _norm(g["codigo_cotizacion"]) in params]
        elif q.startswith("SELECT c.codigo_cotizacion"):
            self._filas = [c for c in self.db.cotizaciones if _norm(c["codigo_cotizacion"]) in params]
        elif q.startswith("UPDATE ordenes_venta SET"):
            valor, por, fecha, folio = params
            campo = q.split("SET ")[1].split(" =")[0]
            o = next(x for x in self.db.ordenes if x["folio"] == folio)
            c_por, c_fecha = {"factura_enviada": ("factura_enviada_por", "factura_enviada_fecha"),
                              "entregada_mostrador": ("mostrador_por", "mostrador_fecha")}[campo]
            o[campo], o[c_por], o[c_fecha] = valor, por, fecha
            self.rowcount = 1
        else:
            raise AssertionError(f"consulta no prevista: {q}")

    def fetchone(self):
        return self._filas[0] if self._filas else None

    def fetchall(self):
        return list(self._filas)


class FakeDB:
    def __init__(self):
        self.ordenes, self.partidas, self.abonos, self.guias, self.cotizaciones = [], [], [], [], []
        self.ejecutados = []
        self.commits = self.rollbacks = 0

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

    # --- siembra ---
    def orden(self, n, id_ventas=None, cot=None, **extra):
        o = {"id": n, "folio": lg.formato_folio(n), "id_ventas": id_ventas or str(1000 + n), "cotizacion_codigo": cot,
             "cotizacion_viva": cot, "flete_cotizado": None, "factura_enviada": 0, "factura_enviada_por": None,
             "factura_enviada_fecha": None, "entregada_mostrador": 0, "mostrador_por": None, "mostrador_fecha": None,
             "historica": 0, "creada_por": "ana", "fecha_creada": datetime(2026, 1, 1)}
        o.update(extra)
        self.ordenes.append(o)
        return o

    def partida(self, id_ventas, estatus="activa", **extra):
        p = {"id": len(self.partidas) + 1, "id_ventas": id_ventas, "sku": "SKU1", "producto": "Producto", "cantidad": 2,
             "precio": 50.0, "total": 100.0, "nombreComprador": "Cliente Uno", "usuario": "ana",
             "fecha": None, "fecha_registro": datetime(2026, 1, 2, 10, 0), "estatus": estatus, "facturable": 0,
             "facturada": 0, "factura": None, "condicion_pago": "CONTADO", "saldo_pendiente": None}
        p.update(extra)
        self.partidas.append(p)
        return p

    def guia(self, codigo, estatus="created", numero_envio=1, tracking="TRK1", carrier="Fedex"):
        g = {"id": len(self.guias) + 1, "codigo_cotizacion": codigo, "numero_envio": numero_envio,
             "carrier": carrier, "tracking_number": tracking, "estatus": estatus}
        self.guias.append(g)
        return g


bitacora = []


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(ordenes_venta, "get_db_connection", lambda: base)
    monkeypatch.setattr(ordenes_venta.mov_reg, "registrar_movimiento", lambda *a, **k: bitacora.append(a))
    monkeypatch.setattr(ordenes_venta, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    monkeypatch.setattr(ordenes_venta, "ahora_mx", lambda: datetime(2026, 5, 5, 12, 0))
    bitacora.clear()
    return base


def cliente(usuario="ana"):
    app = FastAPI()
    app.include_router(ordenes_venta.router)
    app.dependency_overrides[usuario_autenticado] = lambda: usuario
    return TestClient(app)


def sembrar_basico(db):
    """OV-1: por facturar. OV-2: en tránsito. OV-3: cancelada. OV-4: por despachar, ya facturada."""
    db.orden(1, cot="ZTC-1"); db.partida("1001", facturable=1)
    db.orden(2, cot="ZTC-2"); db.partida("1002", facturable=1, facturada=1, factura="F-9"); db.guia("ZTC-2", "in_transit", tracking="ABC123")
    db.orden(3); db.partida("1003", estatus="cancelada", facturable=1)
    db.orden(4); db.partida("1004")


# ---------- sesión y validación ----------

def test_exige_sesion():
    app = FastAPI()
    app.include_router(ordenes_venta.router)
    c = TestClient(app)
    assert c.get("/ordenes-venta").status_code in (401, 403)
    assert c.get("/ordenes-venta/OV-0001").status_code in (401, 403)
    assert c.patch("/ordenes-venta/OV-0001/factura-enviada", json={"valor": True}).status_code in (401, 403)


@pytest.mark.parametrize("qs", ["filtro=otro", "limite=201", "limite=0", "offset=-1", "q=" + "x" * 101])
def test_parametros_invalidos_dan_422(db, qs):
    assert cliente().get(f"/ordenes-venta?{qs}").status_code == 422


def test_q_de_100_caracteres_se_acepta(db):
    assert cliente().get("/ordenes-venta?q=" + "x" * 100).status_code == 200


# ---------- lista, filtros, conteos ----------

def test_lista_esquema_y_orden_por_folio_descendente(db):
    sembrar_basico(db)
    r = cliente().get("/ordenes-venta")
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 4 and d["limite"] == 50 and d["offset"] == 0
    assert [o["folio"] for o in d["ordenes"]] == ["OV-0004", "OV-0003", "OV-0002", "OV-0001"]
    assert set(d["ordenes"][0]) >= {"folio", "id_ventas", "fecha", "cliente", "vendedor", "total", "estado", "cotizacion",
                                     "factura", "pago", "envio", "flete_cotizado"}
    assert "partidas" not in d["ordenes"][0] and "guias" not in d["ordenes"][0]


def test_conteos_no_dependen_de_q_limite_ni_offset(db):
    sembrar_basico(db)
    esperado = {"por_facturar": 1, "por_despachar": 2, "en_transito": 1}
    assert cliente().get("/ordenes-venta").json()["conteos"] == esperado
    d = cliente().get("/ordenes-venta?q=ABC123&limite=1&offset=5&filtro=en_transito").json()
    assert d["conteos"] == esperado


def test_filtro_por_facturar(db):
    sembrar_basico(db)
    d = cliente().get("/ordenes-venta?filtro=por_facturar").json()
    assert [o["folio"] for o in d["ordenes"]] == ["OV-0001"] and d["total"] == 1   # la cancelada queda fuera


def test_filtro_por_despachar_excluye_envio_activo_mostrador_y_canceladas(db):
    sembrar_basico(db)
    db.orden(5); db.partida("1005"); db.ordenes[-1]["entregada_mostrador"] = 1
    d = cliente().get("/ordenes-venta?filtro=por_despachar").json()
    # OV-1 y OV-4 no tienen guía; OV-2 tiene guía activa; OV-3 cancelada; OV-5 con mostrador
    assert sorted(o["folio"] for o in d["ordenes"]) == ["OV-0001", "OV-0004"]


def test_filtro_en_transito(db):
    sembrar_basico(db)
    d = cliente().get("/ordenes-venta?filtro=en_transito").json()
    assert [o["folio"] for o in d["ordenes"]] == ["OV-0002"]


@pytest.mark.parametrize("estatus", ["created", "label_created", "generated", "waiting", "waiting_pickup", "delivered",
                                     "returned", "failed", "expired", "exception", "raro"])
def test_estatus_fuera_de_en_transito(db, estatus):
    db.orden(1, cot="ZTC-1"); db.partida("1001"); db.guia("ZTC-1", estatus)
    assert cliente().get("/ordenes-venta?filtro=en_transito").json()["total"] == 0


@pytest.mark.parametrize("estatus", ["picked_up", "in_transit", "out_for_delivery"])
def test_estatus_en_transito(db, estatus):
    db.orden(1, cot="ZTC-1"); db.partida("1001"); db.guia("ZTC-1", estatus)
    assert cliente().get("/ordenes-venta?filtro=en_transito").json()["total"] == 1


def test_guias_canceladas_no_cuentan_ni_en_filtros_ni_en_contador(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001")
    db.guia("ZTC-1", "canceled", numero_envio=1, tracking="C1")
    db.guia("ZTC-1", "cancelled", numero_envio=2, tracking="C2")
    d = cliente().get("/ordenes-venta").json()
    assert d["conteos"] == {"por_facturar": 0, "por_despachar": 1, "en_transito": 0}
    o = d["ordenes"][0]
    assert o["envio"]["activos"] == 0 and o["envio"]["ultimo"] is None
    det = cliente().get("/ordenes-venta/OV-0001").json()
    assert len(det["guias"]) == 2   # el detalle sí las muestra
    assert {g["estatus_texto"] for g in det["guias"]} == {"Cancelada"}


def test_paginacion(db):
    for n in range(1, 6):
        db.orden(n); db.partida(str(1000 + n))
    d = cliente().get("/ordenes-venta?limite=2&offset=2").json()
    assert d["total"] == 5 and d["limite"] == 2 and d["offset"] == 2
    assert [o["folio"] for o in d["ordenes"]] == ["OV-0003", "OV-0002"]


@pytest.mark.parametrize("q,folios", [
    ("ov-0002", ["OV-0002"]),            # folio
    ("cliente dos", ["OV-0002"]),        # cliente
    ("ztc-1", ["OV-0001"]),              # folio de cotización
    ("f-77", ["OV-0001"]),               # factura
    ("trk-xyz", ["OV-0002"]),            # guía
    ("nada", []),
])
def test_busqueda(db, q, folios):
    db.orden(1, cot="ZTC-1"); db.partida("1001", factura="F-77", facturada=1)
    db.orden(2, cot="ZTC-2"); db.partida("1002", nombreComprador="Cliente Dos"); db.guia("ZTC-2", "created", tracking="TRK-XYZ")
    d = cliente().get("/ordenes-venta", params={"q": q}).json()
    assert [o["folio"] for o in d["ordenes"]] == folios and d["total"] == len(folios)


def test_busqueda_escapa_comodines(db):
    db.orden(1); db.partida("1001", nombreComprador="Ana 100%")
    c = cliente()
    c.get("/ordenes-venta", params={"q": "100%"})
    _, params = [e for e in db.ejecutados if "/*q*/" in e[0]][0]
    assert params[0] == "%100\\%%"
    c.get("/ordenes-venta", params={"q": "a_b"})
    assert [e for e in db.ejecutados if "/*q*/" in e[0]][-1][1][0] == "%a\\_b%"


# ---------- pago, nulls, envío ----------

def test_pago_por_abonos_y_saldo_maximo(db):
    db.orden(1); db.partida("1001", condicion_pago="CREDITO", saldo_pendiente=500)
    db.partida("1001", condicion_pago="CREDITO", saldo_pendiente=300)
    db.orden(2); db.partida("1002", condicion_pago="CREDITO", saldo_pendiente=500)
    db.abonos.append({"id_ventas": "1002", "saldo_abonado": 200.0})
    db.abonos.append({"id_ventas": "1001", "saldo_abonado": 0.0})   # abono en 0 no cuenta
    db.orden(3); db.partida("1003", condicion_pago="CREDITO", saldo_pendiente=0)
    db.orden(4); db.partida("1004", condicion_pago="CONTADO")
    db.orden(5); db.partida("1005", condicion_pago=None)
    por = {o["folio"]: o["pago"] for o in cliente().get("/ordenes-venta").json()["ordenes"]}
    assert por["OV-0001"] == {"estado": "Pendiente", "saldo": 500.0, "condicion": "CREDITO"}
    assert por["OV-0002"]["estado"] == "Parcial" and por["OV-0002"]["saldo"] == 500.0
    assert por["OV-0003"]["estado"] == "Pagado"
    assert por["OV-0004"] == {"estado": "Pagado", "saldo": None, "condicion": "CONTADO"}
    assert por["OV-0005"] == {"estado": None, "saldo": None, "condicion": None}


def test_null_en_lugar_de_cero(db):
    db.orden(1); db.partida("1001", total=None, precio=None, cantidad=None, nombreComprador=None, usuario=None)
    o = cliente().get("/ordenes-venta/OV-0001").json()
    assert o["total"] is None and o["flete_cotizado"] is None and o["cliente"] is None and o["cotizacion"] is None
    assert o["envio"]["ultimo"] is None and o["factura"]["folio"] is None


def test_flete_cero_es_un_valor_real(db):
    db.orden(1, cot="ZTC-1", flete_cotizado=0); db.partida("1001")
    assert cliente().get("/ordenes-venta/OV-0001").json()["flete_cotizado"] == 0.0


def test_envio_ultimo_activo_y_contador(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001")
    db.guia("ZTC-1", "delivered", numero_envio=1, tracking="A")
    db.guia("ZTC-1", "in_transit", numero_envio=2, tracking="B", carrier="DHL")
    db.guia("ZTC-1", "canceled", numero_envio=3, tracking="C")
    e = cliente().get("/ordenes-venta/OV-0001").json()["envio"]
    assert e["activos"] == 2
    assert e["ultimo"] == {"carrier": "DHL", "guia": "B", "estatus": "in_transit", "estatus_texto": "En tránsito", "numero_envio": 2}


def test_cotizacion_cancelada_y_vendida_en_la_orden(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001")
    db.cotizaciones.append({"codigo_cotizacion": "ZTC-1", "cancelada": 1, "vendido": 0, "relacion_factura": None,
                            "metodo_pago": None, "fecha_pago": None})
    assert cliente().get("/ordenes-venta/OV-0001").json()["cotizacion"] == {"codigo": "ZTC-1", "cancelada": True, "vendida": False}


# ---------- detalle ----------

def test_detalle_trae_partidas_guias_y_factura_de_cotizacion(db):
    db.orden(1, cot="ZTC-1", flete_cotizado=250); db.partida("1001", facturable=1, facturada=1, factura="F-1")
    db.partida("1001", facturable=1, facturada=1, factura="F-2", sku="SKU2")
    db.guia("ZTC-1", "waiting_pickup")
    db.cotizaciones.append({"codigo_cotizacion": "ZTC-1", "cancelada": 0, "vendido": 1, "relacion_factura": "F-1",
                            "metodo_pago": "PUE", "fecha_pago": datetime(2026, 2, 2)})
    d = cliente().get("/ordenes-venta/ov-0001").json()
    assert [p["sku"] for p in d["partidas"]] == ["SKU1", "SKU2"]
    assert d["flete_cotizado"] == 250.0
    assert d["guias"][0]["estatus_texto"] == "Esperando recolección"
    assert d["factura"]["folio"] == "F-1" and d["factura"]["folios_distintos"] is True
    assert d["factura_cotizacion"]["relacion_factura"] == "F-1"


def test_detalle_inexistente_404(db):
    assert cliente().get("/ordenes-venta/OV-9999").status_code == 404


# ---------- por cotización ----------

def test_por_cotizacion_devuelve_la_principal_y_normaliza(db):
    db.orden(1, id_ventas="1001", cot="ZTC-1"); db.partida("1001")
    db.orden(2, id_ventas="1002", cot="ZTC-1"); db.partida("1002")
    db.orden(3, id_ventas="1003", cot="ZTC-1"); db.partida("1003", estatus="cancelada")   # más reciente pero cancelada
    r = cliente().get("/ordenes-venta/por-cotizacion/ ztc-1 ")
    assert r.status_code == 200 and r.json()["folio"] == "OV-0002"


def test_por_cotizacion_solo_canceladas_devuelve_la_mas_reciente(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001", estatus="cancelada")
    db.orden(2, cot="ZTC-1"); db.partida("1002", estatus="cancelada")
    assert cliente().get("/ordenes-venta/por-cotizacion/ZTC-1").json()["folio"] == "OV-0002"


def test_por_cotizacion_sin_orden_404_y_no_choca_con_folio(db):
    assert cliente().get("/ordenes-venta/por-cotizacion/NOPE").status_code == 404


# ---------- marcas ----------

def test_marcar_factura_enviada(db):
    db.orden(1); db.partida("1001", facturable=1, facturada=1, factura="F-1")
    r = cliente("ana").patch("/ordenes-venta/OV-0001/factura-enviada", json={"valor": True})
    assert r.status_code == 200, r.text
    f = r.json()["factura"]
    assert f["enviada_cliente"] is True and f["enviada_por"] == "ana" and f["enviada_fecha"].startswith("2026-05-05T12:00")
    (q, p), = db.updates()
    assert p == (1, "ana", datetime(2026, 5, 5, 12, 0), "OV-0001") and db.commits == 1
    assert bitacora[0][0] == "ana" and "OV-0001" in bitacora[0][1] and bitacora[0][2] == "Ventas"


def test_marca_idempotente_no_escribe_ni_registra(db):
    db.orden(1, factura_enviada=1, factura_enviada_por="beto"); db.partida("1001", factura="F-1", facturada=1, facturable=1)
    r = cliente("ana").patch("/ordenes-venta/OV-0001/factura-enviada", json={"valor": True})
    assert r.status_code == 200 and r.json()["factura"]["enviada_por"] == "beto"
    assert db.updates() == [] and bitacora == [] and db.commits == 0


def test_quitar_marca_limpia_quien_y_cuando(db):
    db.orden(1, factura_enviada=1, factura_enviada_por="beto", factura_enviada_fecha=datetime(2026, 1, 1))
    db.partida("1001", factura="F-1", facturada=1, facturable=1)
    r = cliente("ana").patch("/ordenes-venta/OV-0001/factura-enviada", json={"valor": False})
    assert r.status_code == 200 and r.json()["factura"]["enviada_cliente"] is False
    assert db.updates()[0][1] == (0, None, None, "OV-0001")
    assert bitacora and "OV-0001" in bitacora[0][1]


def test_factura_enviada_sin_factura_vinculada_409(db):
    db.orden(1); db.partida("1001", facturable=1)
    r = cliente().patch("/ordenes-venta/OV-0001/factura-enviada", json={"valor": True})
    assert r.status_code == 409 and db.updates() == [] and db.commits == 0


def test_mostrador_no_exige_factura(db):
    db.orden(1); db.partida("1001")
    r = cliente("ana").patch("/ordenes-venta/OV-0001/entregada-mostrador", json={"valor": True})
    assert r.status_code == 200 and r.json()["envio"]["entregada_mostrador"] is True
    assert r.json()["envio"]["mostrador_por"] == "ana"
    assert cliente().get("/ordenes-venta?filtro=por_despachar").json()["total"] == 0


@pytest.mark.parametrize("ruta", ["factura-enviada", "entregada-mostrador"])
def test_orden_cancelada_409_aunque_el_valor_ya_coincida(db, ruta):
    db.orden(1); db.partida("1001", estatus="cancelada", factura="F-1")
    r = cliente().patch(f"/ordenes-venta/OV-0001/{ruta}", json={"valor": False})
    assert r.status_code == 409 and db.updates() == []


@pytest.mark.parametrize("ruta", ["factura-enviada", "entregada-mostrador"])
def test_developer_403_y_404(db, ruta):
    db.orden(1); db.partida("1001", factura="F-1", facturada=1, facturable=1)
    assert cliente("dev").patch(f"/ordenes-venta/OV-0001/{ruta}", json={"valor": True}).status_code == 403
    assert db.updates() == []
    assert cliente().patch(f"/ordenes-venta/OV-9999/{ruta}", json={"valor": True}).status_code == 404


def test_developer_si_puede_leer(db):
    sembrar_basico(db)
    assert cliente("dev").get("/ordenes-venta").status_code == 200


@pytest.mark.parametrize("cuerpo", [{}, {"valor": "quizá"}, {"valor": None}])
def test_valor_invalido_422(db, cuerpo):
    db.orden(1); db.partida("1001")
    assert cliente().patch("/ordenes-venta/OV-0001/entregada-mostrador", json=cuerpo).status_code == 422
