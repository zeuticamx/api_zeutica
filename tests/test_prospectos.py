# Tests de routers/prospectos.py: editar (campos, uso_cfdi, reasignación), eliminar prospecto
# y borrado lógico de seguimientos. MySQL y bitácora van simulados; la app de prueba monta solo
# prospectos.router (el usuario sale del token vía permisos.usuario_autenticado).
import mysql.connector
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from servicios import permisos
from routers import prospectos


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
        elif q.startswith("SELECT * FROM prospectos WHERE id"):
            p = db.prospectos.get(params[0])
            self._resultado = [dict(p)] if p else []
        elif q.startswith("SELECT id, vendedor, tipo FROM prospectos_seguimientos"):
            seg = db.seguimientos.get(params[0])
            self._resultado = [dict(seg)] if seg else []
        elif q.startswith("SELECT id FROM clientes WHERE LOWER"):
            self._resultado = []
        elif q.startswith("INSERT INTO clientes"):
            self.lastrowid = 900
        elif q.startswith("SELECT vendedor, tipo, fecha"):
            self._resultado = [dict(f) for f in db.historial]
        elif q.startswith(("UPDATE", "INSERT")):
            self.rowcount = 1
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
        # 1: de ana · 2: de luis · 3: de ana, ya convertido
        self.prospectos = {
            1: {"id": 1, "nombre": "Prospecto Ana", "vendedor": "ana", "etapa": "nuevo"},
            2: {"id": 2, "nombre": "Prospecto Luis", "vendedor": "luis", "etapa": "contactado"},
            3: {"id": 3, "nombre": "Ya Cliente", "vendedor": "ana", "etapa": "convertido", "cliente_id": 50},
        }
        # seguimientos: 10 de ana (prospecto 1) · 11 de gerencia (prospecto 1)
        self.seguimientos = {10: {"id": 10, "vendedor": "ana", "tipo": "llamada"},
                             11: {"id": 11, "vendedor": "gerencia", "tipo": "correo"}}
        self.historial = []
        self.respuestas = []
        self.ejecutados = []
        self.commits = 0
        self.error_en = None
        self.error = None

    def cursor(self, dictionary=False):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass

    def consultas(self, inicio):
        return [(q, p) for q, p in self.ejecutados if q.startswith(inicio)]


@pytest.fixture
def db(monkeypatch):
    base = FakeDB()
    monkeypatch.setattr(prospectos, "get_db_connection", lambda: base)
    monkeypatch.setattr(permisos, "get_db_connection", lambda: base)
    monkeypatch.setenv("USUARIOS_GERENCIA", "gerencia")
    movimientos = []
    monkeypatch.setattr(prospectos.mov_reg, "registrar_movimiento", lambda *a, **k: movimientos.append(a))
    base.movimientos = movimientos

    async def _telegram(*a, **k):
        return None

    monkeypatch.setattr(prospectos, "send_telegram_alert", _telegram)
    return base


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(prospectos.router)
    return TestClient(app)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


ANA, LUIS, GER = auth("tok-ana"), auth("tok-luis"), auth("tok-ger")


# ---------- Editar prospecto ----------


def test_editar_actualiza_solo_lo_enviado_y_recorta_el_nombre(client, db):
    r = client.patch("/prospectos/1", json={"nombre": "  Nuevo Nombre  ", "telefono": 3312345678, "credito": True}, headers=ANA)
    assert r.status_code == 200
    q, p = db.consultas("UPDATE prospectos SET")[0]
    # El orden de las columnas sale de un set: se compara columna -> valor, no la cadena.
    asignaciones = q.split(" SET ")[1].split(" WHERE ")[0].split(", ")
    columnas = [a.replace(" = %s", "") for a in asignaciones]
    assert dict(zip(columnas, p[:-1])) == {"nombre": "Nuevo Nombre", "telefono": 3312345678, "credito": 1}
    assert q.endswith("WHERE id = %s AND eliminado = 0") and p[-1] == 1
    assert db.movimientos and "Editó el prospecto Prospecto Ana" in db.movimientos[0][1]


def test_editar_uso_cfdi_del_panel_se_guarda_en_usocfdi(client, db):
    # Regresión: el filtro de columnas descartaba 'uso_cfdi' y nunca se guardaba.
    r = client.patch("/prospectos/1", json={"uso_cfdi": "G03"}, headers=ANA)
    assert r.status_code == 200 and r.json()["actualizados"] == ["usocfdi"]
    q, p = db.consultas("UPDATE prospectos SET")[0]
    assert "usocfdi = %s" in q and p[0] == "G03"


DOM_PROSPECTO = {"calle": "Av. Juárez", "numero": "100", "colonia": "Centro", "cp": "44100",
                 "municipio": "Guadalajara", "estado": "Jalisco"}


def _asignaciones(q, p):
    columnas = [a.replace(" = %s", "") for a in q.split(" SET ")[1].split(" WHERE ")[0].split(", ")]
    return dict(zip(columnas, p[:-1]))


def test_editar_domicilio_completo_guarda_campos_y_compone_direccion(client, db):
    r = client.patch("/prospectos/1", json=DOM_PROSPECTO, headers=ANA)
    assert r.status_code == 200
    q, p = db.consultas("UPDATE prospectos SET")[0]
    a = _asignaciones(q, p)
    assert a["calle"] == "Av. Juárez" and a["estado"] == "Jalisco" and a["cp"] == "44100"
    assert a["direccion"] == "Av. Juárez 100, Col. Centro, CP 44100, Guadalajara, Jalisco"


def test_editar_un_solo_campo_del_domicilio_se_valida_contra_lo_guardado(client, db):
    # El PATCH manda solo lo modificado: municipio nuevo con el estado ya guardado.
    db.prospectos[1].update(DOM_PROSPECTO)
    assert client.patch("/prospectos/1", json={"municipio": "Zapopan"}, headers=ANA).status_code == 200
    a = _asignaciones(*db.consultas("UPDATE prospectos SET")[0])
    assert a["municipio"] == "Zapopan" and a["direccion"].endswith("Zapopan, Jalisco")
    db.ejecutados.clear()
    r = client.patch("/prospectos/1", json={"municipio": "Mérida"}, headers=ANA)
    assert r.status_code == 422 and "no pertenece a Jalisco" in r.json()["detail"]
    assert db.consultas("UPDATE prospectos SET") == []


def test_editar_domicilio_incompleto_da_422(client, db):
    r = client.patch("/prospectos/1", json={"colonia": "Centro"}, headers=ANA)
    assert r.status_code == 422 and "Completa el domicilio" in r.json()["detail"]
    assert db.consultas("UPDATE prospectos SET") == []


def test_editar_cp_de_prospecto_viejo_sin_domicilio_nuevo_no_exige_el_resto(client, db):
    assert client.patch("/prospectos/1", json={"cp": 44100}, headers=ANA).status_code == 200
    assert _asignaciones(*db.consultas("UPDATE prospectos SET")[0])["cp"] == "44100"


def test_crear_prospecto_con_domicilio_y_con_domicilio_incompleto(client, db):
    base = {"nombre": "Nuevo P"}
    assert client.post("/prospectos", json={**base, **DOM_PROSPECTO}, headers=ANA).status_code == 200
    q, p = db.consultas("INSERT INTO prospectos")[0]
    assert "calle" in q and "Av. Juárez 100, Col. Centro, CP 44100, Guadalajara, Jalisco" in p
    db.ejecutados.clear()
    r = client.post("/prospectos", json={**base, "calle": "X"}, headers=ANA)
    assert r.status_code == 422 and db.consultas("INSERT INTO prospectos") == []


def test_convertir_copia_el_domicilio_al_cliente(client, db):
    db.prospectos[1].update(DOM_PROSPECTO, direccion="Av. Juárez 100, Col. Centro, CP 44100, Guadalajara, Jalisco")
    assert client.post("/prospectos/1/convertir", headers=ANA).status_code == 200
    q, p = db.consultas("INSERT INTO clientes")[0]
    assert "calle" in q and "Av. Juárez" in p and "Guadalajara" in p and "Jalisco" in p and "44100" in p


def test_editar_nombre_vacio_da_422_y_sin_campos_da_422(client, db):
    assert client.patch("/prospectos/1", json={"nombre": "   "}, headers=ANA).status_code == 422
    assert client.patch("/prospectos/1", json={}, headers=ANA).status_code == 422
    assert db.consultas("UPDATE prospectos SET") == []


def test_cualquier_vendedor_edita_prospecto_ajeno_sin_cambiar_dueno(client, db):
    r = client.patch("/prospectos/2", json={"empresa": "X"}, headers=ANA)
    assert r.status_code == 200
    q, _ = db.consultas("UPDATE prospectos SET")[0]
    assert "vendedor = %s" not in q
    assert db.movimientos[-1][0] == "ana"
    assert client.patch("/prospectos/2", json={"empresa": "Y"}, headers=GER).status_code == 200


def test_editar_inexistente_da_404(client, db):
    assert client.patch("/prospectos/999", json={"empresa": "X"}, headers=GER).status_code == 404


def test_editar_convertido_da_409(client, db):
    r = client.patch("/prospectos/3", json={"empresa": "X"}, headers=ANA)
    assert r.status_code == 409
    assert db.consultas("UPDATE prospectos SET") == []


def test_reasignar_vendedor_solo_gerencia(client, db):
    assert client.patch("/prospectos/1", json={"vendedor": "luis"}, headers=ANA).status_code == 403
    r = client.patch("/prospectos/1", json={"vendedor": "luis"}, headers=GER)
    assert r.status_code == 200 and r.json()["actualizados"] == ["vendedor"]
    assert db.consultas("UPDATE prospectos SET")[0][1] == ("luis", 1)
    assert "reasignado a luis" in db.movimientos[-1][1]


def test_reasignar_a_usuario_inexistente_da_422(client, db):
    assert client.patch("/prospectos/1", json={"vendedor": "nadie"}, headers=GER).status_code == 422
    assert db.consultas("UPDATE prospectos SET") == []


def test_vendedor_igual_al_actual_no_cambia_nada_ni_pide_gerencia(client, db):
    r = client.patch("/prospectos/1", json={"vendedor": "ANA", "empresa": "Acme"}, headers=ANA)
    assert r.status_code == 200 and r.json()["actualizados"] == ["empresa"]


def test_editar_error_de_bd_da_500_sin_filtrar_el_texto(client, db):
    db.error_en = "UPDATE prospectos SET"
    db.error = mysql.connector.Error("secreto interno")
    r = client.patch("/prospectos/1", json={"empresa": "X"}, headers=ANA)
    assert r.status_code == 500 and "secreto" not in r.text


# ---------- Eliminar prospecto ----------


def test_eliminar_prospecto_propio_y_ajeno(client, db):
    # Eliminar sigue siendo solo del vendedor asignado o gerencia.
    assert client.delete("/prospectos/2", headers=ANA).status_code == 403
    assert client.delete("/prospectos/2", headers=GER).status_code == 200
    r = client.delete("/prospectos/1", headers=ANA)
    assert r.status_code == 200 and r.json()["eliminado"] is True
    assert db.consultas("UPDATE prospectos SET eliminado = 1")


def test_eliminar_prospecto_convertido_da_409(client, db):
    assert client.delete("/prospectos/3", headers=ANA).status_code == 409
    assert db.consultas("UPDATE prospectos SET eliminado = 1") == []


# ---------- Eliminar seguimiento (borrado lógico) ----------


def test_autor_elimina_su_seguimiento_con_borrado_logico(client, db):
    r = client.delete("/prospectos/1/seguimientos/10", headers=ANA)
    assert r.status_code == 200 and r.json()["eliminado"] is True
    q, p = db.consultas("UPDATE prospectos_seguimientos SET eliminado = 1")[0]
    assert p == (10,)
    assert not db.consultas("DELETE")
    assert db.movimientos and "Eliminó un seguimiento (llamada)" in db.movimientos[0][1]


def test_seguimiento_de_otro_autor_da_403_pero_gerencia_si_puede(client, db):
    assert client.delete("/prospectos/1/seguimientos/11", headers=ANA).status_code == 403
    assert db.consultas("UPDATE prospectos_seguimientos SET eliminado = 1") == []
    assert client.delete("/prospectos/1/seguimientos/10", headers=GER).status_code == 200


def test_seguimiento_inexistente_da_404_y_borrar_en_prospecto_ajeno_respeta_autor(client, db):
    assert client.delete("/prospectos/1/seguimientos/999", headers=ANA).status_code == 404
    # En un prospecto ajeno se llega al seguimiento, pero solo lo borra su autor o gerencia.
    assert client.delete("/prospectos/2/seguimientos/10", headers=ANA).status_code == 200  # ana es la autora
    assert client.delete("/prospectos/1/seguimientos/11", headers=ANA).status_code == 403  # autor: gerencia
    assert db.movimientos[-1][0] == "ana"


def test_seguimiento_de_prospecto_convertido_da_409(client, db):
    assert client.delete("/prospectos/3/seguimientos/10", headers=ANA).status_code == 409


def test_seguimiento_busca_solo_dentro_del_prospecto_y_no_eliminados(client, db):
    client.delete("/prospectos/1/seguimientos/10", headers=ANA)
    q, p = db.consultas("SELECT id, vendedor, tipo FROM prospectos_seguimientos")[0]
    assert "prospecto_id = %s" in q and "eliminado = 0" in q and p == (10, 1)


# ---------- Los eliminados no cuentan ----------


def test_listado_ficha_y_conversion_ignoran_seguimientos_eliminados(client, db):
    client.get("/prospectos", headers=ANA)
    client.get("/prospectos/1", headers=ANA)
    client.post("/prospectos/1/convertir", headers=ANA)
    listado = db.consultas("SELECT p.*")[0][0]
    assert listado.count("s.eliminado = 0") == 2
    assert "eliminado = 0" in db.consultas("SELECT id, vendedor, tipo, fecha, resultado")[0][0]
    assert "eliminado = 0" in db.consultas("SELECT vendedor, tipo, fecha")[0][0]


# ---------- Editar / reprogramar / cerrar seguimiento (PATCH) ----------


def _futura(dias=5):
    from datetime import timedelta
    return (prospectos.hoy_mx() + timedelta(days=dias)).isoformat()


def test_dueno_reprograma_seguimiento_de_su_prospecto(client, db):
    r = client.patch("/prospectos/1/seguimientos/10", json={"proxima_fecha": _futura()}, headers=ANA)
    assert r.status_code == 200
    assert r.json()["actualizados"] == ["proxima_fecha"]
    q, p = db.consultas("UPDATE prospectos_seguimientos SET")[0]
    assert "proxima_fecha = %s" in q and "prospecto_id = %s" in q and "eliminado = 0" in q
    assert p[0].isoformat() == _futura() and p[1:] == (10, 1)
    assert db.commits == 1
    assert any(m[0] == "ana" and "Editó un seguimiento (llamada)" in m[1] and m[2] == "Prospectos" for m in db.movimientos)


def test_cerrar_y_editar_texto_de_seguimiento_de_prospecto(client, db):
    r = client.patch("/prospectos/1/seguimientos/10",
                     json={"seguimiento_cerrado": True, "notas": "  pidió precio  ", "proxima_accion": "  llamar  "},
                     headers=ANA)
    assert r.status_code == 200
    assert set(r.json()["actualizados"]) == {"seguimiento_cerrado", "notas", "proxima_accion"}
    q, p = db.consultas("UPDATE prospectos_seguimientos SET")[0]
    asignaciones = q.split(" SET ")[1].split(" WHERE ")[0].split(", ")
    columnas = [a.replace(" = %s", "") for a in asignaciones]
    assert dict(zip(columnas, p[:-2])) == {
        "seguimiento_cerrado": 1, "notas": "pidió precio", "proxima_accion": "llamar",
    }
    assert p[-2:] == (10, 1)


def test_programar_seguimiento_de_prospecto_en_fecha_pasada_da_422(client, db):
    ayer = (prospectos.hoy_mx() - __import__("datetime").timedelta(days=1)).isoformat()
    r = client.patch("/prospectos/1/seguimientos/10", json={"proxima_fecha": ayer}, headers=ANA)
    assert r.status_code == 422
    assert db.consultas("UPDATE prospectos_seguimientos SET") == []
    assert db.commits == 0


def test_editar_seguimiento_de_prospecto_sin_campos_da_422(client, db):
    assert client.patch("/prospectos/1/seguimientos/10", json={}, headers=ANA).status_code == 422
    assert db.consultas("UPDATE") == []


def test_editar_seguimiento_ajeno_abierto_y_gerencia_si_puede(client, db):
    r = client.patch("/prospectos/1/seguimientos/10", json={"notas": "x"}, headers=LUIS)
    assert r.status_code == 200
    assert db.movimientos[-1][0] == "luis"
    assert client.patch("/prospectos/1/seguimientos/10", json={"notas": "y"}, headers=GER).status_code == 200


def test_editar_seguimiento_inexistente_da_404_y_convertido_da_409(client, db):
    assert client.patch("/prospectos/1/seguimientos/999", json={"notas": "x"}, headers=ANA).status_code == 404
    assert client.patch("/prospectos/3/seguimientos/10", json={"notas": "x"}, headers=ANA).status_code == 409
    assert db.consultas("UPDATE prospectos_seguimientos SET") == []


# ---------- Cartera abierta: todos ven y operan los prospectos ----------


def test_listado_ve_todos_los_prospectos_y_solo_filtra_si_se_pide_vendedor(client, db):
    client.get("/prospectos", headers=ANA)
    q, p = db.consultas("SELECT p.*")[0]
    assert "vendedor = %s" not in q and "eliminado = 0" in q and p == (200,)
    client.get("/prospectos", params={"vendedor": "luis"}, headers=ANA)
    q2, p2 = db.consultas("SELECT p.*")[1]
    assert "vendedor = %s" in q2 and p2 == ("luis", 200)


def test_ficha_de_prospecto_ajeno_es_visible_para_cualquier_sesion(client, db):
    r = client.get("/prospectos/2", headers=ANA)
    assert r.status_code == 200 and r.json()["prospecto"]["id"] == 2
    assert client.get("/prospectos/999", headers=ANA).status_code == 404


def test_cambiar_etapa_de_prospecto_ajeno_conserva_al_dueno(client, db):
    r = client.patch("/prospectos/2/etapa", json={"etapa": "cotizacion"}, headers=ANA)
    assert r.status_code == 200 and r.json()["etapa"] == "cotizacion"
    q, _ = db.consultas("UPDATE prospectos SET etapa")[0]
    assert "vendedor" not in q
    assert db.movimientos[-1][0] == "ana"


def test_registrar_seguimiento_en_prospecto_ajeno_queda_a_nombre_del_autor(client, db):
    r = client.post("/prospectos/2/seguimientos", json={"tipo": "llamada", "notas": "hola"}, headers=ANA)
    assert r.status_code == 200
    q, p = db.consultas("INSERT INTO prospectos_seguimientos")[0]
    assert p[0] == 2 and p[1] == "ana"
    assert db.consultas("UPDATE prospectos SET") == []


def test_convertir_prospecto_ajeno_conserva_al_dueno_en_crm(client, db):
    r = client.post("/prospectos/2/convertir", headers=ANA)
    assert r.status_code == 200
    q, p = db.consultas("INSERT INTO crm_cartera")[0]
    assert p == (900, "luis", "contacto_inicial")
