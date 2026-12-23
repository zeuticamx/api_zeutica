# Tarjeta «Oficina» de ubicaciones: reconocimiento de variantes, descuento por ventas
# (negativos solo en la tarjeta), creación si falta, savepoint, aviso al cruzar a negativo,
# migración y recordatorio. BD falsa: el SQL no se ha probado contra un MySQL real.
from unittest.mock import AsyncMock

import mysql.connector
import pytest

from servicios import oficina_logica as ol
from servicios import ubicacion_oficina as uo


# ---------- lógica pura ----------

@pytest.mark.parametrize("w", ["Oficina", "0ficina", "OFICINA", " oficina ", "Ofícina", "Of1cina", "ofi-cina", "OFIC1NA",
                               "ofcina", "ofisina", "oficna", "OFIZINA", "officina", "0fsina"])
def test_es_oficina_reconoce_variantes(w):
    assert ol.es_oficina(w)


@pytest.mark.parametrize("w", ["A1-03", "Oficina 2", "Ofic", "Oficio", "Oficin", "Ficina", "", None, "Bodega"])
def test_es_oficina_rechaza_otras(w):
    assert not ol.es_oficina(w)


def test_elige_la_variante_de_menor_id():
    t = [{"id": 9, "warehouse_id": "OFICINA"}, {"id": 3, "warehouse_id": "0ficina"}, {"id": 1, "warehouse_id": "A1"}]
    assert ol.elegir_tarjeta_oficina(t)["id"] == 3
    assert ol.elegir_tarjeta_oficina([{"id": 1, "warehouse_id": "A1"}]) is None


def test_cruce_a_negativo_solo_de_cero_o_mas_a_menos_de_cero():
    assert ol.cruza_a_negativo(1, -1) and ol.cruza_a_negativo(0, -2)
    assert not ol.cruza_a_negativo(-1, -2) and not ol.cruza_a_negativo(5, 0) and not ol.cruza_a_negativo(-3, 1)


def test_mensaje_singular_plural_y_tope():
    assert ol.mensaje_negativos([{"sku": "A", "cantidad": -2}]) == \
        "1 tarjeta de Oficina cuenta con stock negativo: A (-2). Favor de verificar."
    m = ol.mensaje_negativos([{"sku": f"S{i}", "cantidad": -1} for i in range(20)])
    assert m.startswith("20 tarjetas de Oficina cuentan") and "y 5 más" in m


# ---------- acceso a datos con cursor falso ----------

class Cur:
    def __init__(self, tarjetas=None, dict_rows=True, falla_en=None, errno=None):
        self.tarjetas = tarjetas or []
        self.dict_rows = dict_rows
        self.falla_en, self.errno = falla_en, errno
        self.ejecutados = []

    def execute(self, q, p=None):
        q = " ".join(q.split())
        self.ejecutados.append((q, p))
        if self.falla_en and self.falla_en in q:
            raise mysql.connector.Error(msg="boom", errno=self.errno)

    def fetchall(self):
        if self.dict_rows:
            return [dict(t) for t in self.tarjetas]
        return [(t["id"], t["warehouse_id"], t["cantidad"]) for t in self.tarjetas]

    def consultas(self, prefijo):
        return [(q, p) for q, p in self.ejecutados if q.startswith(prefijo)]


@pytest.mark.parametrize("dict_rows", [True, False])
def test_descuenta_la_tarjeta_oficina_existente_y_puede_quedar_negativa(dict_rows):
    c = Cur([{"id": 4, "warehouse_id": "0ficina", "cantidad": 1}], dict_rows)
    r = uo.descontar_oficina(c, "ABC", 3)
    assert r == {"sku": "ABC", "anterior": 1, "nuevo": -2, "creada": False}
    assert c.consultas("UPDATE stock_ubicacion SET cantidad") == [("UPDATE stock_ubicacion SET cantidad = %s WHERE id = %s", (-2, 4))]
    assert not c.consultas("INSERT")


def test_crea_la_tarjeta_si_falta_con_el_movimiento_aplicado():
    c = Cur([{"id": 1, "warehouse_id": "A1-03", "cantidad": 40}])
    r = uo.descontar_oficina(c, "ABC", 2)
    assert r == {"sku": "ABC", "anterior": 0, "nuevo": -2, "creada": True}
    ins = c.consultas("INSERT INTO stock_ubicacion")
    assert ins and ins[0][1] == ("ABC", "Oficina", -2)


def test_reponer_suma_y_no_toca_otras_celdas():
    c = Cur([{"id": 1, "warehouse_id": "A1", "cantidad": 40}, {"id": 2, "warehouse_id": "OFICINA", "cantidad": -2}])
    r = uo.reponer_oficina(c, "ABC", 2)
    assert r["nuevo"] == 0 and c.consultas("UPDATE")[0][1] == (0, 2)


def test_cantidad_invalida_no_hace_nada():
    c = Cur()
    assert uo.descontar_oficina(c, "ABC", 0) is None and uo.descontar_oficina(c, "", 3) is None
    assert c.ejecutados == []


def test_un_fallo_se_aisla_con_savepoint_y_no_rompe_la_venta():
    c = Cur([{"id": 4, "warehouse_id": "Oficina", "cantidad": 5}], falla_en="UPDATE stock_ubicacion", errno=1205)
    assert uo.descontar_oficina(c, "ABC", 1) is None
    assert c.ejecutados[0][0] == "SAVEPOINT oficina_venta"
    assert c.ejecutados[-1][0] == "ROLLBACK TO SAVEPOINT oficina_venta"


def test_un_deadlock_se_propaga_porque_mysql_ya_revirtio_todo():
    c = Cur([{"id": 4, "warehouse_id": "Oficina", "cantidad": 5}], falla_en="UPDATE stock_ubicacion", errno=1213)
    with pytest.raises(mysql.connector.Error):
        uo.descontar_oficina(c, "ABC", 1)


# ---------- aviso post-commit ----------

@pytest.fixture
def avisos(monkeypatch):
    from servicios import notificaciones_service, mov_reg
    from servicios.telegram import notificacion
    campana, tg, bit = AsyncMock(), AsyncMock(), []
    monkeypatch.setattr(notificaciones_service, "crear_y_notificar_todos", campana)
    monkeypatch.setattr(notificacion, "send_telegram_alert", tg)
    monkeypatch.setattr(mov_reg, "registrar_movimiento", lambda *a, **k: bit.append(a))
    return campana, tg, bit


@pytest.mark.asyncio
async def test_avisa_solo_al_cruzar_a_negativo(avisos):
    campana, tg, bit = avisos
    await uo.procesar_cambios([
        {"sku": "A", "anterior": 1, "nuevo": -1, "creada": False},   # cruza: avisa
        {"sku": "B", "anterior": -1, "nuevo": -3, "creada": False},  # ya era negativa: no avisa
        {"sku": "C", "anterior": 5, "nuevo": 3, "creada": False},    # sigue positiva
        None,
    ], "ana")
    assert len(bit) == 3
    campana.assert_awaited_once()
    titulo, texto, tipo = campana.await_args.args
    assert titulo == "Stock negativo en Oficina" and "A (-1)" in texto and "B" not in texto and tipo == "warn"
    tg.assert_awaited_once()


@pytest.mark.asyncio
async def test_sin_cruces_no_notifica(avisos):
    campana, tg, _ = avisos
    await uo.procesar_cambios([{"sku": "A", "anterior": 5, "nuevo": 4, "creada": False}], "ana")
    campana.assert_not_awaited()
    tg.assert_not_awaited()


@pytest.mark.asyncio
async def test_un_fallo_de_notificacion_no_lanza(avisos):
    campana, tg, _ = avisos
    campana.side_effect = RuntimeError("x")
    tg.side_effect = RuntimeError("y")
    await uo.procesar_cambios([{"sku": "A", "anterior": 0, "nuevo": -1, "creada": True}], "ana")


# ---------- migración ----------

class CurMig:
    def __init__(self, tipo, productos, tarjetas):
        self.tipo, self.productos, self.tarjetas = tipo, productos, tarjetas
        self.ejecutados, self.insertados, self._r = [], [], []

    def execute(self, q, p=None):
        q = " ".join(q.split())
        self.ejecutados.append(q)
        if "information_schema" in q:
            self._r = [(self.tipo, "NO", "0")] if self.tipo else []
        elif q.startswith("SELECT sku FROM productos"):
            self._r = [(s,) for s in self.productos]
        elif q.startswith("SELECT sku, warehouse_id FROM stock_ubicacion"):
            self._r = list(self.tarjetas)

    def executemany(self, q, filas):
        self.insertados = list(filas)

    def fetchone(self):
        return self._r[0] if self._r else None

    def fetchall(self):
        return list(self._r)

    def close(self):
        pass


class ConnMig:
    def __init__(self, cur):
        self.cur, self.commits = cur, 0

    def cursor(self, **k):
        return self.cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def test_migracion_crea_solo_las_faltantes_y_reconoce_variantes(monkeypatch):
    cur = CurMig("int", ["A", "B", "C"], [("A", "Oficina"), ("b", "0FICINA"), ("C", "A1-03")])
    conn = ConnMig(cur)
    monkeypatch.setattr(uo, "get_db_connection", lambda: conn)
    r = uo.asegurar_tarjetas_oficina()
    assert r == {"signo_cambiado": False, "creadas": 1}
    assert cur.insertados == [("C", "Oficina", 0, 0)] and conn.commits == 1
    assert not any(q.startswith("ALTER") for q in cur.ejecutados)


def test_migracion_pasa_unsigned_a_con_signo(monkeypatch):
    cur = CurMig("int unsigned", [], [])
    monkeypatch.setattr(uo, "get_db_connection", lambda: ConnMig(cur))
    r = uo.asegurar_tarjetas_oficina()
    assert r["signo_cambiado"] is True
    assert "ALTER TABLE stock_ubicacion MODIFY cantidad int NOT NULL DEFAULT 0" in cur.ejecutados


def test_migracion_es_idempotente_si_todos_tienen_oficina(monkeypatch):
    cur = CurMig("int", ["A"], [("A", "OFICINA")])
    monkeypatch.setattr(uo, "get_db_connection", lambda: ConnMig(cur))
    assert uo.asegurar_tarjetas_oficina()["creadas"] == 0 and cur.insertados == []


# ---------- recordatorio diario ----------

@pytest.mark.asyncio
async def test_job_recuerda_las_negativas_y_calla_si_no_hay(monkeypatch, avisos):
    from jobs import oficina_negativos as job
    campana, tg, _ = avisos
    monkeypatch.setattr(uo, "negativos_actuales", lambda: [{"sku": "A", "warehouse_id": "Oficina", "cantidad": -2}])
    r = await job.run_job()
    assert r["estado"] == "ok" and r["stats"]["negativas"] == 1
    assert campana.await_args.args[0].startswith("Recordatorio")
    campana.reset_mock()
    monkeypatch.setattr(uo, "negativos_actuales", lambda: [])
    r = await job.run_job()
    assert r["stats"]["sin_negativas"] is True
    campana.assert_not_awaited()


# ---------- jobs de MeLi y Amazon ----------

class CurJob:
    """Cursor de tuplas: el UPDATE de productos 'afecta' una fila si `descuenta`."""

    def __init__(self, descuenta=True):
        self.descuenta, self.rowcount = descuenta, 0
        self.tarjetas = [(7, "OFICINA", 2)]
        self.ejecutados = []

    def execute(self, q, p=None):
        q = " ".join(q.split())
        self.ejecutados.append((q, p))
        self.rowcount = 1 if (q.startswith("UPDATE productos") and self.descuenta) else 0

    def fetchall(self):
        return list(self.tarjetas)

    def fetchone(self):
        return (0,)

    def close(self):
        pass

    def cambios_en_tarjeta(self):
        return [p for q, p in self.ejecutados if q.startswith("UPDATE stock_ubicacion")]


class ConnJob:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, *a, **k):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _linea_meli():
    return {"id_venta": "1", "sku_mod": "ABC", "cantidad_final": 3, "es_nueva": True, "a_descontar": True,
            "es_full": 0, "cantidad": 3}


def test_meli_descuenta_oficina_solo_si_descontó_bodega(monkeypatch):
    from jobs import meli_ventas
    for descuenta, esperado in ((True, [(-1, 7)]), (False, [])):
        cur = CurJob(descuenta)
        monkeypatch.setattr(meli_ventas, "get_db_connection", lambda c=cur: ConnJob(c))
        cambios = []
        meli_ventas.aplicar_ventas([_linea_meli()], False, cambios)
        assert cur.cambios_en_tarjeta() == esperado
        assert [c["nuevo"] for c in cambios if c] == ([-1] if descuenta else [])


def test_meli_full_no_descuenta_oficina(monkeypatch):
    from jobs import meli_ventas
    cur = CurJob(True)
    monkeypatch.setattr(meli_ventas, "get_db_connection", lambda: ConnJob(cur))
    meli_ventas.aplicar_ventas([{**_linea_meli(), "a_descontar": False, "es_full": 1}], False, [])
    assert cur.cambios_en_tarjeta() == []


def test_amazon_descuenta_y_repone_oficina(monkeypatch):
    from jobs import amazon_ventas as amz
    cur = CurJob(True)
    monkeypatch.setattr(amz, "get_db_connection", lambda: ConnJob(cur))
    cambios = []
    amz.aplicar_ventas([
        {"id_venta": "A1", "sku": "ABC", "valida": True, "es_nueva": True, "cantidad_final": 3, "es_full": 1},
        {"id_venta": "A2", "sku": "ABC", "valida": False, "es_nueva": False, "a_regresar": True, "cantidad_regresar": 5},
    ], False, cambios)
    assert cur.cambios_en_tarjeta() == [(-1, 7), (7, 7)]  # 2-3 = -1; la reposición lee la fila fija del fake: 2+5 = 7
    assert len(cambios) == 2
