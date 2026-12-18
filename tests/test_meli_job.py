# Tests del job MeLi: solo funciones puras (sin red ni DB).
from datetime import datetime
from zoneinfo import ZoneInfo

from jobs import meli_ventas as job


def orden(id_, sku, qty=1, unit=100.0, fee=10.0, logistic="self_service"):
    return {
        "id": id_, "pack_id": None, "date_created": "2026-10-07T10:00:00.000-06:00",
        "buyer": {"nickname": "comp"}, "shipping": {"id": "S1"},
        "payments": [{"id": "P1", "status": "approved", "payment_type": "credit_card"}],
        "order_items": [{"quantity": qty, "unit_price": unit, "sale_fee": fee,
                         "item": {"seller_sku": sku, "title": "Prod"}}],
        "_logistic": logistic,
    }


def test_limpiar_agrupa_multiplicador_y_full():
    paginas = [{"results": [
        orden("1", "ABC_3", qty=2),
        {**orden("2", "XYZFULL"), "shipping": {"id": "S2"},
         "order_items": [{"quantity": 1, "unit_price": 50, "sale_fee": 5,
                          "item": {"seller_sku": "XYZFULL", "title": "X"}}]},
        orden("3", "500_ESCFANBLA", qty=1, unit=20, fee=2),
    ]}]
    out = {l["id_venta"]: l for l in job.limpiar_ordenes(paginas)}
    assert out["1"]["sku_mod"] == "ABC" and out["1"]["cantidad_final"] == 6
    assert out["2"]["es_full"] == 1 and out["2"]["sku_mod"] == "XYZ"
    assert out["3"]["cantidad_final"] == 5


def test_ml_resuelve_paquetes_full_y_reintentos():
    codigos = ["ABCmL", "ABCML_3", "ABCmlFULL", "ABC_3Ml", "ABCFULLML", "500_ESCFANBLAML"]
    paginas = [{"results": [orden(i, codigo, qty=2) for i, codigo in enumerate(codigos)]}]
    costos = {"ABC": 10, "500": 20}
    base = job.limpiar_ordenes(paginas, costos)
    assert [l["codigo"] for l in base] == codigos
    assert [l["sku_mod"] for l in base] == ["ABC"] * 5 + ["500"]
    assert [l["cantidad_final"] for l in base] == [2, 6, 2, 6, 2, 10]
    assert [l["es_multiplo"] for l in base] == [False, True, False, True, False, False]
    lineas = job.enriquecer_lineas(base, costos, {}, {"0|ABC": True})
    assert [l["a_descontar"] for l in lineas] == [False, True, False, True, False, True]
    assert all(not l["sin_costo"] for l in lineas)


def test_ml_prioriza_codigo_exacto_y_agrupa_formatos():
    paginas = [{"results": [orden(1, "ABCML"), orden(2, "XYZML"), orden(2, "XYZ"),
                            orden(3, "ABC_3ML")]}]
    filas = job.limpiar_ordenes(paginas, {"ABCML": 0, "ABC": 10, "XYZ": 5, "ABC_3ML": 7})
    assert [(l["sku_mod"], l["cantidad_final"]) for l in filas] == [
        ("ABCML", 1), ("XYZ", 2), ("ABC_3ML", 1)]


def test_equivalencia_externa_meli_reemplaza_resolucion_y_multiplicador():
    equivalencias = {"ABC_2ML": {"sku": "SKU-REAL", "multiplicador": 4}}
    (fila,) = job.limpiar_ordenes(
        [{"results": [orden("1", "ABC_2ML", qty=3)]}],
        {"SKU-REAL": 12}, equivalencias)
    assert fila["codigo"] == "ABC_2ML"
    assert fila["sku_mod"] == fila["sku_registro"] == "SKU-REAL"
    assert fila["cantidad_final"] == 12 and fila["multiplicador"] == 4


def test_codigos_meli_sin_catalogo_no_se_fusionan_por_sku_base():
    filas = job.limpiar_ordenes(
        [{"results": [orden("1", "ABC_2"), orden("1", "ABC_3")]}], {})
    assert len(filas) == 2
    assert {(f["codigo"], f["sku_mod"], f["sku_registro"]) for f in filas} == {
        ("ABC_2", "ABC", "ABC_2"), ("ABC_3", "ABC", "ABC_3")}


def test_meli_reusa_partida_legacy_guardada_con_sku_base():
    (base,) = job.limpiar_ordenes([{"results": [orden("1", "ABC_3")]}], {})
    (linea,) = job.enriquecer_lineas(
        [base], {}, {}, {"1|ABC": True})
    assert linea["sku_registro"] == "ABC"
    assert linea["ya_descontada"] is True and linea["a_descontar"] is False


def test_meli_registra_incidencia_sin_intentar_descontar_stock(monkeypatch):
    from servicios import ventas_sin_descontar_db as vsd

    class Cur:
        rowcount = 0
        def __init__(self): self.queries = []
        def execute(self, q, p=None): self.queries.append((" ".join(q.split()), p)); self.rowcount = 0
        def fetchone(self): return None
        def close(self): pass

    class Conn:
        def __init__(self, cur): self.cur = cur
        def cursor(self): return self.cur
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass

    cur = Cur()
    monkeypatch.setattr(job, "get_db_connection", lambda: Conn(cur))
    guardadas = []
    monkeypatch.setattr(vsd, "registrar_incidencias", lambda c, o, items: guardadas.extend(items) or {
        "insertadas": 1, "grupos_nuevos": ["RAW-ML"],
    })
    linea = {"id_venta": "1", "codigo": "RAW-ML", "sku_mod": "RAW-ML", "sku_registro": "RAW-ML",
             "producto": "Prod", "cantidad": 2, "cantidad_final": 2, "multiplicador": 1,
             "fecha": "2026-12-18", "a_descontar": True, "sin_sku": True,
             "es_full": 0, "es_nueva": True, "ya_descontada": False}
    stats = job.aplicar_ventas([linea], False)
    assert stats["sin_sku"] == 1 and stats["incidencias_nuevas"] == 1
    assert guardadas[0]["codigo_origen"] == "RAW-ML" and guardadas[0]["piezas"] == 2
    assert not any(q.startswith("UPDATE productos") for q, _ in cur.queries)


def test_enriquecer_no_descuenta_fulfillment_aunque_sku_no_diga_full():
    lineas = [{"id_venta": "1", "sku_mod": "ABC", "shipping_id": "S1", "es_full": 0,
               "producto": "P", "cantidad": 1, "cantidad_final": 1, "codigo": "ABC"}]
    out = job.enriquecer_lineas(lineas, {"ABC": 10}, {"S1": "fulfillment"}, {})
    assert out[0]["a_descontar"] is False
    assert "NO se descontó" in (out[0]["alerta_logistica"] or "")


def test_enriquecer_si_descuenta_flex():
    lineas = [{"id_venta": "1", "sku_mod": "ABC", "shipping_id": "S1", "es_full": 0,
               "producto": "P", "cantidad": 1, "cantidad_final": 1, "codigo": "ABC"}]
    out = job.enriquecer_lineas(lineas, {"ABC": 10}, {"S1": "self_service"}, {})
    assert out[0]["canal"] == "Flex" and out[0]["a_descontar"] is True


def test_enriquecer_no_descuenta_full_por_sku():
    lineas = [{"id_venta": "1", "sku_mod": "XYZ", "shipping_id": "S1", "es_full": 1,
               "producto": "P", "cantidad": 1, "cantidad_final": 1, "codigo": "XYZFULL"}]
    out = job.enriquecer_lineas(lineas, {"XYZ": 10}, {"S1": "self_service"}, {})
    assert out[0]["a_descontar"] is False


def test_margen_reparte_neto_y_alerta_solo_nueva():
    lineas = [{"id_venta": "1", "sku_mod": "ABC", "bruto": 100.0, "costo": 10.0,
               "cantidad_final": 5, "es_nueva": True, "payment_id": "P1", "canal": "Flex"}]
    pagos = {"P1": {"transaction_details": {"net_received_amount": 40.0}}}
    (m,) = job.calcular_margenes(lineas, pagos)
    assert m["net_received_amount"] == 40.0 and m["alerta"] is True  # margen -20%
    (m2,) = job.calcular_margenes([{**lineas[0], "es_nueva": False}], pagos)
    assert m2["alerta"] is False


def test_procesar_cancelacion_marca_estatus_y_regresa_stock(monkeypatch):
    ejecutados = []

    class Cur:
        rowcount = 1

        def execute(self, q, p=None):
            ejecutados.append((" ".join(q.split()), p))

        def fetchall(self):
            return [{"sku": "ABC", "cantidad": 2}]

        def close(self):
            pass

    class DB:
        def cursor(self, dictionary=False):
            return Cur()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(job, "get_db_connection", lambda: DB())
    from servicios import mov_reg
    monkeypatch.setattr(mov_reg, "registrar_movimiento", lambda *a, **k: None)
    r = job.procesar_cancelacion("777", "test")
    assert r == {"order_id": "777", "regresadas": 1, "piezas": 2}
    updates = [q for q, _ in ejecutados if q.startswith("UPDATE")]
    assert len(updates) == 1 and "estatus = 'cancelada'" in updates[0]
    assert "inventario_descontado = 0" in updates[0]


def test_procesar_cancelacion_sin_filas_no_toca_nada(monkeypatch):
    class Cur:
        def execute(self, q, p=None):
            pass

        def fetchall(self):
            return []

        def close(self):
            pass

    class DB:
        def cursor(self, dictionary=False):
            return Cur()

        def close(self):
            pass

    monkeypatch.setattr(job, "get_db_connection", lambda: DB())
    assert job.procesar_cancelacion("000", "test") == {"order_id": "000", "regresadas": 0, "piezas": 0}


def test_reporte_incluye_descuento_y_totales():
    ahora = datetime(2026, 10, 8, 13, 0, tzinfo=ZoneInfo("America/Mexico_City"))
    linea = {"id_venta": "1", "pack_id": None, "sku_mod": "ABC", "codigo": "ABC", "producto": "P",
             "cantidad": 1, "cantidad_final": 2, "multiplicador": 2, "bruto": 100.0, "precio": 90.0,
             "fecha": "2026-10-08", "hora": "10:00", "otros": "", "canal": "Flex", "es_full": 0,
             "es_flex": True, "sin_costo": False, "costo": 10, "es_nueva": True, "a_descontar": True,
             "alerta_logistica": None, "estado_amazon": None}
    chunks = job.build_reporte([linea], [], ahora)
    assert len(chunks) == 1 and "ABC" in chunks[0] and "−2 pza" in chunks[0]


def test_reporte_meli_no_presenta_sku_desconocido_como_descuento_hecho():
    ahora = datetime(2026, 10, 8, 13, 0, tzinfo=ZoneInfo("America/Mexico_City"))
    linea = {"id_venta": "RAW1", "sku_mod": "BASE", "sku_registro": "RAW_2",
             "codigo": "RAW_2", "producto": "P", "cantidad": 1, "cantidad_final": 2,
             "bruto": 20, "precio": 18, "fecha": "2026-10-08", "hora": "10:00",
             "canal": "Flex", "es_full": 0, "es_flex": True, "sin_costo": True,
             "sin_sku": True, "costo": 0, "es_nueva": True, "a_descontar": True}
    texto = "\n".join(job.build_reporte([linea], [], ahora))
    assert "Sin SKU en catálogo" in texto and "RAW_2" in texto
    assert "Inventario a descontar por SKU" not in texto


def _linea_meli(id_venta, fecha):
    return {"id_venta": id_venta, "pack_id": None, "sku_mod": "ABC", "codigo": "ABC", "producto": "P",
            "cantidad": 1, "cantidad_final": 1, "multiplicador": 1, "bruto": 50.0, "precio": 45.0,
            "fecha": fecha, "hora": "10:00", "otros": "", "canal": "Flex", "es_full": 0,
            "es_flex": True, "sin_costo": False, "costo": 10, "es_nueva": True, "a_descontar": True,
            "alerta_logistica": None, "estado_amazon": None}


def test_reporte_ventas_solo_del_dia_atrasadas_en_inventario():
    ahora = datetime(2026, 10, 8, 13, 0, tzinfo=ZoneInfo("America/Mexico_City"))
    chunks = job.build_reporte([_linea_meli("DIA", "2026-10-08"), _linea_meli("VIEJA", "2026-10-05")], [], ahora)
    texto = "\n".join(chunks)
    assert "<code>DIA</code>" in texto and "<code>VIEJA</code>" not in texto
    assert "Atrasadas" in texto and "Totales del día" in texto
    assert "Corte:" in texto
