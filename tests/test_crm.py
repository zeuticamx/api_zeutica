# Tests del CRM (routers/crm.py + crm_metricas.py): validaciones de Pydantic,
# permisos por rol (vendedor vs gerencia), reglas de cartera/seguimientos/etapas
# y agregaciones de reportes. MySQL y bitácora van simulados; la app de prueba
# monta solo crm.router (el usuario sale del token vía permisos.usuario_autenticado).
from datetime import date, datetime

import mysql.connector
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from servicios import crm_metricas
from servicios import permisos
from routers import crm

AHORA = datetime(2026, 10, 1, 12, 0, 0)
HOY = AHORA.date()


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._resultado = []
        self.rowcount = 0
        self.lastrowid = None

    def execute(self, query, params=None):
        q = " ".join(query.split())
        db = self.db
        db.ejecutados.append((q, params))
        if db.error_en and db.error_en in q:
            raise db.error
        self._resultado, self.rowcount = [], 0

        if q.startswith("SELECT nombre_usuario FROM usuarios WHERE token"):
            u = db.tokens.get(params[0])
            self._resultado = [{"nombre_usuario": u}] if u else []
        elif q.startswith("SELECT nombre_usuario FROM usuarios WHERE nombre_usuario"):
            self._resultado = [{"nombre_usuario": params[0]}] if params[0] in db.usuarios else []
        elif q.startswith("SELECT c.id, c.nombre, c.empresa, c.telefono, c.email, c.usuario AS registrado_por"):
            c = db.clientes.get(params[0])
            if c:
                cc = db.cartera.get(c["id"])
                self._resultado = [{
                    "id": c["id"], "nombre": c["nombre"], "empresa": c.get("empresa"), "telefono": None,
                    "email": None, "registrado_por": c.get("usuario"),
                    "en_cartera": c["id"] if cc else None,
                    "vendedor": cc["vendedor"] if cc else None,
                    "etapa": cc["etapa"] if cc else None,
                    "motivo_perdida": cc.get("motivo_perdida") if cc else None,
                    "etapa_actualizada": None,
                }]
        elif q.startswith("INSERT INTO crm_cartera"):
            db.cartera[params[0]] = {"vendedor": params[1], "etapa": "contacto_inicial"}
            self.rowcount = 1
        elif q.startswith("UPDATE crm_cartera SET etapa"):
            db.cartera[params[3]].update({"etapa": params[0], "motivo_perdida": params[1]})
            self.rowcount = 1
        elif q.startswith("UPDATE crm_cartera SET vendedor"):
            db.cartera[params[1]]["vendedor"] = params[0]
            self.rowcount = 1
        elif q.startswith("INSERT INTO crm_etapas_historial"):
            db.historial.append(params)
            self.rowcount = 1
        elif q.startswith("SELECT id, cliente_id, COALESCE(vendido, 0) AS vendido, COALESCE(cancelada, 0) AS cancelada FROM cotizaciones WHERE codigo_cotizacion = %s FOR UPDATE"):
            c = db.cotizaciones.get(params[0])
            self._resultado = [dict(c, id=900)] if c else []
        elif q.startswith("UPDATE cotizaciones SET cliente_id = %s WHERE codigo_cotizacion = %s AND cliente_id IS NULL"):
            c = db.cotizaciones.get(params[1])
            if c and c["cliente_id"] is None and not db.ligado_por_otro:
                c["cliente_id"] = params[0]
                self.rowcount = 1
        elif q.startswith("UPDATE crm_interacciones SET seguimiento_cerrado = 1, version = version + 1 WHERE cliente_id"):
            if "cotizacion_codigo = %s" in q:
                self.rowcount = db.abiertos_folio.get(params[1], 0)
            else:  # interacción general: solo los seguimientos sin folio
                self.rowcount = db.abiertos.get(params[0], 0)
        elif q.startswith("INSERT INTO crm_interacciones"):
            self.lastrowid = 501
            self.rowcount = 1
        elif q.startswith("SELECT i.id, i.vendedor, COALESCE(cc.vendedor, i.vendedor) AS dueno"):
            i = db.interacciones.get(params[0])
            self._resultado = [{
                "id": params[0], "vendedor": i["vendedor"],
                "dueno": i.get("dueno", i["vendedor"]), "cliente": i.get("cliente", "Cliente X"),
                "version": i.get("version", 1), "editado_por": i.get("editado_por"),
            }] if i else []
        elif q.startswith("UPDATE crm_interacciones SET eliminado = 1"):
            self.rowcount = 1 if params[0] in db.interacciones else 0
        elif q.startswith("SELECT e.id, e.cliente_id"):
            if "WHERE e.id = %s" in q:
                # Autorización puntual: solo si el id coincide.
                if db.evento and params and params[0] == db.evento.get("id"):
                    self._resultado = [dict(db.evento)]
            else:
                # Lista de la agenda: sale del mecanismo genérico de respuestas.
                for marca, filas in db.respuestas:
                    if marca in q:
                        self._resultado = [dict(f) for f in filas]
                        break
        elif q.startswith("UPDATE crm_interacciones SET"):
            db.interacciones_update.append((q, params))
            self.rowcount = db.filas_update
        elif q.startswith("INSERT INTO crm_eventos"):
            db.eventos_insert.append(params)
            self.lastrowid = 701
            self.rowcount = 1
        elif q.startswith("UPDATE crm_eventos SET eliminado = 1"):
            self.rowcount = 1 if db.evento else 0
        elif q.startswith("UPDATE crm_eventos SET"):
            db.eventos_update.append((q, params))
            self.rowcount = db.filas_update
        else:
            for marca, filas in db.respuestas:
                if marca in q:
                    self._resultado = [dict(f) for f in filas]
                    break

    def fetchone(self):
        return self._resultado[0] if self._resultado else None

    def fetchall(self):
        return list(self._resultado)

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.tokens = {"tok-ger": "gerencia", "tok-ana": "ana", "tok-luis": "luis"}
        self.usuarios = {"gerencia", "ana", "luis"}
        # 1: sin dueño · 2: registrado por luis (sin CRM) · 3: cartera de ana · 4: cartera de luis
        self.clientes = {
            1: {"id": 1, "nombre": "Sin Dueño SA", "usuario": ""},
            2: {"id": 2, "nombre": "Alta de Luis", "usuario": "luis"},
            3: {"id": 3, "nombre": "Cliente Ana", "usuario": "gerencia"},
            4: {"id": 4, "nombre": "Cliente Luis", "usuario": "ana"},
        }
        self.cartera = {
            3: {"vendedor": "ana", "etapa": "en_seguimiento"},
            4: {"vendedor": "luis", "etapa": "cotizado"},
        }
        # 12: la escribió luis, pero el cliente ya es de la cartera de ana (reasignado)
        self.interacciones = {10: {"vendedor": "ana"}, 11: {"vendedor": "luis"}, 12: {"vendedor": "luis", "dueno": "ana"}}
        self.abiertos = {3: 2}  # seguimientos abiertos por cliente
        self.abiertos_folio = {"ZTC-1": 1}  # seguimientos abiertos por folio de cotización
        self.cotizaciones = {
            "ZTC-1": {"cliente_id": 3, "vendido": 0, "cancelada": 0},
            "ZTC-2": {"cliente_id": None, "vendido": 0, "cancelada": 0},
            "ZTC-3": {"cliente_id": 4, "vendido": 0, "cancelada": 0},
            "ZTC-V": {"cliente_id": 3, "vendido": 1, "cancelada": 0},
            "ZTC-C": {"cliente_id": 3, "vendido": 0, "cancelada": 1},
        }
        self.ligado_por_otro = False  # simula que otra sesión liga el folio entre el SELECT y el UPDATE
        self.historial = []
        self.evento = None            # fila única para SELECT e.id (autorización)
        self.eventos_insert = []      # params de INSERT INTO crm_eventos
        self.eventos_update = []      # (sql, params) de UPDATE crm_eventos
        self.interacciones_update = []  # (sql, params) de UPDATE crm_interacciones SET (edición)
        self.filas_update = 1         # rowcount de esos UPDATE; 0 simula que la versión ya cambió
        self.historial = []
        self.respuestas = []    # (fragmento de SQL, filas) para consultas de lectura
        self.ejecutados = []
        self.commits = 0
        self.rollbacks = 0
        self.error_en = None
        self.error = None

    def cursor(self, dictionary=False):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def consultas(self, inicio):
        return [(q, p) for q, p in self.ejecutados if q.startswith(inicio)]


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(crm, "get_db_connection", lambda: base)
    monkeypatch.setattr(permisos, "get_db_connection", lambda: base)
    monkeypatch.setattr(crm, "ahora_mx", lambda: AHORA)
    monkeypatch.setattr(crm, "hoy_mx", lambda: HOY)
    monkeypatch.setenv("USUARIOS_GERENCIA", "gerencia")
    movimientos = []
    monkeypatch.setattr(crm.mov_reg, "registrar_movimiento", lambda *a, **k: movimientos.append(a))
    base.movimientos = movimientos
    alertas = []

    async def _telegram(mensaje, *a, **k):
        alertas.append(mensaje)

    monkeypatch.setattr(crm, "send_telegram_alert", _telegram)
    base.alertas = alertas
    return base


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(crm.router)
    return TestClient(app)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


ANA, LUIS, GER = auth("tok-ana"), auth("tok-luis"), auth("tok-ger")


# ---------- Validaciones ----------

def test_registro_minimo_solo_cliente_y_tipo(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "llamada"}, headers=ANA)
    assert r.status_code == 200
    assert r.json()["id"] == 501
    (_, p), = db.consultas("INSERT INTO crm_interacciones")
    # cliente, vendedor (del token), tipo, fecha=ahora, resto vacío
    assert p == (3, "ana", "llamada", AHORA, None, None, None, None)
    assert db.commits == 1


@pytest.mark.parametrize("payload", [
    {"cliente_id": 3},                                   # falta tipo
    {"cliente_id": 3, "tipo": "fax"},                    # tipo inválido
    {"tipo": "llamada"},                                 # falta cliente
    {"cliente_id": 0, "tipo": "llamada"},                # id no positivo
    {"cliente_id": 3, "tipo": "correo", "resultado": "quizas"},
    {"cliente_id": 3, "tipo": "correo", "notas": "x" * 2001},
    {"cliente_id": 3, "tipo": "correo", "proxima_fecha": "2026-09-30"},       # compromiso en el pasado
    {"cliente_id": 3, "tipo": "correo", "fecha": "2026-10-01T13:00:00"},      # interacción en el futuro
    {"cliente_id": 3, "tipo": "correo", "etapa": "negociando"},
])
def test_payload_invalido_da_422_y_no_escribe(client, db, payload):
    r = client.post("/crm/interacciones", json=payload, headers=ANA)
    assert r.status_code == 422
    assert db.consultas("INSERT") == [] and db.commits == 0


def test_proxima_fecha_hoy_es_valida_y_textos_se_recortan(client, db):
    r = client.post("/crm/interacciones", json={
        "cliente_id": 3, "tipo": "whatsapp", "notas": "  pidió precios  ", "proxima_accion": "   ",
        "proxima_fecha": HOY.isoformat(), "fecha": "2026-10-01T09:30:00",
    }, headers=ANA)
    assert r.status_code == 200
    (_, p), = db.consultas("INSERT INTO crm_interacciones")
    assert p[3] == datetime(2026, 10, 1, 9, 30) and p[5] == "pidió precios" and p[6] is None and p[7] == HOY


def test_interaccion_de_dias_anteriores_conserva_la_fecha_capturada(client, db):
    r = client.post("/crm/interacciones", json={
        "cliente_id": 3, "tipo": "llamada", "notas": "Visita del lunes", "fecha": "2026-09-25T16:45:00",
    }, headers=ANA)
    assert r.status_code == 200
    (_, p), = db.consultas("INSERT INTO crm_interacciones")
    assert p[3] == datetime(2026, 9, 25, 16, 45)


def test_cliente_inexistente_da_404(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 999, "tipo": "llamada"}, headers=ANA)
    assert r.status_code == 404


@pytest.mark.parametrize("ruta", ["/crm/metricas/resumen", "/crm/metricas/embudo", "/crm/interacciones"])
def test_rango_de_fechas_invertido_o_enorme_da_422(client, db, ruta):
    assert client.get(ruta, params={"desde": "2026-10-02", "hasta": "2026-10-01"}, headers=GER).status_code == 422
    assert client.get(ruta, params={"desde": "2025-01-01", "hasta": "2026-10-01"}, headers=GER).status_code == 422


def test_editar_sin_campos_da_422(client, db):
    assert client.patch("/crm/interacciones/10", json={}, headers=ANA).status_code == 422


def test_cambio_de_etapa_invalida_da_422(client, db):
    assert client.patch("/crm/clientes/3/etapa", json={"etapa": "ganadisimo"}, headers=ANA).status_code == 422


# ---------- Autenticación y permisos ----------

def test_sin_token_o_token_invalido_rechaza(client, db):
    assert client.get("/crm/seguimientos").status_code in (401, 403)
    assert client.get("/crm/seguimientos", headers=auth("nope")).status_code == 401


def _como_developer(db, monkeypatch):
    db.tokens["tok-dev"] = "dev"
    db.usuarios.add("dev")
    monkeypatch.setattr(permisos, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    monkeypatch.setattr(crm, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    return auth("tok-dev")


@pytest.mark.parametrize("cliente_id", [4, 2])  # 4: cartera de luis · 2: lo dio de alta luis
def test_developer_no_escribe_en_cliente_de_otro(client, db, monkeypatch, cliente_id):
    dev = _como_developer(db, monkeypatch)
    assert client.post("/crm/interacciones", json={"cliente_id": cliente_id, "tipo": "llamada"}, headers=dev).status_code == 403
    assert client.patch(f"/crm/clientes/{cliente_id}/etapa", json={"etapa": "ganado"}, headers=dev).status_code == 403
    assert client.post("/crm/eventos", json={
        "cliente_id": cliente_id, "tipo": "cita", "titulo": "Visita", "inicio": "2026-10-05T10:00:00",
    }, headers=dev).status_code == 403
    # leer sí: ficha e historial del cliente
    assert client.get(f"/crm/clientes/{cliente_id}", headers=dev).status_code == 200
    assert client.get("/crm/interacciones", params={"cliente_id": cliente_id}, headers=dev).status_code == 200
    assert db.consultas("INSERT") == [] and db.consultas("UPDATE") == []


@pytest.mark.parametrize("cliente_id", [4, 2])
def test_cartera_abierta_vendedor_opera_cliente_de_otro_sin_quitarle_el_dueno(client, db, cliente_id):
    assert client.post("/crm/interacciones", json={"cliente_id": cliente_id, "tipo": "llamada"}, headers=ANA).status_code == 200
    assert client.patch(f"/crm/clientes/{cliente_id}/etapa", json={"etapa": "ganado"}, headers=ANA).status_code == 200
    assert client.post("/crm/eventos", json={
        "cliente_id": cliente_id, "tipo": "cita", "titulo": "Visita", "inicio": "2026-10-05T10:00:00",
    }, headers=ANA).status_code == 200
    assert client.get("/crm/interacciones", params={"cliente_id": cliente_id}, headers=ANA).status_code == 200
    assert db.cartera[cliente_id]["vendedor"] == "luis"  # el dueño no cambia
    assert db.consultas("INSERT INTO crm_interacciones")[0][1][1] == "ana"  # el autor es quien registra


# ---------- Ficha abierta y puede_editar (spec 001, T4) ----------

def test_ficha_de_cliente_ajeno_da_200_con_campos_de_s1_sin_filtrar_internos(client, db):
    db.respuestas.append(("FROM crm_interacciones WHERE cliente_id", [{"id": 9, "vendedor": "luis", "notas": "n"}]))
    r = client.get("/crm/clientes/4", headers=ANA)
    assert r.status_code == 200
    cuerpo = r.json()
    cli = cuerpo["cliente"]
    assert cli["id"] == 4 and cli["nombre"] == "Cliente Luis" and cli["vendedor"] == "luis" and cli["etapa"] == "cotizado"
    for campo in ("empresa", "telefono", "email", "motivo_perdida", "etapa_actualizada"):
        assert campo in cli
    assert "en_cartera" not in cli and "registrado_por" not in cli
    assert cuerpo["interacciones"][0]["notas"] == "n" and "historial_etapas" in cuerpo
    assert cuerpo["puede_editar"] is True  # cartera abierta: un vendedor puede operar clientes ajenos


def test_ficha_filtra_interacciones_por_cotizacion(client, db):
    db.respuestas.append(("FROM crm_interacciones WHERE cliente_id", [
        {"id": 9, "notas": "de la cotización", "cotizacion_codigo": "ZTC-1"},
    ]))
    r = client.get("/crm/clientes/3", params={"cotizacion_codigo": " ztc-1 "}, headers=ANA)
    assert r.status_code == 200
    assert r.json()["interacciones"][0]["cotizacion_codigo"] == "ZTC-1"
    consulta, params = [e for e in db.ejecutados if "FROM crm_interacciones WHERE cliente_id" in e[0]][-1]
    assert "cotizacion_codigo = %s" in consulta and params == (3, "ZTC-1")
    # Sin filtro (o vacío) sigue devolviendo todas las interacciones del cliente.
    r2 = client.get("/crm/clientes/3", params={"cotizacion_codigo": "  "}, headers=ANA)
    assert r2.status_code == 200
    consulta2, params2 = [e for e in db.ejecutados if "FROM crm_interacciones WHERE cliente_id" in e[0]][-1]
    assert "cotizacion_codigo = %s" not in consulta2 and params2 == (3,)


def test_ficha_inexistente_da_404(client, db):
    assert client.get("/crm/clientes/999", headers=ANA).status_code == 404


def test_ficha_puede_editar_para_todo_vendedor_y_gerencia(client, db):
    assert client.get("/crm/clientes/3", headers=ANA).json()["puede_editar"] is True      # dueña
    assert client.get("/crm/clientes/3", headers=GER).json()["puede_editar"] is True      # gerencia
    assert client.get("/crm/clientes/3", headers=LUIS).json()["puede_editar"] is True     # otro vendedor: cartera abierta
    assert client.get("/crm/clientes/2", headers=LUIS).json()["puede_editar"] is True     # dueño provisional (alta)


def test_ficha_developer_ve_todo_pero_no_puede_editar(client, db, monkeypatch):
    db.tokens["tok-dev"] = "dev"
    db.usuarios.add("dev")
    monkeypatch.setattr(permisos, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    monkeypatch.setattr(crm, "nivel_usuario", lambda u: "developer" if u == "dev" else "ventas")
    r = client.get("/crm/clientes/3", headers=auth("tok-dev"))
    assert r.status_code == 200 and r.json()["puede_editar"] is False


def test_cartera_abierta_no_abre_reasignar_vendedor(client, db):
    assert client.put("/crm/clientes/4/vendedor", json={"vendedor": "ana"}, headers=ANA).status_code == 403


def test_dueno_provisional_es_quien_dio_de_alta(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 2, "tipo": "correo"}, headers=LUIS)
    assert r.status_code == 200
    assert db.cartera[2] == {"vendedor": "luis", "etapa": "contacto_inicial"}


def test_cliente_sin_dueno_lo_toma_quien_registra(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 1, "tipo": "llamada"}, headers=ANA)
    assert r.status_code == 200
    assert db.cartera[1]["vendedor"] == "ana"


def test_gerencia_registra_en_cualquier_cliente_sin_quitar_al_dueno(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 2, "tipo": "reunion"}, headers=GER)
    assert r.status_code == 200
    assert db.cartera[2]["vendedor"] == "luis"
    assert db.consultas("INSERT INTO crm_interacciones")[0][1][1] == "gerencia"


def test_bitacora_es_de_lectura_abierta_y_vendedor_solo_filtra(client, db):
    # sin ?vendedor= cualquier sesión ve la del equipo (no se limita a lo suyo)
    assert client.get("/crm/interacciones", headers=ANA).status_code == 200
    q, p = db.consultas("SELECT COUNT(*)")[0]
    assert "i.vendedor" not in q
    # con ?vendedor= solo filtra
    client.get("/crm/interacciones", params={"vendedor": "luis"}, headers=ANA)
    q, p = db.consultas("SELECT COUNT(*)")[-1]
    assert "i.vendedor IN (%s)" in q and "luis" in p and "ana" not in p


def test_bitacora_de_gerencia_filtra_por_varios_vendedores_y_tipos(client, db):
    db.respuestas.append(("SELECT COUNT(*)", [{"total": 2}]))
    r = client.get("/crm/interacciones", params=[("vendedor", "ana"), ("vendedor", "luis"), ("tipo", "llamada")], headers=GER)
    assert r.status_code == 200 and r.json()["total"] == 2
    q, p = db.consultas("SELECT COUNT(*)")[0]
    assert "i.vendedor IN (%s, %s)" in q and "i.tipo IN (%s)" in q
    assert p[2:] == ("ana", "luis", "llamada")


def test_bitacora_por_cliente_ajeno_es_de_lectura_abierta(client, db):
    assert client.get("/crm/interacciones", params={"cliente_id": 4}, headers=ANA).status_code == 200


def test_listado_de_clientes_es_abierto_y_solo_mios_acota(client, db):
    client.get("/crm/clientes", params={"q": "sa"}, headers=ANA)
    q, p = db.ejecutados[-1]
    assert "COALESCE(cc.vendedor" not in q.rsplit("WHERE", 1)[1] and "ana" not in p and p[-1] == 20
    client.get("/crm/clientes", params={"solo_mios": True}, headers=ANA)
    q, p = db.ejecutados[-1]
    assert "IS NULL" not in q and p == ("ana", 20)
    client.get("/crm/clientes", params={"vendedor": "luis"}, headers=ANA)
    assert db.ejecutados[-1][1] == ("luis", 20)


def test_buscador_de_gerencia_ve_todo_o_filtra_por_vendedor(client, db):
    client.get("/crm/clientes", headers=GER)
    q, p = db.ejecutados[-1]
    assert p == (20,)
    client.get("/crm/clientes", params={"vendedor": "luis", "solo_mios": True}, headers=GER)
    assert db.ejecutados[-1][1] == ("luis", 20)


def test_seguimientos_los_ve_todo_el_equipo_y_vendedor_solo_filtra(client, db):
    assert client.get("/crm/seguimientos", headers=ANA).status_code == 200
    assert db.ejecutados[-1][1] == (date(2026, 10, 8),)  # sin filtro de dueño
    client.get("/crm/seguimientos", params={"vendedor": "luis"}, headers=ANA)
    assert db.ejecutados[-1][1] == (date(2026, 10, 8), "luis")
    client.get("/crm/seguimientos", params={"vendedor": "luis"}, headers=GER)
    assert db.ejecutados[-1][1] == (date(2026, 10, 8), "luis")


def test_seguimientos_devuelve_version_y_quien_edito(client, db):
    client.get("/crm/seguimientos", headers=ANA)
    q, _ = db.consultas("SELECT i.id, i.cliente_id")[-1]
    assert "i.version" in q and "i.editado_por" in q and "i.fecha_editado" in q


def test_folio_de_cotizacion_se_expone_en_seguimientos_bitacora_ficha_y_agenda(client, db):
    client.get("/crm/seguimientos", headers=ANA)
    q, _ = db.consultas("SELECT i.id, i.cliente_id")[-1]
    assert "i.cotizacion_codigo" in q
    client.get("/crm/interacciones", headers=ANA)
    q, _ = db.consultas("SELECT i.id, i.cliente_id")[-1]
    assert "i.cotizacion_codigo" in q
    client.get("/crm/clientes/3", headers=ANA)
    q, _ = db.consultas("SELECT id, vendedor, tipo")[-1]
    assert "cotizacion_codigo" in q
    client.get("/crm/agenda", params={"desde": "2026-10-01", "hasta": "2026-10-07"}, headers=ANA)
    qs = [q for q, _ in db.ejecutados if "AS seguimiento_id" in q]
    assert qs and "i.cotizacion_codigo" in qs[-1]


def test_busqueda_q_incluye_el_folio_de_cotizacion(client, db):
    client.get("/crm/seguimientos", params={"q": "ZTC-9"}, headers=ANA)
    q, p = db.ejecutados[-1]
    assert "i.cotizacion_codigo LIKE" in q and "%ZTC-9%" in p
    client.get("/crm/interacciones", params={"q": "ZTC-9"}, headers=ANA)
    q, p = db.ejecutados[-1]
    assert "i.cotizacion_codigo LIKE" in q and "%ZTC-9%" in p


@pytest.mark.parametrize("ruta", ["/crm/metricas/resumen", "/crm/metricas/embudo", "/crm/vendedores"])
def test_metricas_y_vendedores_son_de_lectura_abierta(client, db, ruta):
    assert client.get(ruta, headers=ANA).status_code == 200
    assert client.get(ruta, headers=GER).status_code == 200
    assert client.get(ruta).status_code in (401, 403)  # sin sesión no


def test_asignar_vendedor_y_exportar_siguen_siendo_de_gerencia(client, db):
    assert client.put("/crm/clientes/4/vendedor", json={"vendedor": "ana"}, headers=ANA).status_code == 403
    assert client.get("/crm/interacciones/exportar", headers=ANA).status_code == 403


def test_eliminar_interaccion_solo_autor_o_gerencia(client, db):
    # ajeno (no es el autor): 403 y no escribe, aunque sea el dueño actual del cliente
    assert client.delete("/crm/interacciones/11", headers=ANA).status_code == 403
    assert client.delete("/crm/interacciones/12", headers=ANA).status_code == 403  # ana es dueña, luis autor
    assert db.consultas("UPDATE") == []
    # el autor puede borrar lo suyo
    r = client.delete("/crm/interacciones/10", headers=ANA)
    assert r.status_code == 200 and r.json()["eliminado"] is True
    assert client.delete("/crm/interacciones/12", headers=LUIS).status_code == 200
    # gerencia borra cualquiera; inexistente da 404
    assert client.delete("/crm/interacciones/11", headers=GER).status_code == 200
    assert client.delete("/crm/interacciones/999", headers=GER).status_code == 404


def test_eliminar_interaccion_queda_en_mov_reg(client, db):
    client.delete("/crm/interacciones/10", headers=ANA)
    assert any("ana" == m[0] and "10" in m[1] and m[2] == "CRM" for m in db.movimientos)


def test_cualquier_sesion_edita_una_interaccion_ajena_y_queda_el_rastro(client, db):
    # 11 es de luis; ana no es autora ni dueña, aun así aplica el cambio
    r = client.patch("/crm/interacciones/11", json={"notas": " x "}, headers=ANA)
    assert r.status_code == 200 and r.json()["version"] == 2
    q, p = db.interacciones_update[0]
    assert q == ("UPDATE crm_interacciones SET notas = %s, version = version + 1, editado_por = %s, "
                 "fecha_editado = %s WHERE id = %s AND eliminado = 0")
    assert p == ("x", "ana", AHORA, 11)
    # mov_reg dice de quién era y quién lo hizo
    (m,) = [m for m in db.movimientos if "11" in m[1]]
    assert m[0] == "ana" and "luis" in m[1] and m[2] == "CRM"


def test_editar_lo_propio_o_siendo_gerencia_no_marca_actividad_ajena(client, db):
    client.patch("/crm/interacciones/10", json={"seguimiento_cerrado": True, "notas": " ok "}, headers=ANA)
    q, p = db.interacciones_update[0]
    assert q.startswith("UPDATE crm_interacciones SET notas = %s, seguimiento_cerrado = %s, version = version + 1")
    assert p[:2] == ("ok", 1)
    assert "actividad de" not in db.movimientos[0][1]
    assert db.alertas == []
    # gerencia: sigue pudiendo, queda el rastro pero sin aviso a Telegram
    assert client.patch("/crm/interacciones/11", json={"notas": "y"}, headers=GER).status_code == 200
    assert "actividad de luis" in db.movimientos[-1][1] and db.alertas == []
    assert client.patch("/crm/interacciones/999", json={"notas": "y"}, headers=GER).status_code == 404


def test_developer_no_aplica_cambios_en_actividades_ajenas(client, db, monkeypatch):
    monkeypatch.setattr(crm, "nivel_usuario", lambda u: "developer" if u == "ana" else "ventas")
    assert client.patch("/crm/interacciones/11", json={"notas": "x"}, headers=ANA).status_code == 403
    assert db.interacciones_update == [] and db.movimientos == []
    # lo suyo sí
    assert client.patch("/crm/interacciones/10", json={"notas": "x"}, headers=ANA).status_code == 200


def test_editar_con_version_vieja_da_409_y_no_registra(client, db):
    db.filas_update = 0  # el UPDATE ... AND version = %s no encontró fila: alguien la cambió antes
    r = client.patch("/crm/interacciones/11", json={"notas": "x", "version": 3}, headers=ANA)
    assert r.status_code == 409 and "Recarga" in r.json()["detail"]
    q, p = db.interacciones_update[0]
    assert q.endswith("AND version = %s") and p[-1] == 3
    assert db.commits == 0 and db.rollbacks == 1 and db.movimientos == [] and db.alertas == []


def test_editar_con_version_vigente_sube_la_version(client, db):
    db.interacciones[11]["version"] = 4
    r = client.patch("/crm/interacciones/11", json={"notas": "x", "version": 4}, headers=ANA)
    assert r.status_code == 200 and r.json()["version"] == 5


def test_solo_la_version_no_cuenta_como_cambio(client, db):
    assert client.patch("/crm/interacciones/10", json={"version": 1}, headers=ANA).status_code == 422
    assert db.interacciones_update == []


def test_cambio_ajeno_avisa_a_telegram_solo_la_primera_vez_de_cada_persona(client, db):
    client.patch("/crm/interacciones/11", json={"notas": "x"}, headers=ANA)
    (msg,) = db.alertas
    assert "Cambio sobre seguimiento ajeno" in msg and "luis" in msg and "ana" in msg
    db.interacciones[11]["editado_por"] = "ana"  # ya era quien lo tocó por última vez
    client.patch("/crm/interacciones/11", json={"notas": "y"}, headers=ANA)
    assert len(db.alertas) == 1
    client.patch("/crm/interacciones/10", json={"notas": "z"}, headers=ANA)  # lo suyo: sin aviso
    assert len(db.alertas) == 1


def test_editar_interaccion_queda_en_mov_reg(client, db):
    client.patch("/crm/interacciones/10", json={"notas": "z"}, headers=ANA)
    assert any(m[0] == "ana" and "10" in m[1] and m[2] == "CRM" for m in db.movimientos)


def test_editar_proxima_fecha_pasada_da_422_y_no_escribe(client, db):
    r = client.patch("/crm/interacciones/10", json={"proxima_fecha": "2026-09-01"}, headers=ANA)
    assert r.status_code == 422
    assert db.consultas("UPDATE") == []


def test_seguimientos_devuelve_el_autor(client, db):
    client.get("/crm/seguimientos", headers=GER)
    q, _ = db.consultas("SELECT i.id, i.cliente_id")[-1]
    assert "i.vendedor AS autor" in q


def test_asignar_vendedor_solo_gerencia_y_usuario_existente(client, db):
    assert client.put("/crm/clientes/4/vendedor", json={"vendedor": "ana"}, headers=ANA).status_code == 403
    assert client.put("/crm/clientes/4/vendedor", json={"vendedor": "fantasma"}, headers=GER).status_code == 422
    assert client.put("/crm/clientes/999/vendedor", json={"vendedor": "ana"}, headers=GER).status_code == 404
    r = client.put("/crm/clientes/4/vendedor", json={"vendedor": "ana"}, headers=GER)
    assert r.status_code == 200 and r.json()["vendedor_anterior"] == "luis"
    assert db.cartera[4]["vendedor"] == "ana"
    # cliente que aún no estaba en el CRM: entra con la etapa inicial
    assert client.put("/crm/clientes/1/vendedor", json={"vendedor": "luis"}, headers=GER).status_code == 200
    assert db.cartera[1] == {"vendedor": "luis", "etapa": "contacto_inicial"}


# ---------- Reglas de negocio ----------

def test_primera_interaccion_mete_al_cliente_al_crm_con_historial(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 1, "tipo": "llamada"}, headers=ANA)
    assert r.json()["etapa"] == "contacto_inicial"
    assert db.historial == [(1, "ana")]  # (cliente, usuario); etapa NULL → contacto_inicial va en el SQL


def test_nueva_interaccion_cierra_seguimientos_abiertos_antes_de_insertar(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "llamada"}, headers=ANA)
    assert r.json()["seguimientos_cerrados"] == 2
    orden = [q.split(" WHERE")[0] for q, _ in db.ejecutados if q.startswith(("UPDATE crm_interacciones", "INSERT INTO crm_interacciones"))]
    assert orden == ["UPDATE crm_interacciones SET seguimiento_cerrado = 1, version = version + 1", "INSERT INTO crm_interacciones (cliente_id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"]


def test_cambio_de_etapa_en_la_misma_captura(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "correo", "etapa": "cotizado"}, headers=ANA)
    assert r.json()["etapa"] == "cotizado"
    assert db.cartera[3]["etapa"] == "cotizado"
    assert db.historial == [(3, "en_seguimiento", "cotizado", "ana")]
    assert db.commits == 1


def test_etapa_seguimiento_a_cotizacion(client, db):
    r = client.patch("/crm/clientes/3/etapa", json={"etapa": "seg_cotizacion"}, headers=ANA)
    assert r.status_code == 200 and r.json()["etapa"] == "seg_cotizacion"
    assert db.cartera[3]["etapa"] == "seg_cotizacion"
    assert db.historial == [(3, "en_seguimiento", "seg_cotizacion", "ana")]


def test_perdido_guarda_motivo_y_otras_etapas_lo_limpian(client, db):
    r = client.patch("/crm/clientes/3/etapa", json={"etapa": "perdido", "motivo_perdida": " precio "}, headers=ANA)
    assert r.status_code == 200 and r.json()["cambio"] is True
    assert db.cartera[3]["motivo_perdida"] == "precio"
    client.patch("/crm/clientes/3/etapa", json={"etapa": "en_seguimiento", "motivo_perdida": "ignorado"}, headers=ANA)
    assert db.cartera[3]["motivo_perdida"] is None
    assert [h[2] for h in db.historial] == ["perdido", "en_seguimiento"]


def test_misma_etapa_no_genera_historial(client, db):
    r = client.patch("/crm/clientes/3/etapa", json={"etapa": "en_seguimiento"}, headers=ANA)
    assert r.json()["cambio"] is False
    assert db.historial == [] and db.movimientos == []


def test_error_de_mysql_da_500_con_rollback(client, db):
    db.error_en = "INSERT INTO crm_interacciones"
    db.error = mysql.connector.Error("boom")
    r = client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "llamada"}, headers=ANA)
    assert r.status_code == 500
    assert db.rollbacks == 1 and db.commits == 0


# ---------- Interacciones con folio de cotización (spec 002, T4) ----------

def _con_folio(folio="ZTC-1", cliente=3, **extra):
    return {"cliente_id": cliente, "tipo": "llamada", "cotizacion_codigo": folio, **extra}


def test_sin_folio_cierra_solo_los_seguimientos_generales_del_cliente(client, db):
    r = client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "llamada"}, headers=ANA)
    assert r.json()["seguimientos_cerrados"] == 2
    assert "cotizacion_codigo" not in r.json()
    assert db.consultas("SELECT id, cliente_id, COALESCE(vendido") == []
    (qc, pc), = db.consultas("UPDATE crm_interacciones SET seguimiento_cerrado")
    assert "cotizacion_codigo IS NULL" in qc and pc == (3,)
    (q, _), = db.consultas("INSERT INTO crm_interacciones")
    assert "cotizacion_codigo" not in q


def test_con_folio_cierra_solo_los_seguimientos_de_ese_folio_y_lo_guarda(client, db):
    r = client.post("/crm/interacciones", json=_con_folio(" ztc-1 "), headers=ANA)
    assert r.status_code == 200
    assert r.json()["seguimientos_cerrados"] == 1 and r.json()["cotizacion_codigo"] == "ZTC-1"
    cierres = db.consultas("UPDATE crm_interacciones SET seguimiento_cerrado")
    assert len(cierres) == 1
    q, p = cierres[0]
    assert "cotizacion_codigo = %s" in q and p == (3, "ZTC-1")
    (qi, pi), = db.consultas("INSERT INTO crm_interacciones")
    assert "cotizacion_codigo" in qi and pi[-1] == "ZTC-1"
    assert db.commits == 1


def test_con_folio_queda_en_mov_reg_y_telegram(client, db):
    client.post("/crm/interacciones", json=_con_folio(), headers=ANA)
    assert "ZTC-1" in db.movimientos[0][1]
    assert "ZTC-1" in db.alertas[0]


def test_con_folio_etapa_solo_si_viene(client, db):
    client.post("/crm/interacciones", json=_con_folio(), headers=ANA)
    assert db.historial == [] and db.cartera[3]["etapa"] == "en_seguimiento"
    client.post("/crm/interacciones", json=_con_folio(etapa="cotizado"), headers=ANA)
    assert db.cartera[3]["etapa"] == "cotizado"


def test_con_folio_cliente_sin_cartera_se_asegura_igual_que_hoy(client, db):
    db.cotizaciones["ZTC-2"]["cliente_id"] = 1
    r = client.post("/crm/interacciones", json=_con_folio("ZTC-2", cliente=1), headers=ANA)
    assert r.status_code == 200 and db.historial == [(1, "ana")]


def test_folio_inexistente_da_422_y_no_escribe(client, db):
    r = client.post("/crm/interacciones", json=_con_folio("ZTC-X"), headers=ANA)
    assert r.status_code == 422 and db.consultas("INSERT INTO crm_interacciones") == [] and db.commits == 0


def test_folio_de_otro_cliente_da_422(client, db):
    r = client.post("/crm/interacciones", json=_con_folio("ZTC-3", cliente=3), headers=ANA)
    assert r.status_code == 422 and db.consultas("INSERT INTO crm_interacciones") == [] and db.commits == 0


@pytest.mark.parametrize("folio", ["ZTC-V", "ZTC-C"])
def test_folio_vendido_o_cancelado_da_409(client, db, folio):
    r = client.post("/crm/interacciones", json=_con_folio(folio), headers=ANA)
    assert r.status_code == 409 and db.consultas("INSERT INTO crm_interacciones") == [] and db.commits == 0


def test_folio_sin_cliente_se_liga_en_la_misma_transaccion(client, db):
    r = client.post("/crm/interacciones", json=_con_folio("ZTC-2", cliente=4), headers=LUIS)
    assert r.status_code == 200
    assert db.cotizaciones["ZTC-2"]["cliente_id"] == 4
    assert db.commits == 1 and db.rollbacks == 0


def test_folio_ligado_por_otra_sesion_a_otro_cliente_da_409(client, db):
    db.ligado_por_otro = True
    r = client.post("/crm/interacciones", json=_con_folio("ZTC-2", cliente=4), headers=LUIS)
    assert r.status_code == 409 and db.consultas("INSERT INTO crm_interacciones") == [] and db.commits == 0


def test_error_al_insertar_con_folio_hace_rollback_conjunto(client, db):
    db.error_en = "INSERT INTO crm_interacciones"
    db.error = mysql.connector.Error("boom")
    r = client.post("/crm/interacciones", json=_con_folio("ZTC-2", cliente=4), headers=LUIS)
    assert r.status_code == 500 and db.rollbacks == 1 and db.commits == 0


def test_folio_demasiado_largo_da_422(client, db):
    r = client.post("/crm/interacciones", json=_con_folio("Z" * 101), headers=ANA)
    assert r.status_code == 422


def test_tipo_nota_se_acepta_en_filtros_pero_no_al_crear(client, db):
    assert client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "nota"}, headers=ANA).status_code == 422
    for ruta in ("/crm/interacciones?tipo=nota", "/crm/seguimientos?tipo=nota"):
        assert client.get(ruta, headers=ANA).status_code == 200, ruta


def test_resumen_endpoint_arma_reporte_con_filas_de_mysql(client, db):
    db.respuestas += [
        ("GROUP BY i.vendedor, i.tipo, DATE(i.fecha)", [
            {"vendedor": "ana", "tipo": "llamada", "dia": date(2026, 9, 30), "total": 3},
            {"vendedor": "luis", "tipo": "whatsapp", "dia": date(2026, 10, 1), "total": 2},
        ]),
        ("COUNT(DISTINCT i.cliente_id)", [{"vendedor": "ana", "clientes": 2}]),
        ("AS vencidos", [{"vendedor": "luis", "vencidos": 4}]),
        ("FROM crm_etapas_historial", [{"vendedor": "ana", "etapa": "ganado", "total": 1}]),
    ]
    r = client.get("/crm/metricas/resumen", params={"desde": "2026-09-29", "hasta": "2026-10-01"}, headers=GER)
    assert r.status_code == 200
    body = r.json()
    assert body["totales"] == {"interacciones": 5, "por_tipo": {"llamada": 3, "correo": 0, "whatsapp": 2, "reunion": 0}, "vencidos": 4, "ganados": 1}
    assert [d["total"] for d in body["serie"]] == [0, 3, 2]
    assert body["por_vendedor"][0]["vendedor"] == "ana"


def test_embudo_endpoint_incluye_prospectos_nuevos_del_periodo(client, db):
    db.respuestas += [
        ("FROM prospectos", [{"vendedor": "luis", "total": 1}, {"vendedor": "ana", "total": 3}]),
    ]
    r = client.get("/crm/metricas/embudo", params={"desde": "2026-09-29", "hasta": "2026-10-01"}, headers=GER)
    assert r.status_code == 200
    assert r.json()["prospectos_nuevos"] == {
        "total": 4,
        "por_vendedor": [{"vendedor": "ana", "total": 3}, {"vendedor": "luis", "total": 1}],
    }
    q, params = db.consultas("SELECT vendedor, COUNT(*) AS total FROM prospectos")[0]
    assert "eliminado = 0" in q
    assert params[0] == date(2026, 9, 29) and params[1] == date(2026, 10, 2)


def test_armar_prospectos_nuevos_vacio():
    assert crm_metricas.armar_prospectos_nuevos([]) == {"total": 0, "por_vendedor": []}


# ---------- Lógica de reportes (pura) ----------

def test_agrupar_seguimientos_por_vencimiento():
    filas = [
        {"id": 1, "proxima_fecha": date(2026, 9, 28)},
        {"id": 2, "proxima_fecha": date(2026, 9, 30)},
        {"id": 3, "proxima_fecha": HOY},
        {"id": 4, "proxima_fecha": "2026-10-05"},
        {"id": 5, "proxima_fecha": datetime(2026, 10, 3, 0, 0)},
        {"id": 6, "proxima_fecha": None},
    ]
    g = crm_metricas.agrupar_seguimientos(filas, HOY)
    assert [x["id"] for x in g["vencidos"]] == [1, 2]
    assert [x["dias_atraso"] for x in g["vencidos"]] == [3, 1]
    assert [x["id"] for x in g["hoy"]] == [3]
    assert [x["id"] for x in g["proximos"]] == [5, 4]
    assert g["totales"] == {"vencidos": 2, "hoy": 1, "proximos": 2}


def test_armar_resumen_suma_por_tipo_vendedor_y_rellena_dias():
    r = crm_metricas.armar_resumen(
        conteos=[
            {"vendedor": "ana", "tipo": "llamada", "dia": date(2026, 9, 1), "total": 2},
            {"vendedor": "ana", "tipo": "correo", "dia": date(2026, 9, 3), "total": 1},
            {"vendedor": "luis", "tipo": "llamada", "dia": date(2026, 9, 3), "total": 4},
            {"vendedor": "luis", "tipo": "desconocido", "dia": date(2026, 9, 3), "total": 9},
        ],
        clientes=[{"vendedor": "ana", "clientes": 2}, {"vendedor": "luis", "clientes": 1}],
        vencidos=[{"vendedor": "pepe", "vencidos": 3}],
        movimientos=[{"vendedor": "luis", "etapa": "ganado", "total": 2}, {"vendedor": "ana", "etapa": "perdido", "total": 1}],
        desde=date(2026, 9, 1), hasta=date(2026, 9, 4),
    )
    assert r["totales"]["por_tipo"] == {"llamada": 6, "correo": 1, "whatsapp": 0, "reunion": 0}
    assert r["totales"]["interacciones"] == 7 and r["totales"]["vencidos"] == 3 and r["totales"]["ganados"] == 2
    assert [d["dia"] for d in r["serie"]] == ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"]
    assert [d["total"] for d in r["serie"]] == [2, 0, 14, 0]
    por = {v["vendedor"]: v for v in r["por_vendedor"]}
    assert por["luis"]["total"] == 13 and por["luis"]["llamada"] == 4 and por["luis"]["ganado_periodo"] == 2
    assert por["ana"]["clientes"] == 2 and por["ana"]["perdido_periodo"] == 1
    assert por["pepe"]["vencidos"] == 3 and por["pepe"]["total"] == 0  # vendedor solo con vencidos
    assert r["por_vendedor"][0]["vendedor"] == "luis"  # orden por actividad


def test_armar_resumen_vacio():
    r = crm_metricas.armar_resumen([], [], [], [], date(2026, 10, 1), date(2026, 10, 1))
    assert r["totales"]["interacciones"] == 0 and r["por_vendedor"] == []
    assert r["serie"] == [{"dia": "2026-10-01", "total": 0}]


def test_armar_embudo_ordena_etapas_rellena_ceros_y_calcula_cierre():
    e = crm_metricas.armar_embudo(
        actual=[
            {"vendedor": "ana", "etapa": "contacto_inicial", "total": 5},
            {"vendedor": "ana", "etapa": "ganado", "total": 2},
            {"vendedor": "luis", "etapa": "cotizado", "total": 3},
            {"vendedor": "luis", "etapa": "rara", "total": 7},
        ],
        movimientos=[{"etapa": "ganado", "total": 3}, {"etapa": "perdido", "total": 1}],
    )
    assert [x["etapa"] for x in e["etapas"]] == list(crm_metricas.ETAPAS)
    assert [x["actual"] for x in e["etapas"]] == [5, 0, 3, 0, 2, 0]
    assert e["etapas"][4]["entradas_periodo"] == 3 and e["etapas"][4]["label"] == "Cerrado / Ganado"
    assert e["etapas"][3]["label"] == "Seguimiento a cotización"
    assert e["total"] == 10
    assert e["tasa_cierre"] == 0.75
    assert e["por_vendedor"][0] == {"vendedor": "ana", "total": 7, "contacto_inicial": 5, "en_seguimiento": 0, "cotizado": 0, "seg_cotizacion": 0, "ganado": 2, "perdido": 0}


def test_armar_embudo_sin_cierres_no_inventa_tasa():
    e = crm_metricas.armar_embudo([], [])
    assert e["tasa_cierre"] is None and e["total"] == 0
    assert all(x["actual"] == 0 for x in e["etapas"])


# ---------- Permisos (puros) ----------

def test_reglas_de_dueno(monkeypatch):
    monkeypatch.setenv("USUARIOS_GERENCIA", "gerencia")
    assert crm.vendedor_efectivo({"vendedor": "ana", "registrado_por": "luis"}) == "ana"
    assert crm.vendedor_efectivo({"vendedor": None, "registrado_por": " luis "}) == "luis"
    assert crm.vendedor_efectivo({"vendedor": None, "registrado_por": ""}) is None
    assert crm.puede_gestionar("ana", "Ana") and crm.puede_gestionar("ana", None)
    assert not crm.puede_gestionar("ana", "luis")
    assert crm.puede_gestionar("gerencia", "luis")


# ---------- Alertas de Telegram ----------

def test_interaccion_envia_resumen_a_telegram(client, db):
    client.post("/crm/interacciones", json={
        "cliente_id": 3, "tipo": "llamada", "resultado": "interesado", "etapa": "cotizado",
        "notas": "pidió <precios>", "proxima_accion": "Enviar cotización", "proxima_fecha": HOY.isoformat(),
    }, headers=ANA)
    (msg,) = db.alertas
    assert "Llamada registrada" in msg and "ana" in msg and "Interesado" in msg
    assert "En seguimiento → Cotizado" in msg and "Enviar cotización" in msg
    assert "&lt;precios&gt;" in msg  # HTML escapado


def test_interaccion_sin_cambio_de_etapa_solo_muestra_la_etapa_actual(client, db):
    client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "correo"}, headers=ANA)
    (msg,) = db.alertas
    assert "→" not in msg and "En seguimiento" in msg


def test_interaccion_invalida_o_con_error_no_envia_alerta(client, db):
    client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "fax"}, headers=ANA)
    db.error_en = "INSERT INTO crm_interacciones"
    db.error = mysql.connector.Error("boom")
    client.post("/crm/interacciones", json={"cliente_id": 3, "tipo": "llamada"}, headers=ANA)
    assert db.alertas == []


def test_cambio_de_etapa_alerta_con_motivo_si_se_pierde(client, db):
    client.patch("/crm/clientes/3/etapa", json={"etapa": "perdido", "motivo_perdida": "precio"}, headers=ANA)
    (msg,) = db.alertas
    assert "Cambio de etapa" in msg and "En seguimiento → Perdido" in msg and "precio" in msg


def test_misma_etapa_no_alerta(client, db):
    client.patch("/crm/clientes/3/etapa", json={"etapa": "en_seguimiento"}, headers=ANA)
    assert db.alertas == []


def test_asignar_vendedor_alerta_solo_si_cambia_el_dueno(client, db):
    client.put("/crm/clientes/4/vendedor", json={"vendedor": "ana"}, headers=GER)
    (msg,) = db.alertas
    assert "Cliente asignado" in msg and "luis → ana" in msg
    client.put("/crm/clientes/4/vendedor", json={"vendedor": "ana"}, headers=GER)  # ya era de ana
    assert len(db.alertas) == 1


def test_eliminar_interaccion_alerta_solo_si_gerencia_elimina(client, db):
    client.delete("/crm/interacciones/11", headers=ANA)  # 403
    client.delete("/crm/interacciones/999", headers=GER)  # 404
    assert db.alertas == []
    client.delete("/crm/interacciones/10", headers=ANA)  # el vendedor borra lo suyo: solo mov_reg
    assert db.alertas == []
    client.delete("/crm/interacciones/10", headers=GER)
    (msg,) = db.alertas
    assert "Interacción eliminada" in msg and "gerencia" in msg


# ---------- Agenda / Calendario (crm_eventos) ----------

def _evento_base(**extra):
    base = {
        "id": 5, "cliente_id": None, "vendedor": "ana", "tipo": "tarea",
        "titulo": "Preparar lista", "descripcion": None,
        "inicio": datetime(2026, 10, 5, 9, 0), "fin": None,
        "todo_dia": 0, "estado": "pendiente", "origen_seguimiento_id": None,
        "cliente": None,
    }
    base.update(extra)
    return base


def test_crear_evento_interno_sin_cliente(client, db):
    r = client.post("/crm/eventos", json={
        "tipo": "tarea", "titulo": "  Preparar lista  ", "inicio": "2026-10-05T09:00:00",
    }, headers=ANA)
    assert r.status_code == 200 and r.json()["id"] == 701
    (p,) = db.eventos_insert
    assert p[0] is None and p[1] == "ana" and p[2] == "tarea" and p[3] == "Preparar lista"
    assert db.commits == 1 and len(db.alertas) == 1 and "interna" in db.alertas[0]


def test_crear_evento_con_cliente_valida_cartera(client, db):
    r = client.post("/crm/eventos", json={
        "cliente_id": 3, "tipo": "cita", "titulo": "Visita planta",
        "inicio": "2026-10-05T10:00:00", "fin": "2026-10-05T11:00:00",
    }, headers=ANA)
    assert r.status_code == 200
    assert db.eventos_insert[0][0] == 3
    # cliente inexistente: 404 y no escribe (la cartera es abierta, ya no hay 403 por dueño)
    db.eventos_insert.clear()
    assert client.post("/crm/eventos", json={
        "cliente_id": 999, "tipo": "cita", "titulo": "Visita planta", "inicio": "2026-10-05T10:00:00",
    }, headers=ANA).status_code == 404
    assert db.eventos_insert == []


@pytest.mark.parametrize("payload", [
    {"tipo": "tarea", "titulo": "ab", "inicio": "2026-10-05T09:00:00"},       # título corto
    {"tipo": "fax", "titulo": "Algo válido", "inicio": "2026-10-05T09:00:00"},  # tipo inválido
    {"tipo": "cita", "titulo": "Visita", "inicio": "2026-10-05T11:00:00", "fin": "2026-10-05T10:00:00"},
    {"cliente_id": 0, "tipo": "cita", "titulo": "Visita", "inicio": "2026-10-05T10:00:00"},
    {"cliente_id": 999, "tipo": "cita", "titulo": "Visita", "inicio": "2026-10-05T10:00:00"},  # 404
])
def test_crear_evento_invalido_no_escribe(client, db, payload):
    r = client.post("/crm/eventos", json=payload, headers=ANA)
    assert r.status_code in (404, 422)
    assert db.eventos_insert == [] and db.commits == 0 and db.alertas == []


def test_agenda_incluye_seguimientos_pendientes_de_prospectos(client, db):
    fila = {
        "seguimiento_id": 30, "prospecto_id": 7, "prospecto": "Prospecto Nuevo",
        "empresa": "Empresa X", "telefono": 3312345678, "email": "p@x.com", "vendedor": "ana",
        "etapa": "contactado", "tipo": "llamada", "resultado": None, "notas": "notas",
        "proxima_accion": "Llamar el lunes", "proxima_fecha": date(2026, 10, 3),
        "fecha": datetime(2026, 9, 25, 10, 0), "seguimiento_cerrado": 0,
    }
    db.respuestas += [("FROM crm_eventos e", []), ("FROM prospectos_seguimientos ps", [fila])]
    r = client.get("/crm/agenda", params={
        "desde": "2026-10-01", "hasta": "2026-10-08", "vendedor": "ana", "tipo": "llamada",
    }, headers=ANA)
    assert r.status_code == 200
    j = r.json()
    assert len(j["prospectos"]) == 1
    assert j["prospectos"][0]["seguimiento_id"] == 30
    assert j["prospectos"][0]["prospecto_id"] == 7
    assert j["prospectos"][0]["prospecto"] == "Prospecto Nuevo"
    assert j["prospectos"][0]["proxima_fecha"] == "2026-10-03"
    q, p = db.consultas("SELECT ps.id AS seguimiento_id")[0]
    assert "p.etapa <> 'convertido'" in q and "ps.seguimiento_cerrado = 0" in q
    assert "p.eliminado = 0" in q and "ps.eliminado = 0" in q and "ps.proxima_fecha IS NOT NULL" in q
    assert "ORDER BY ps2.fecha DESC, ps2.id DESC LIMIT 1" in q
    assert "p.vendedor = %s" in q and "ps.tipo IN (%s)" in q
    assert "ps.proxima_fecha >= %s" in q and "ps.proxima_fecha <= %s" in q
    assert p == ("ana", "llamada", date(2026, 10, 1), date(2026, 10, 8))


def test_agenda_sin_seguimientos_no_consulta_prospectos(client, db):
    db.respuestas += [("FROM crm_eventos e", [])]
    r = client.get("/crm/agenda", params={
        "desde": "2026-10-01", "hasta": "2026-10-08", "incluir_seguimientos": False,
    }, headers=ANA)
    assert r.status_code == 200 and r.json()["prospectos"] == []
    assert db.consultas("SELECT ps.id AS seguimiento_id") == []


def test_seguimientos_incluye_prospectos_agrupados_y_respeta_filtros(client, db):
    from datetime import timedelta
    filas = [
        {"seguimiento_id": 31, "prospecto_id": 7, "prospecto": "Vencido", "vendedor": "ana",
         "tipo": "llamada", "proxima_fecha": HOY - timedelta(days=2)},
        {"seguimiento_id": 32, "prospecto_id": 8, "prospecto": "Hoy", "vendedor": "luis",
         "tipo": "correo", "proxima_fecha": HOY},
        {"seguimiento_id": 33, "prospecto_id": 9, "prospecto": "Próximo", "vendedor": "ana",
         "tipo": "whatsapp", "proxima_fecha": HOY + timedelta(days=5)},
    ]
    db.respuestas.append(("FROM prospectos_seguimientos ps", filas))
    r = client.get("/crm/seguimientos", headers=ANA)
    assert r.status_code == 200
    j = r.json()
    assert j["totales"] == {"vencidos": 0, "hoy": 0, "proximos": 0}  # solo clientes
    assert j["prospectos"]["totales"] == {"vencidos": 1, "hoy": 1, "proximos": 1}
    assert [x["seguimiento_id"] for x in j["prospectos"]["vencidos"]] == [31]
    assert j["prospectos"]["vencidos"][0]["dias_atraso"] == 2
    assert [x["seguimiento_id"] for x in j["prospectos"]["hoy"]] == [32]
    assert [x["seguimiento_id"] for x in j["prospectos"]["proximos"]] == [33]
    q_prosp, p_prosp = db.consultas("SELECT ps.id AS seguimiento_id")[0]
    assert "ps.proxima_fecha <= %s" in q_prosp and "ps.proxima_fecha >= %s" not in q_prosp
    assert p_prosp == (HOY + timedelta(days=7),)

    # estado se aplica también a los prospectos
    j2 = client.get("/crm/seguimientos", params={"estado": "hoy"}, headers=ANA).json()
    assert j2["prospectos"]["totales"] == {"vencidos": 0, "hoy": 1, "proximos": 0}
    assert j2["prospectos"]["vencidos"] == [] and j2["prospectos"]["proximos"] == []

    # vendedor, tipo y q llegan a la consulta de prospectos
    client.get("/crm/seguimientos", params={"vendedor": "ana", "tipo": "llamada", "q": "50%_"}, headers=ANA)
    q_p, p_p = db.consultas("SELECT ps.id AS seguimiento_id")[-1]
    assert "p.vendedor = %s" in q_p and "ps.tipo IN (%s)" in q_p and "ESCAPE" in q_p
    assert p_p[:2] == ("ana", "llamada") and p_p[2] == HOY + timedelta(days=7)


def test_agenda_es_de_lectura_abierta_y_vendedor_solo_filtra(client, db):
    db.respuestas += [
        ("FROM crm_eventos e", [{"id": 5, "titulo": "Tarea"}]),
        ("FROM crm_interacciones i", [{"seguimiento_id": 9}]),
    ]
    r = client.get("/crm/agenda", params={"desde": "2026-10-01", "hasta": "2026-10-08"}, headers=ANA)
    assert r.status_code == 200
    assert r.json()["eventos"] == [{"id": 5, "titulo": "Tarea"}]
    q_ev, p_ev = db.consultas("SELECT e.id")[0]
    assert "e.vendedor = %s" not in q_ev and "e.version" in q_ev and "e.editado_por" in q_ev
    q_sg, p_sg = db.consultas("SELECT i.id AS seguimiento_id")[0]
    assert "ana" not in p_sg and "i.version" in q_sg
    client.get("/crm/agenda", params={"desde": "2026-10-01", "hasta": "2026-10-08", "vendedor": "luis"}, headers=ANA)
    q_ev, p_ev = db.consultas("SELECT e.id")[-1]
    assert "e.vendedor = %s" in q_ev and p_ev[2] == "luis"


def test_agenda_gerencia_ve_todo_y_filtra_por_vendedor_y_tipo(client, db):
    db.respuestas.append(("FROM crm_eventos e", []))
    client.get("/crm/agenda", params={"desde": "2026-10-01", "hasta": "2026-10-08"}, headers=GER)
    assert db.ejecutados[-2][1][:2] == (datetime(2026, 10, 1), datetime(2026, 10, 9))
    client.get("/crm/agenda", params={"desde": "2026-10-01", "hasta": "2026-10-08",
                                       "vendedor": "luis", "tipo": "cita"}, headers=GER)
    q_ev, p_ev = db.consultas("SELECT e.id")[-1]
    assert "e.vendedor = %s" in q_ev and "e.tipo IN (%s)" in q_ev
    assert p_ev[2:] == ("luis", "cita")


def test_mover_evento_actualiza_inicio(client, db):
    db.evento = _evento_base()
    r = client.patch("/crm/eventos/5", json={"inicio": "2026-10-06T09:00:00"}, headers=ANA)
    assert r.status_code == 200 and r.json()["actualizados"] == ["inicio"]
    assert db.commits == 1


def test_mover_evento_con_fin_anterior_da_422(client, db):
    db.evento = _evento_base(fin=datetime(2026, 10, 5, 10, 0))
    assert client.patch("/crm/eventos/5", json={"fin": "2026-10-05T08:00:00"}, headers=ANA).status_code == 422
    assert client.patch("/crm/eventos/5", json={}, headers=ANA).status_code == 422
    assert db.commits == 0


def test_eliminar_evento_interno_autor_si_ajeno_no(client, db):
    db.evento = _evento_base()
    assert client.delete("/crm/eventos/5", headers=LUIS).status_code == 403
    assert client.delete("/crm/eventos/999", headers=ANA).status_code == 404
    r = client.delete("/crm/eventos/5", headers=ANA)
    assert r.status_code == 200 and r.json()["eliminado"] is True
    assert client.delete("/crm/eventos/5", headers=GER).status_code == 200  # gerencia también puede


def test_cualquier_sesion_edita_un_evento_ajeno_con_rastro_y_aviso(client, db):
    db.evento = _evento_base()  # de ana
    r = client.patch("/crm/eventos/5", json={"titulo": " Nuevo título "}, headers=LUIS)
    assert r.status_code == 200 and r.json()["version"] == 2
    q, p = db.eventos_update[0]
    assert q == ("UPDATE crm_eventos SET titulo = %s, version = version + 1, editado_por = %s, "
                 "fecha_editado = %s WHERE id = %s AND eliminado = 0")
    assert p == ("Nuevo título", "luis", AHORA, 5)
    assert any(m[0] == "luis" and "evento de ana" in m[1] for m in db.movimientos)
    (aviso,) = db.alertas
    assert "Cambio sobre evento ajeno" in aviso and "ana" in aviso and "luis" in aviso


def test_evento_con_cliente_ajeno_ya_no_depende_de_la_cartera(client, db):
    db.evento = _evento_base(cliente_id=3, vendedor="ana", cliente="Cliente Ana")
    assert client.patch("/crm/eventos/5", json={"estado": "hecho"}, headers=LUIS).status_code == 200


def test_editar_evento_con_version_vieja_da_409(client, db):
    db.evento = _evento_base()
    db.filas_update = 0
    r = client.patch("/crm/eventos/5", json={"titulo": "Otro título", "version": 2}, headers=LUIS)
    assert r.status_code == 409
    assert db.commits == 0 and db.alertas == []


def test_developer_no_edita_eventos_ajenos(client, db, monkeypatch):
    monkeypatch.setattr(crm, "nivel_usuario", lambda u: "developer" if u == "luis" else "ventas")
    db.evento = _evento_base()
    assert client.patch("/crm/eventos/5", json={"titulo": "Otro título"}, headers=LUIS).status_code == 403
    assert db.eventos_update == []


def test_columnas_de_edicion_se_agregan_solo_si_faltan(monkeypatch):
    class Cur:
        def __init__(self):
            self.sql = []
            self._r = []

        def execute(self, q, p=None):
            self.sql.append(" ".join(q.split()))
            if q.startswith("SELECT COLUMN_NAME"):
                self._r = [("id",), ("version",)] if p[0] == "crm_interacciones" else [("id",)]

        def fetchall(self):
            return self._r

        def close(self):
            pass

    class Conn:
        def __init__(self):
            self.cur = Cur()

        def cursor(self):
            return self.cur

        def commit(self):
            pass

        def close(self):
            pass

    conn = Conn()
    monkeypatch.setattr(crm, "get_db_connection", lambda: conn)
    crm.asegurar_columnas_edicion()
    alters = [q for q in conn.cur.sql if q.startswith("ALTER")]
    assert "ALTER TABLE crm_interacciones ADD COLUMN editado_por VARCHAR(50) NULL" in alters
    assert not any("crm_interacciones ADD COLUMN version" in q for q in alters)
    assert "ALTER TABLE crm_eventos ADD COLUMN version INT NOT NULL DEFAULT 1" in alters
    assert len(alters) == 5


def test_cerrar_evento_alerta(client, db):
    db.evento = _evento_base()
    r = client.patch("/crm/eventos/5", json={"estado": "hecho"}, headers=ANA)
    assert r.status_code == 200
    assert "hecho" in db.alertas[0].lower() or "Cerr" in db.alertas[0] or "cerr" in db.alertas[0]


# ---------- Exportación Excel de la bitácora ----------


def test_exportar_es_solo_gerencia(client, db):
    assert client.get("/crm/interacciones/exportar", headers=ANA).status_code == 403
    assert db.consultas("SELECT i.fecha") == []


def test_exportar_siempre_limita_al_mes_en_curso_e_ignora_fechas_del_cliente(client, db):
    r = client.get("/crm/interacciones/exportar", params={"desde": "2025-01-01", "hasta": "2025-12-31"}, headers=GER)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert "crm-bitacora-2026-10.xlsx" in r.headers["content-disposition"]
    q, p = db.consultas("SELECT i.fecha")[0]
    assert p[0] == date(2026, 10, 1) and p[1] == date(2026, 10, 2)


def test_exportar_aplica_filtros_de_vendedor_y_tipo(client, db):
    r = client.get("/crm/interacciones/exportar", params=[("vendedor", "ana"), ("tipo", "llamada")], headers=GER)
    assert r.status_code == 200
    q, p = db.consultas("SELECT i.fecha")[0]
    assert "i.vendedor IN (%s)" in q and "i.tipo IN (%s)" in q
    assert p[2:4] == ("ana", "llamada")


def test_exportar_rechaza_con_422_si_pasa_del_tope(client, db, monkeypatch):
    monkeypatch.setattr(crm, "EXPORT_MAX_FILAS", 2)
    fila = {"fecha": AHORA, "vendedor": "ana", "cliente": "X", "tipo": "llamada"}
    db.respuestas.append(("SELECT i.fecha", [fila, fila, fila]))
    r = client.get("/crm/interacciones/exportar", headers=GER)
    assert r.status_code == 422 and "filtra" in r.json()["detail"]


def test_exportar_error_de_bd_da_500_sin_filtrar_el_texto(client, db):
    db.error_en = "SELECT i.fecha"
    db.error = mysql.connector.Error("secreto interno")
    r = client.get("/crm/interacciones/exportar", headers=GER)
    assert r.status_code == 500 and "secreto" not in r.text
