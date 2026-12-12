# Creación de la orden de venta en POST /ventas/registrar (spec 002, T2), con BD falsa.
# El FOR UPDATE de la cotización, el UNIQUE de cotizacion_viva y el rollback NO se han probado
# contra un MySQL real.
import pytest
from mysql.connector import errorcode

from routers import ventas
from servicios import notificaciones_service

# Reutiliza la BD falsa, los fixtures y los datos de test_ventas.py
from test_ventas import client, db, error_mysql, venta_completa  # noqa: F401

STOCK = {"A-001": 10, "B-002": 5}


def _post(client, **extra):
    return client.post("/ventas/registrar", json=venta_completa(**extra))


def test_una_venta_de_varias_partidas_crea_una_sola_orden(client, db):
    db.stock = dict(STOCK)
    r = _post(client)
    assert r.status_code == 200, r.text
    assert r.json()["orden"] == {"folio": "OV-M-0001"}
    (orden,) = db.ordenes
    assert orden["folio"] == "OV-M-0001" and orden["id_ventas"] == "1234567890" and orden["creada_por"] == "tester"
    assert orden["cotizacion_codigo"] is None and orden["cotizacion_viva"] is None and orden["flete_cotizado"] is None


def test_los_folios_son_consecutivos(client, db):
    db.stock = {"A-001": 10, "B-002": 10}
    assert _post(client, id_venta=1).json()["orden"]["folio"] == "OV-M-0001"
    assert _post(client, id_venta=2).json()["orden"]["folio"] == "OV-M-0002"


def test_la_orden_hereda_el_numero_de_la_cotizacion(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-422": None}
    r = _post(client, cotizacion="ZTC-422")
    assert r.status_code == 200, r.text
    assert r.json()["orden"] == {"folio": "OV-422"}
    assert db.ordenes[0]["folio"] == "OV-422" and db.contador == 0  # no gasta el contador


def test_la_orden_hereda_los_ceros_de_la_cotizacion(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-007": None}
    assert _post(client, cotizacion="ZTC-007").json()["orden"]["folio"] == "OV-007"


def test_cotizacion_cancelada_tambien_hereda_el_numero(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones, db.canceladas = {"ZTC-9": None}, {"ZTC-9"}
    assert _post(client, cotizacion="ZTC-9").json()["orden"]["folio"] == "OV-9"


def test_segunda_orden_sobre_la_misma_cotizacion_lleva_sufijo(client, db):
    # La cotización ya no está viva (p. ej. reabierta): la segunda orden toma OV-9-2.
    db.stock = {"A-001": 10, "B-002": 10}
    db.cotizaciones, db.canceladas = {"ZTC-9": None}, {"ZTC-9"}
    assert _post(client, id_venta=1, cotizacion="ZTC-9").json()["orden"]["folio"] == "OV-9"
    assert _post(client, id_venta=2, cotizacion="ZTC-9").json()["orden"]["folio"] == "OV-9-2"
    assert _post(client, id_venta=3, cotizacion="ZTC-9").json()["orden"]["folio"] == "OV-9-3"


def test_con_cotizacion_guarda_folio_viva_y_flete_y_la_marca_vendida(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-7": None}
    db.fletes = {"ZTC-7": 0}  # 0 es un valor real, no «sin dato»
    r = _post(client, cotizacion=" ztc-7 ")
    assert r.status_code == 200, r.text
    (orden,) = db.ordenes
    assert (orden["cotizacion_codigo"], orden["cotizacion_viva"], orden["flete_cotizado"]) == ("ZTC-7", "ZTC-7", 0)
    assert db.vendidas == {"ZTC-7"}
    assert {v["cotizacion"] for v in db.registradas} == {"ZTC-7"}


def test_cotizacion_sin_costo_de_envio_deja_flete_nulo(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-7": None}
    _post(client, cotizacion="ZTC-7")
    assert db.ordenes[0]["flete_cotizado"] is None


def test_folio_inexistente_crea_orden_sin_cotizacion(client, db):
    db.stock = dict(STOCK)
    r = _post(client, cotizacion="NO-EXISTE")
    assert r.status_code == 200
    assert db.ordenes[0]["cotizacion_codigo"] is None and db.vendidas == set()


def test_cotizacion_cancelada_crea_orden_sin_marcar_ni_heredar(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones, db.canceladas, db.fletes = {"ZTC-9": "F-1"}, {"ZTC-9"}, {"ZTC-9": 250}
    r = _post(client, cotizacion="ZTC-9")
    assert r.status_code == 200 and r.json()["facturada"] is False
    (orden,) = db.ordenes
    assert (orden["cotizacion_codigo"], orden["cotizacion_viva"], orden["flete_cotizado"]) == ("ZTC-9", None, None)
    assert db.vendidas == set()
    assert db.consultas("UPDATE cotizaciones") == []


def test_cotizacion_vendida_da_409_sin_tocar_stock_ni_orden(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones, db.vendidas = {"ZTC-5": None}, {"ZTC-5"}
    r = _post(client, cotizacion="ZTC-5")
    assert r.status_code == 409
    assert "ZTC-5" in r.json()["detail"] and "ya está vendida" in r.json()["detail"] and "reabra" in r.json()["detail"]
    assert db.stock == STOCK and db.registradas == [] and db.ordenes == []
    assert db.consultas("SELECT stock_bodega") == []
    ventas.send_telegram_alert.assert_not_called()
    notificaciones_service.crear_y_notificar_todos.assert_not_called()


@pytest.mark.parametrize("plataforma", ["Amazon", "Mercado Libre"])
def test_plataforma_excluida_no_crea_orden_pero_marca_la_cotizacion_vendida(client, db, plataforma):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-3": None}
    r = _post(client, plataforma=plataforma, cotizacion="ZTC-3")
    assert r.status_code == 200
    assert r.json()["orden"] is None and db.ordenes == [] and db.contador == 0
    assert db.vendidas == {"ZTC-3"}


def test_plataforma_excluida_con_cotizacion_vendida_tambien_da_409(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones, db.vendidas = {"ZTC-3": None}, {"ZTC-3"}
    assert _post(client, plataforma="Amazon", cotizacion="ZTC-3").status_code == 409


def test_doble_clic_da_409_con_el_folio_y_sin_segundo_aviso(client, db):
    db.stock = {"A-001": 10, "B-002": 10}
    db.tarjetas = [{"id": 1, "sku": "A-001", "warehouse_id": "Oficina", "cantidad": 10},
                   {"id": 2, "sku": "B-002", "warehouse_id": "Oficina", "cantidad": 10}]  # sin aviso de Oficina
    assert _post(client).status_code == 200
    r = _post(client)
    assert r.status_code == 409
    assert r.json()["detail"] == "La venta '1234567890' ya fue registrada previamente (Orden OV-M-0001)"
    assert len(db.ordenes) == 1
    assert notificaciones_service.crear_y_notificar_todos.await_count == 1
    assert ventas.send_telegram_alert.call_count == 1


def test_dos_ventas_de_la_misma_cotizacion_la_segunda_es_409(client, db):
    db.stock = {"A-001": 10, "B-002": 10}
    db.cotizaciones = {"ZTC-1": None}
    assert _post(client, id_venta=1, cotizacion="ZTC-1").status_code == 200
    assert _post(client, id_venta=2, cotizacion="ZTC-1").status_code == 409
    assert len(db.ordenes) == 1


def test_la_cotizacion_se_bloquea_antes_que_los_skus_y_la_orden_va_al_final(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-7": None}
    _post(client, cotizacion="ZTC-7")
    q = [x for x, _ in db.ejecutados]

    def pos(prefijo):
        return next(i for i, x in enumerate(q) if x.startswith(prefijo))

    assert pos("SELECT id FROM ventasRegistro") < pos("SELECT relacion_factura") < pos("SELECT stock_bodega")
    assert pos("SELECT relacion_factura") < pos("INSERT INTO ventasRegistro") < pos("UPDATE productos SET stock_bodega")
    assert pos("UPDATE productos SET stock_bodega") < pos("UPDATE cotizaciones SET vendido") \
        < pos("SELECT folio FROM ordenes_venta WHERE folio") < pos("INSERT INTO ordenes_venta")
    assert q[pos("SELECT relacion_factura")].endswith("FOR UPDATE")
    assert db.commits == 1


def test_fallo_al_insertar_la_orden_revierte_toda_la_venta_y_no_notifica(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-7": None}
    db.error_en, db.error = "INSERT INTO ordenes_venta", error_mysql(errorcode.ER_DATA_TOO_LONG)
    r = _post(client, cotizacion="ZTC-7")
    assert r.status_code == 500
    assert db.commits == 0 and db.rollbacks >= 1
    assert db.stock == STOCK and db.registradas == [] and db.vendidas == set()
    assert db.ordenes == [] and db.contador == 0  # el rollback también deshace el folio
    ventas.send_telegram_alert.assert_not_called()
    notificaciones_service.crear_y_notificar_todos.assert_not_called()


def test_fallo_del_contador_de_folios_revierte_la_venta(client, db):
    db.stock = dict(STOCK)
    db.error_en, db.error = "FROM ordenes_venta_contador", RuntimeError("sin contador")
    r = _post(client)
    assert r.status_code == 500
    assert db.commits == 0 and db.registradas == [] and db.stock == STOCK
    ventas.send_telegram_alert.assert_not_called()


def test_choque_del_indice_de_cotizacion_viva_da_409_claro(client, db):
    db.stock = dict(STOCK)
    db.cotizaciones = {"ZTC-7": None}
    db.error_en = "INSERT INTO ordenes_venta"
    db.error = error_mysql(errorcode.ER_DUP_ENTRY)
    db.error.msg = "Duplicate entry 'ZTC-7' for key 'uq_ov_cotizacion_viva'"
    r = _post(client, cotizacion="ZTC-7")
    assert r.status_code == 409 and "ZTC-7" in r.json()["detail"] and "reabra" in r.json()["detail"]
    assert db.registradas == [] and db.stock == STOCK


def test_la_bitacora_registra_la_orden_despues_del_commit(client, db, monkeypatch):
    db.stock = dict(STOCK)
    registros = []
    monkeypatch.setattr(ventas.mov_reg, "registrar_movimiento", lambda u, a, s: registros.append((u, a, s)))
    _post(client)
    assert ("tester", "Creó orden OV-M-0001 (venta '1234567890')", "Ventas") in registros
