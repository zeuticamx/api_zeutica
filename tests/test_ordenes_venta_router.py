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
        if filtro == "por_despachar" and not lg.por_despachar(gs, o["entregada_mostrador"], estado, o.get("despachado", 0)):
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
        elif q.startswith("SELECT v.id, v.sku, v.producto"):
            self._filas = sorted(
                [p for p in self.db.partidas if str(p["id_ventas"]).strip() == str(params[0]).strip()],
                key=lambda p: (p["sku"], p["id"]))
        elif q.startswith("SELECT 1 FROM abonos a WHERE"):
            hay = any(str(a["id_ventas"]).strip() == str(params[0]).strip() and a["saldo_abonado"] > 0
                      for a in self.db.abonos)
            self._filas = [{"1": 1}] if hay else []
        elif q.startswith("SELECT TRIM(a.id_ventas)"):
            self._filas = [a for a in self.db.abonos if str(a["id_ventas"]).strip() in params and a["saldo_abonado"] > 0]
        elif q.startswith("SELECT TRIM(c.id_ventas) AS id_ventas"):
            self._filas = [c for c in self.db.cancelaciones if str(c["id_ventas"]).strip() in params]
        elif q.startswith("SELECT g.id, g.codigo_cotizacion"):
            self._filas = [g for g in self.db.guias if _norm(g["codigo_cotizacion"]) in params]
        elif q.startswith("SELECT c.codigo_cotizacion"):
            self._filas = [c for c in self.db.cotizaciones if _norm(c["codigo_cotizacion"]) in params]
        elif q.startswith("UPDATE ventasRegistro SET estatus = 'cancelada'"):
            llave = str(params[0]).strip()
            for p in self.db.partidas:
                if str(p["id_ventas"]).strip() == llave and p["estatus"] == "activa":
                    p["estatus"] = "cancelada"
                    self.rowcount += 1
        elif q.startswith("INSERT INTO ventas_cancelaciones"):
            id_ventas, usuario, motivo, fecha = params
            self.db.cancelaciones.append({"id_ventas": id_ventas, "usuario": usuario, "motivo": motivo, "fecha": fecha})
            self.rowcount = 1
        elif q.startswith("UPDATE productos SET stock_bodega"):
            cantidad, sku = params
            if sku in self.db.productos:
                self.db.productos[sku] += cantidad
                self.rowcount = 1
        elif q.startswith("DELETE FROM comisiones_ventas"):
            self.db.comisiones = [c for c in self.db.comisiones if str(c).strip() != str(params[0]).strip()]
            self.rowcount = 1
        elif q.startswith("UPDATE ventasRegistro SET facturada"):
            marcar = q.startswith("UPDATE ventasRegistro SET facturada = 1")
            llave = params[-1]
            for p in self.db.partidas:
                if str(p["id_ventas"]).strip() == llave:
                    p["facturada"], p["factura"] = (1, params[0]) if marcar else (0, None)
                    self.rowcount += 1
        elif q.startswith("UPDATE cotizaciones SET relacion_factura"):
            rel, metodo, fecha, codigo = params
            for c in self.db.cotizaciones:
                if _norm(c["codigo_cotizacion"]) == codigo:
                    c.update(relacion_factura=rel, metodo_pago=metodo, fecha_pago=fecha)
                    self.rowcount += 1
        elif q.startswith("SELECT c.firma_envio"):
            self._filas = [{"firma_envio": c.get("firma_envio")} for c in self.db.cotizaciones
                           if _norm(c["codigo_cotizacion"]) == params[0]]
        elif q.startswith("UPDATE ordenes_venta SET seguimiento_envio"):
            valor, detalle, por, fecha, folio = params
            o = next(x for x in self.db.ordenes if x["folio"] == folio)
            o.update(seguimiento_envio=valor, seguimiento_envio_detalle=detalle, seguimiento_envio_por=por,
                     seguimiento_envio_fecha=fecha,
                     seguimiento_envio_version=int(o.get("seguimiento_envio_version") or 1) + 1)
            self.rowcount = 1
        elif q.startswith("UPDATE ordenes_venta SET"):
            valor, por, fecha, folio = params
            campo = q.split("SET ")[1].split(" =")[0]
            o = next(x for x in self.db.ordenes if x["folio"] == folio)
            c_por, c_fecha = {"factura_enviada": ("factura_enviada_por", "factura_enviada_fecha"),
                              "entregada_mostrador": ("mostrador_por", "mostrador_fecha"),
                              "despachado": ("despachado_por", "despachado_fecha")}[campo]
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
        self.cancelaciones = []
        self.productos = {}
        self.comisiones = []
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
             "despachado": 0, "despachado_por": None, "despachado_fecha": None,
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
avisos = []


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(ordenes_venta, "get_db_connection", lambda: base)
    monkeypatch.setattr(ordenes_venta.mov_reg, "registrar_movimiento", lambda *a, **k: bitacora.append(a))
    monkeypatch.setattr(ordenes_venta, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    monkeypatch.setattr(ordenes_venta, "ahora_mx", lambda: datetime(2026, 5, 5, 12, 0))
    avisos.clear()

    async def _tg(msg):
        avisos.append(("telegram", msg))

    async def _notif(*a, **k):
        avisos.append(("campana", a))

    monkeypatch.setattr(ordenes_venta, "send_telegram_alert", _tg)
    from servicios import notificaciones_service
    monkeypatch.setattr(notificaciones_service, "crear_y_notificar_todos", _notif)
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


def test_despachado_marca_excluye_de_por_despachar_y_se_quita(db):
    db.orden(1); db.partida("1001")
    assert cliente().get("/ordenes-venta?filtro=por_despachar").json()["total"] == 1
    r = cliente("ana").patch("/ordenes-venta/OV-0001/despachado", json={"valor": True})
    assert r.status_code == 200, r.text
    env = r.json()["envio"]
    assert env["despachado"] is True and env["despachado_por"] == "ana"
    assert env["despachado_fecha"].startswith("2026-05-05T12:00")
    assert bitacora[0][0] == "ana" and "Despachado" in bitacora[0][1] and bitacora[0][2] == "Ventas"
    assert cliente().get("/ordenes-venta?filtro=por_despachar").json()["total"] == 0
    # idempotente
    bitacora.clear()
    antes = len(db.updates())
    r2 = cliente("ana").patch("/ordenes-venta/OV-0001/despachado", json={"valor": True})
    assert r2.status_code == 200 and len(db.updates()) == antes and bitacora == []
    # quitar limpia quién y cuándo
    r3 = cliente("ana").patch("/ordenes-venta/OV-0001/despachado", json={"valor": False})
    assert r3.status_code == 200 and r3.json()["envio"]["despachado"] is False
    assert r3.json()["envio"]["despachado_por"] is None and r3.json()["envio"]["despachado_fecha"] is None
    assert cliente().get("/ordenes-venta?filtro=por_despachar").json()["total"] == 1


@pytest.mark.parametrize("ruta", ["factura-enviada", "entregada-mostrador", "despachado"])
def test_orden_cancelada_409_aunque_el_valor_ya_coincida(db, ruta):
    db.orden(1); db.partida("1001", estatus="cancelada", factura="F-1")
    r = cliente().patch(f"/ordenes-venta/OV-0001/{ruta}", json={"valor": False})
    assert r.status_code == 409 and db.updates() == []


@pytest.mark.parametrize("ruta", ["factura-enviada", "entregada-mostrador", "despachado"])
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


# ---------- Seguimiento manual del envío ----------

def _seg(valor, **extra):
    return {"valor": valor, **extra}


def test_seguimiento_se_guarda_y_queda_en_bitacora(db):
    db.orden(1); db.partida("1001")
    r = cliente("ana").patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("en transito"))
    assert r.status_code == 200
    seg = r.json()["seguimiento_envio"]
    assert seg["valor"] == "EN_TRANSITO" and seg["por"] == "ana" and seg["version"] == 2
    assert db.commits == 1 and len(bitacora) == 1 and "En tránsito" in bitacora[0][1]


def test_orden_sin_captura_se_muestra_sin_envio(db):
    db.orden(1); db.partida("1001")
    seg = cliente().get("/ordenes-venta/OV-0001").json()["seguimiento_envio"]
    assert seg["valor"] is None and seg["texto"] == "Sin envío" and seg["por"] is None


def test_seguimiento_otros_exige_detalle_y_otro_valor_lo_descarta(db):
    db.orden(1); db.partida("1001")
    c = cliente()
    assert c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("OTROS")).status_code == 422
    assert c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("OTROS", detalle="  ")).status_code == 422
    assert c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("OTROS", detalle="x" * 256)).status_code == 422
    ok = c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("OTROS", detalle=" Recoge mañana "))
    assert ok.status_code == 200 and ok.json()["seguimiento_envio"]["detalle"] == "Recoge mañana"
    ent = c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("ENTREGADO", detalle="ignorado"))
    assert ent.json()["seguimiento_envio"]["detalle"] is None


@pytest.mark.parametrize("cuerpo", [{}, {"valor": "LLAMAR"}, {"valor": None}, {"valor": ""}])
def test_seguimiento_valor_invalido_422(db, cuerpo):
    db.orden(1); db.partida("1001")
    assert cliente().patch("/ordenes-venta/OV-0001/seguimiento", json=cuerpo).status_code == 422
    assert db.updates() == []


def test_seguimiento_idempotente_no_escribe(db):
    db.orden(1, seguimiento_envio="ENTREGADO"); db.partida("1001")
    r = cliente().patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("ENTREGADO"))
    assert r.status_code == 200 and db.updates() == [] and db.commits == 0 and bitacora == []


def test_seguimiento_version_vieja_409(db):
    db.orden(1, seguimiento_envio="POR_DESPACHAR", seguimiento_envio_version=3); db.partida("1001")
    c = cliente()
    assert c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("ENTREGADO", version=2)).status_code == 409
    assert db.updates() == []
    assert c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("ENTREGADO", version=3)).status_code == 200
    # sin version no se valida (último en guardar gana)
    assert c.patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("EN_TRANSITO")).status_code == 200


def test_seguimiento_cancelada_409_developer_403_y_404(db):
    db.orden(1); db.partida("1001", estatus="cancelada")
    assert cliente().patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("ENTREGADO")).status_code == 409
    db.orden(2); db.partida("1002")
    assert cliente("dev").patch("/ordenes-venta/OV-0002/seguimiento", json=_seg("ENTREGADO")).status_code == 403
    assert cliente().patch("/ordenes-venta/OV-9999/seguimiento", json=_seg("ENTREGADO")).status_code == 404
    assert db.updates() == []


def test_seguimiento_no_cambia_los_filtros_automaticos(db):
    db.orden(1); db.partida("1001")
    cliente().patch("/ordenes-venta/OV-0001/seguimiento", json=_seg("ENTREGADO"))
    assert cliente().get("/ordenes-venta?filtro=por_despachar").json()["total"] == 1


# ---------- Relacionar factura desde la orden ----------

def _cot(codigo="ZTC-1", **extra):
    c = {"codigo_cotizacion": codigo, "cancelada": 0, "vendido": 1, "relacion_factura": None,
         "metodo_pago": None, "fecha_pago": None, "total": 1160.0, "firma_envio": None}
    c.update(extra)
    return c


def _fac(folio="OV-0001", **cuerpo):
    cuerpo.setdefault("factura", "F-100")
    return cliente("ana").patch(f"/ordenes-venta/{folio}/factura", json=cuerpo)


def test_relacionar_factura_marca_partidas_y_cotizacion(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001", facturable=1); db.partida("1001", facturable=1, sku="SKU2")
    db.cotizaciones.append(_cot())
    r = _fac(factura=" F-100 ", metodo_pago="PUE", fecha_pago="2026-05-04")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["factura"]["folio"] == "F-100" and d["factura"]["facturada"] is True
    assert [p["factura"] for p in db.partidas] == ["F-100", "F-100"]
    assert db.cotizaciones[0]["relacion_factura"] == "F-100" and db.cotizaciones[0]["metodo_pago"] == "PUE"
    assert d["factura_cotizacion"]["fecha_pago"].startswith("2026-05-04")
    assert db.commits == 1 and "F-100" in bitacora[0][1] and "OV-0001" in bitacora[0][1] and bitacora[0][2] == "Ventas"
    assert [a[0] for a in avisos] == ["telegram", "campana"]
    assert "ZTC-1" in avisos[0][1] and "F-100" in avisos[0][1]


def test_orden_sin_cotizacion_solo_marca_partidas(db):
    db.orden(1); db.partida("1001", facturable=1)
    r = _fac(metodo_pago="PUE")
    assert r.status_code == 200 and db.partidas[0]["factura"] == "F-100"
    assert not [q for q, _ in db.updates() if q.startswith("UPDATE cotizaciones")]
    assert "ZTC" not in avisos[0][1]


def test_quitar_factura_limpia_partidas_cotizacion_y_baja_factura_enviada(db):
    db.orden(1, cot="ZTC-1", factura_enviada=1, factura_enviada_por="beto", factura_enviada_fecha=datetime(2026, 1, 1))
    db.partida("1001", facturable=1, facturada=1, factura="F-9")
    db.cotizaciones.append(_cot(relacion_factura="F-9", metodo_pago="PUE", fecha_pago=datetime(2026, 2, 2)))
    r = _fac(factura=None)
    assert r.status_code == 200, r.text
    assert db.partidas[0]["factura"] is None and not db.partidas[0]["facturada"]
    assert db.cotizaciones[0]["relacion_factura"] is None and db.cotizaciones[0]["metodo_pago"] is None
    assert r.json()["factura"]["enviada_cliente"] is False
    assert "Quitó" in bitacora[0][1] and avisos == []
    # vuelve a «Por facturar»
    assert cliente().get("/ordenes-venta?filtro=por_facturar").json()["total"] == 1


def test_sin_factura_descarta_metodo_y_fecha(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001", facturada=1, factura="F-9")
    db.cotizaciones.append(_cot(relacion_factura="F-9"))
    assert _fac(factura="  ", metodo_pago="PUE", fecha_pago="2026-01-01").status_code == 200
    assert db.cotizaciones[0]["metodo_pago"] is None and db.cotizaciones[0]["fecha_pago"] is None


def test_factura_idempotente_no_escribe_ni_avisa(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001", facturable=1, facturada=1, factura="F-100")
    db.cotizaciones.append(_cot(relacion_factura="F-100", metodo_pago="PUE", fecha_pago=datetime(2026, 5, 4)))
    r = _fac(metodo_pago="PUE", fecha_pago="2026-05-04")
    assert r.status_code == 200 and db.updates() == [] and db.commits == 0 and bitacora == [] and avisos == []


def test_cambiar_solo_metodo_actualiza_la_cotizacion(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001", facturada=1, factura="F-100")
    db.cotizaciones.append(_cot(relacion_factura="F-100", metodo_pago="PUE"))
    assert _fac(metodo_pago="PPD").status_code == 200
    assert db.cotizaciones[0]["metodo_pago"] == "PPD" and db.commits == 1


def test_orden_no_principal_no_toca_la_cotizacion(db):
    db.orden(1, id_ventas="1001", cot="ZTC-1"); db.partida("1001")
    db.orden(2, id_ventas="1002", cot="ZTC-1"); db.partida("1002")   # OV-2 es la principal
    db.cotizaciones.append(_cot())
    assert _fac("OV-0001").status_code == 200
    assert db.partidas[0]["factura"] == "F-100" and db.cotizaciones[0]["relacion_factura"] is None
    assert _fac("OV-0002", factura="F-200").status_code == 200
    assert db.cotizaciones[0]["relacion_factura"] == "F-200"


def test_cotizacion_cancelada_no_se_toca_pero_la_orden_si_se_factura(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001")
    db.cotizaciones.append(_cot(cancelada=1))
    assert _fac().status_code == 200
    assert db.partidas[0]["factura"] == "F-100" and db.cotizaciones[0]["relacion_factura"] is None


def test_factura_orden_cancelada_409_developer_403_y_404(db):
    db.orden(1); db.partida("1001", estatus="cancelada")
    assert _fac().status_code == 409
    db.orden(2); db.partida("1002")
    assert cliente("dev").patch("/ordenes-venta/OV-0002/factura", json={"factura": "F-1"}).status_code == 403
    assert _fac("OV-9999").status_code == 404
    assert db.updates() == [] and db.commits == 0


@pytest.mark.parametrize("cuerpo", [
    {}, {"factura": "x" * 101}, {"factura": "F-1", "metodo_pago": "m" * 101},
    {"factura": "F-1", "fecha_pago": "04/05/2026"}, {"factura": "F-1", "fecha_pago": "mañana"},
])
def test_factura_cuerpo_invalido_422(db, cuerpo):
    db.orden(1); db.partida("1001")
    assert cliente().patch("/ordenes-venta/OV-0001/factura", json=cuerpo).status_code == 422
    assert db.updates() == []


def test_detalle_trae_datos_de_cotizacion_para_firma_y_complemento(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001")
    db.cotizaciones.append(_cot(firmada=1))
    d = cliente().get("/ordenes-venta/OV-0001").json()
    assert d["cotizacion_datos"] == {"total": 1160.0, "firmada": True}
    db.orden(2); db.partida("1002")
    assert cliente().get("/ordenes-venta/OV-0002").json()["cotizacion_datos"] is None


def test_firma_de_la_orden(db):
    db.orden(1, cot="ZTC-1"); db.partida("1001")
    db.cotizaciones.append(_cot(firma_envio="AAAA"))
    assert cliente().get("/ordenes-venta/OV-0001/firma").json() == {"codigo": "ZTC-1", "firma_base64": "AAAA"}
    db.orden(2); db.partida("1002")
    assert cliente().get("/ordenes-venta/OV-0002/firma").json() == {"codigo": None, "firma_base64": None}
    assert cliente().get("/ordenes-venta/OV-9999/firma").status_code == 404


# ---------- Cancelar la venta (solo gerencia) ----------

@pytest.fixture
def cancelacion(db, monkeypatch):
    """Gerencia = usuario «gerencia»; Oficina se sustituye (su SQL tiene sus propias pruebas)."""
    from servicios import permisos
    monkeypatch.setattr(permisos, "es_gerencia", lambda u: u == "gerencia")
    monkeypatch.setattr(permisos, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    oficina = []
    monkeypatch.setattr(ordenes_venta.ubicacion_oficina, "reponer_oficina",
                        lambda cur, sku, piezas: oficina.append((sku, piezas)) or {"sku": sku})

    async def _proc(cambios, usuario, motivo="venta"):
        oficina.append(("procesado", len(cambios)))

    monkeypatch.setattr(ordenes_venta.ubicacion_oficina, "procesar_cambios", _proc)
    db.oficina = oficina
    return db


def test_cancelar_repone_stock_y_oficina_borra_comision_y_deja_rastro(cancelacion):
    db = cancelacion
    db.orden(1, cot="ZTC-1"); db.partida("1001"); db.partida("1001", sku="SKU2", cantidad=3)
    db.productos.update({"SKU1": 10, "SKU2": 0})
    db.comisiones.append("1001"); db.comisiones.append("9999")
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={"motivo": "  error de captura "})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["estado"] == "cancelada"
    assert d["cancelacion"]["por"] == "gerencia" and d["cancelacion"]["motivo"] == "error de captura"
    assert db.productos == {"SKU1": 12, "SKU2": 3}
    assert ("SKU1", 2) in db.oficina and ("SKU2", 3) in db.oficina
    assert db.comisiones == ["9999"]
    assert all(p["estatus"] == "cancelada" for p in db.partidas)
    assert db.commits == 1 and db.rollbacks == 0
    assert bitacora and "Canceló la venta" in bitacora[0][1]
    assert any(a[0] == "telegram" for a in avisos)


def test_cancelar_motivo_opcional(cancelacion):
    db = cancelacion
    db.orden(1); db.partida("1001"); db.productos["SKU1"] = 0
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 200 and r.json()["cancelacion"]["motivo"] is None


@pytest.mark.parametrize("usuario", ["ana", "dev"])
def test_cancelar_solo_gerencia_403_sin_tocar_nada(cancelacion, usuario):
    db = cancelacion
    db.orden(1); db.partida("1001"); db.productos["SKU1"] = 5
    r = cliente(usuario).post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 403
    assert db.partidas[0]["estatus"] == "activa" and db.productos["SKU1"] == 5 and db.commits == 0


def test_cancelar_404_y_ya_cancelada_409(cancelacion):
    db = cancelacion
    assert cliente("gerencia").post("/ordenes-venta/OV-0009/cancelar", json={}).status_code == 404
    db.orden(1); db.partida("1001", estatus="cancelada")
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 409 and "cancelada" in r.json()["detail"]
    assert db.rollbacks >= 1


def test_cancelar_con_factura_409(cancelacion):
    db = cancelacion
    db.orden(1); db.partida("1001", facturada=1, factura="F-1"); db.productos["SKU1"] = 1
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 409 and "factura" in r.json()["detail"]
    assert db.productos["SKU1"] == 1 and db.partidas[0]["estatus"] == "activa"


def test_cancelar_con_abonos_409(cancelacion):
    db = cancelacion
    db.orden(1); db.partida("1001"); db.abonos.append({"id_ventas": "1001", "saldo_abonado": 50})
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 409 and "abonos" in r.json()["detail"]


def test_cancelar_motivo_largo_422(cancelacion):
    db = cancelacion
    db.orden(1); db.partida("1001")
    assert cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={"motivo": "x" * 501}).status_code == 422


def test_cancelar_sku_sin_producto_avisa_y_no_repone_oficina(cancelacion):
    db = cancelacion
    db.orden(1); db.partida("1001")      # SKU1 no está en db.productos
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 200
    assert any("SKU1" in a for a in r.json()["avisos"])
    assert ("SKU1", 2) not in db.oficina


def test_cancelar_con_guias_activas_avisa_sin_cancelarlas(cancelacion):
    db = cancelacion
    db.orden(1, cot="ZTC-1"); db.partida("1001"); db.productos["SKU1"] = 0; db.guia("ZTC-1", "in_transit")
    r = cliente("gerencia").post("/ordenes-venta/OV-0001/cancelar", json={})
    assert r.status_code == 200 and any("guía" in a for a in r.json()["avisos"])
    assert db.guias[0]["estatus"] == "in_transit"
