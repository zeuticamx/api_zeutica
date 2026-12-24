# Lógica pura de órdenes de venta (spec 002, T1). Sin BD ni reloj.
from datetime import date, datetime

import pytest

from servicios import ordenes_venta_logica as L


# ---------- Folios ----------

def test_formato_folio():
    assert L.formato_folio(1) == "OV-0001"
    assert L.formato_folio(123) == "OV-0123"
    assert L.formato_folio(9999) == "OV-9999"
    assert L.formato_folio(12345) == "OV-12345"  # sin tope


def test_numero_folio():
    assert L.numero_folio("OV-0123") == 123
    assert L.numero_folio("ov-12345") == 12345
    assert L.numero_folio("X") is None
    assert L.numero_folio(None) is None


@pytest.mark.parametrize("texto,esperado", [
    ("  cot-001 ", "COT-001"), ("abc", "ABC"), ("", None), ("   ", None), (None, None),
])
def test_normalizar_folio_cotizacion(texto, esperado):
    assert L.normalizar_folio_cotizacion(texto) == esperado


# ---------- Venta del portal (R31) ----------

def p(plataforma, comprador="Juan Pérez"):
    return {"plataforma": plataforma, "nombreComprador": comprador}


@pytest.mark.parametrize("partidas", [
    [p("Directo")],
    [p("Local")],
    [p("SISTEMA ZEUTICA", "Cliente normal")],
    [p("  sistema   zeutica ", "Cliente normal")],
    [p("Otra cosa")],
    [p(None, None)],
    [p("Directo"), p("Local")],
])
def test_ventas_del_portal(partidas):
    assert L.es_venta_portal(partidas) is True


@pytest.mark.parametrize("partidas", [
    [p("Mercado Libre")],
    [p("MERCADOLIBRE")],
    [p("MeLi Full")],
    [p("amazon")],
    [p("Amazon FBA")],
    [p("BODEGA")],
    [p("bodega")],
    [p("SISTEMA ZEUTICA", "Cleanest Choice SA")],
    [p("Directo", "uso de bodega")],
    [p("Directo", "  USO   DE BODEGA ")],
    [p("Cleanest")],
])
def test_ventas_excluidas(partidas):
    assert L.es_venta_portal(partidas) is False


def test_venta_mixta_se_trata_como_excluida():
    assert L.es_venta_portal([p("Directo"), p("Amazon")]) is False


def test_bodega_solo_exacto_en_plataforma():
    # R31.2: exactamente BODEGA; «Bodega norte» no es excluida por esta regla
    assert L.es_venta_portal([p("Bodega norte")]) is True


def test_venta_sin_partidas_no_es_del_portal():
    assert L.es_venta_portal([]) is False


# ---------- Estado de pago (R19, CL11, CL12) ----------

@pytest.mark.parametrize("condicion", ["N/A", "BODEGA", "CONTADO", "Contado", "OTRA"])
def test_pago_no_credito_es_pagado(condicion):
    assert L.estado_pago(condicion, [100], []) == "Pagado"


@pytest.mark.parametrize("condicion", [None, "", "   "])
def test_pago_sin_condicion_es_sin_dato(condicion):
    assert L.estado_pago(condicion, [0], [50]) is None


def test_credito_sin_saldo_es_sin_dato():
    assert L.estado_pago("CREDITO", [], []) is None
    assert L.estado_pago("CREDITO", [None, None], [10]) is None


def test_credito_saldo_cero_o_negativo_es_pagado():
    assert L.estado_pago("CREDITO", [0], []) == "Pagado"
    assert L.estado_pago("CREDITO", [-5], []) == "Pagado"


def test_credito_saldo_sin_abonos_es_pendiente():
    assert L.estado_pago("CREDITO", [500], []) == "Pendiente"


def test_credito_saldo_con_abono_es_parcial():
    assert L.estado_pago("CREDITO", [500], [100]) == "Parcial"


def test_abonos_en_cero_no_cuentan():
    assert L.estado_pago("CREDITO", [500], [0, 0]) == "Pendiente"
    assert L.estado_pago("CREDITO", [500], [None, 0, 20]) == "Parcial"


def test_credito_usa_el_saldo_maximo_y_un_negativo_no_cambia_el_estado():
    assert L.estado_pago("CREDITO", [-10, 300], [50]) == "Parcial"
    assert L.estado_pago("CREDITO", [0, 300], []) == "Pendiente"
    assert L.estado_pago("CREDITO", [-10, 0], [50]) == "Pagado"


def test_credito_es_comparacion_exacta():
    assert L.estado_pago("credito", [500], []) == "Pagado"  # no es CREDITO exacto


# ---------- Estado de la orden ----------

def test_estado_orden():
    assert L.estado_orden(["activa", "activa"]) == "activa"
    assert L.estado_orden(["cancelada", "cancelada"]) == "cancelada"
    assert L.estado_orden(["activa", "cancelada"]) == "activa"
    assert L.estado_orden([]) == "cancelada"
    assert L.estado_orden([None]) == "cancelada"


# ---------- Envío (R18, R23, CL10) ----------

def g(estatus, numero_envio=1, id=1, carrier="Fedex", guia="G1"):
    return {"estatus": estatus, "numero_envio": numero_envio, "id": id, "carrier": carrier, "tracking_number": guia}


def test_estatus_texto():
    assert L.estatus_texto("in_transit") == "En tránsito"
    assert L.estatus_texto("delivered") == "Entregado"
    assert L.estatus_texto("canceled") == "Cancelada"
    assert L.estatus_texto("cancelled") == "Cancelada"
    assert L.estatus_texto("algo_raro") == "algo_raro"
    assert L.estatus_texto(None) is None
    assert L.estatus_texto("") is None


def test_guias_activas_excluye_canceladas():
    gs = [g("canceled"), g("CANCELLED"), g("created"), g(None)]
    assert len(L.guias_activas(gs)) == 2


def test_ultimo_envio_mayor_numero_y_mayor_id():
    gs = [g("in_transit", 1, 1), g("created", 2, 5), g("created", 2, 7, guia="G7"), g("canceled", 3, 9)]
    u = L.ultimo_envio(gs)
    assert u["id"] == 7 and u["numero_envio"] == 2


def test_ultimo_envio_sin_activas():
    assert L.ultimo_envio([g("canceled")]) is None
    assert L.ultimo_envio([]) is None


def test_resumen_envio():
    gs = [g("in_transit", 1, 1), g("delivered", 2, 2, guia="G2"), g("canceled", 3, 3), g("created", 2, 4, guia="G4")]
    r = L.resumen_envio(gs, False)
    assert r["activos"] == 2  # envíos 1 y 2
    assert r["ultimo"]["guia"] == "G4"
    assert r["ultimo"]["carrier"] == "Fedex"
    assert r["ultimo"]["estatus"] == "created"
    assert r["ultimo"]["estatus_texto"] == L.estatus_texto("created")
    assert r["ultimo"]["numero_envio"] == 2
    assert r["entregada_mostrador"] is False


def test_resumen_envio_sin_guias_y_mostrador():
    r = L.resumen_envio([], True)
    assert r == {"activos": 0, "ultimo": None, "entregada_mostrador": True}


@pytest.mark.parametrize("estatus", ["picked_up", "in_transit", "out_for_delivery"])
def test_en_transito_si(estatus):
    assert L.en_transito([g(estatus)]) is True


@pytest.mark.parametrize("estatus", [
    "created", "label_created", "generated", "waiting", "waiting_pickup", "delivered", "returned",
    "cancelled", "canceled", "failed", "expired", "exception", "desconocido", None,
])
def test_en_transito_no(estatus):
    assert L.en_transito([g(estatus)]) is False


def test_en_transito_ignora_guias_canceladas():
    assert L.en_transito([g("canceled"), g("created")]) is False
    assert L.en_transito([g("canceled"), g("in_transit", 2, 2)]) is True


def test_por_despachar():
    assert L.por_despachar([], False, "activa") is True
    assert L.por_despachar([g("canceled")], False, "activa") is True  # sin envío activo
    assert L.por_despachar([g("created")], False, "activa") is False
    assert L.por_despachar([], True, "activa") is False  # mostrador
    assert L.por_despachar([], False, "activa", True) is False  # despachado
    assert L.por_despachar([], False, "cancelada") is False


def test_cl10_unico_envio_con_incidencia_no_esta_en_filtros():
    for est in ("created", "label_created", "generated", "waiting", "waiting_pickup", "exception", "failed", "expired"):
        gs = [g(est)]
        assert L.en_transito(gs) is False
        assert L.por_despachar(gs, False, "activa") is False


def test_por_facturar():
    assert L.por_facturar(True, None, "activa") is True
    assert L.por_facturar(True, "", "activa") is True
    assert L.por_facturar(True, "F-1", "activa") is False
    assert L.por_facturar(False, None, "activa") is False
    assert L.por_facturar(True, None, "cancelada") is False
    assert L.por_facturar(None, None, "activa") is False


# ---------- Factura de la orden (CL18) ----------

def test_estado_factura_orden_uniforme():
    r = L.estado_factura_orden([
        {"id": 1, "facturable": 1, "facturada": 1, "factura": "F-1"},
        {"id": 2, "facturable": 1, "facturada": 1, "factura": "F-1"},
    ])
    assert r == {"facturable": True, "facturada": True, "folio": "F-1", "folios_distintos": False}


def test_estado_factura_orden_mixta():
    r = L.estado_factura_orden([
        {"id": 5, "facturable": 1, "facturada": 1, "factura": "F-9"},
        {"id": 3, "facturable": 0, "facturada": 0, "factura": None},
        {"id": 4, "facturable": 1, "facturada": 0, "factura": "F-2"},
    ])
    assert r["facturable"] is True       # alguna lo es
    assert r["facturada"] is False       # no todas las facturables
    assert r["folio"] == "F-2"           # menor id con folio
    assert r["folios_distintos"] is True


def test_estado_factura_orden_sin_facturable():
    r = L.estado_factura_orden([{"id": 1, "facturable": 0, "facturada": 0, "factura": None}])
    assert r == {"facturable": False, "facturada": False, "folio": None, "folios_distintos": False}


def test_estado_factura_orden_sin_partidas():
    r = L.estado_factura_orden([])
    assert r["facturable"] is False and r["folio"] is None


# ---------- Orden principal ----------

def test_orden_principal_prefiere_activa_de_mayor_folio():
    ords = [
        {"folio": "OV-0001", "estado": "activa"},
        {"folio": "OV-0005", "estado": "cancelada"},
        {"folio": "OV-0003", "estado": "activa"},
    ]
    assert L.orden_principal(ords)["folio"] == "OV-0003"


def test_orden_principal_sin_activas_toma_mayor_folio():
    ords = [{"folio": "OV-0001", "estado": "cancelada"}, {"folio": "OV-0012", "estado": "cancelada"}]
    assert L.orden_principal(ords)["folio"] == "OV-0012"


def test_orden_principal_compara_numero_no_texto():
    ords = [{"folio": "OV-9999", "estado": "activa"}, {"folio": "OV-10000", "estado": "activa"}]
    assert L.orden_principal(ords)["folio"] == "OV-10000"


def test_folio_desde_cotizacion():
    assert L.folio_desde_cotizacion("ZTC-422") == "OV-422"
    assert L.folio_desde_cotizacion(" ztc-007 ") == "OV-007"
    for raro in (None, "", "ABC-1", "ZTC-", "ZTC-12A", "NO-EXISTE"):
        assert L.folio_desde_cotizacion(raro) is None


def test_elegir_folio_heredado_agrega_sufijo_si_esta_ocupado():
    assert L.elegir_folio_heredado("OV-9", []) == "OV-9"
    assert L.elegir_folio_heredado("OV-9", ["OV-9"]) == "OV-9-2"
    assert L.elegir_folio_heredado("OV-9", ["OV-9", "OV-9-2"]) == "OV-9-3"
    assert L.elegir_folio_heredado("OV-9", ["OV-90"]) == "OV-9"


def test_formato_sin_cotizacion_y_numero_de_los_formatos_nuevos():
    assert L.formato_folio(7, L.PREFIJO_SIN_COTIZACION) == "OV-M-0007"
    assert L.numero_folio("OV-M-0007") == 7 and L.numero_folio("OV-422-3") == 422
    assert L.sufijo_folio("OV-422") == 1 and L.sufijo_folio("OV-422-3") == 3


def test_orden_principal_con_sufijo_y_con_id():
    assert L.orden_principal([{"folio": "OV-9", "estado": "activa"},
                              {"folio": "OV-9-2", "estado": "activa"}])["folio"] == "OV-9-2"
    # con id gana la más reciente aunque su número de folio sea menor
    ords = [{"id": 1, "folio": "OV-0300", "estado": "activa"}, {"id": 2, "folio": "OV-12", "estado": "activa"}]
    assert L.orden_principal(ords)["folio"] == "OV-12"


def test_orden_principal_vacio():
    assert L.orden_principal([]) is None


# ---------- Próxima acción (R29) ----------

HOY = date(2026, 12, 6)


def inter(id, fecha, proxima_fecha=None, accion="Llamar", cerrado=0):
    return {"id": id, "fecha": fecha, "proxima_fecha": proxima_fecha, "proxima_accion": accion, "seguimiento_cerrado": cerrado}


def test_proxima_accion_la_mas_reciente_abierta_con_fecha():
    ints = [
        inter(1, datetime(2026, 12, 1, 9), date(2026, 12, 10), "A"),
        inter(2, datetime(2026, 12, 3, 9), date(2026, 12, 20), "B"),
        inter(3, datetime(2026, 12, 4, 9), None, "sin fecha"),
        inter(4, datetime(2026, 12, 5, 9), date(2026, 12, 25), "cerrada", cerrado=1),
    ]
    r = L.proxima_accion(ints, HOY)
    assert r == {"proxima_accion": "B", "proxima_fecha": date(2026, 12, 20), "vencida": False}


def test_proxima_accion_vencida_no_se_oculta():
    r = L.proxima_accion([inter(1, datetime(2026, 11, 1), date(2026, 12, 5), "Cobrar")], HOY)
    assert r["vencida"] is True and r["proxima_accion"] == "Cobrar"


def test_proxima_accion_hoy_no_es_vencida():
    r = L.proxima_accion([inter(1, datetime(2026, 12, 1), HOY)], HOY)
    assert r["vencida"] is False


def test_proxima_accion_cerradas_o_vacio():
    assert L.proxima_accion([inter(1, datetime(2026, 12, 1), HOY, cerrado=1)], HOY) is None
    assert L.proxima_accion([], HOY) is None


def test_proxima_accion_acepta_fecha_datetime_y_texto():
    r = L.proxima_accion([inter(1, "2026-12-01 10:00:00", datetime(2026, 12, 5, 0, 0))], HOY)
    assert r["vencida"] is True


# ---------- Volcado (R36-R38) ----------

def test_armar_nota_volcado():
    assert L.armar_nota_volcado("ESPERANDO", None) == "Seguimiento previo: ESPERANDO"
    assert L.armar_nota_volcado("OTROS", "Llamar el lunes") == "Seguimiento previo: OTROS - Llamar el lunes"
    assert L.armar_nota_volcado("OTROS", None) == "Seguimiento previo: OTROS"
    assert L.armar_nota_volcado("texto libre antiguo", "x") == "Seguimiento previo: texto libre antiguo"
    assert L.armar_nota_volcado(None, None) is None
    assert L.armar_nota_volcado("  ", "x") is None


def test_plan_volcado():
    assert L.plan_volcado({"cliente_id": 7, "seguimiento": "ENVIADO", "seguimiento_volcado": None}) == "volcar"
    assert L.plan_volcado({"cliente_id": None, "seguimiento": "ENVIADO", "seguimiento_volcado": None}) == "sin_cliente"
    assert L.plan_volcado({"cliente_id": 7, "seguimiento": None, "seguimiento_volcado": None}) == "sin_valor"
    assert L.plan_volcado({"cliente_id": 7, "seguimiento": "  ", "seguimiento_volcado": None}) == "sin_valor"
    assert L.plan_volcado({"cliente_id": 7, "seguimiento": "ENVIADO", "seguimiento_volcado": 1}) == "ya_marcada"


# ---------- Búsqueda y paginación (R16) ----------

def test_validar_busqueda():
    assert L.validar_busqueda(None) is None
    assert L.validar_busqueda("  ") is None
    assert L.validar_busqueda(" abc ") == "abc"
    assert L.validar_busqueda("x" * 100) == "x" * 100
    with pytest.raises(ValueError):
        L.validar_busqueda("x" * 101)


def test_validar_paginacion():
    assert L.validar_paginacion(None, None) == (50, 0)
    assert L.validar_paginacion(200, 10) == (200, 10)
    with pytest.raises(ValueError):
        L.validar_paginacion(201, 0)
    with pytest.raises(ValueError):
        L.validar_paginacion(0, 0)
    with pytest.raises(ValueError):
        L.validar_paginacion(50, -1)


def test_validar_filtro_y_escapar_like():
    assert L.validar_filtro(None) == "todas"
    assert L.validar_filtro("en_transito") == "en_transito"
    with pytest.raises(ValueError):
        L.validar_filtro("otro")
    assert L.escapar_like("50%_a\\b") == "50\\%\\_a\\\\b"


# ---------- Seguimiento manual del envío ----------

def test_validar_seguimiento_envio():
    assert L.validar_seguimiento_envio(" en tránsito ".replace("á", "a"), "x") == ("EN_TRANSITO", None)
    assert L.validar_seguimiento_envio("sin envio", None) == ("SIN_ENVIO", None)
    assert L.validar_seguimiento_envio("otros", " a ") == ("OTROS", "a")
    for malo in (None, "", "LLAMAR", 3):
        with pytest.raises(ValueError):
            L.validar_seguimiento_envio(malo)
    with pytest.raises(ValueError):
        L.validar_seguimiento_envio("OTROS", "")
    with pytest.raises(ValueError):
        L.validar_seguimiento_envio("OTROS", "x" * 256)


def test_plan_seguimiento_envio_idempotente():
    ahora = datetime(2026, 1, 1)
    assert L.plan_seguimiento_envio("ENTREGADO", None, "ENTREGADO", None, "ana", ahora) is None
    assert L.plan_seguimiento_envio(None, None, "ENTREGADO", None, "ana", ahora)["por"] == "ana"
    assert L.plan_seguimiento_envio("OTROS", "a", "OTROS", "b", "ana", ahora) is not None


# ---------- Relación de factura desde la orden ----------

def test_validar_factura_normaliza_y_descarta_sin_factura():
    assert L.validar_factura(" F-1 ", " PUE ", "2026-05-04T10:00:00") == ("F-1", "PUE", "2026-05-04")
    assert L.validar_factura("  ", "PUE", "2026-05-04") == (None, None, None)
    assert L.validar_factura(None) == (None, None, None)
    assert L.validar_factura("F-1") == ("F-1", None, None)


@pytest.mark.parametrize("args", [("x" * 101,), ("F-1", "m" * 101), ("F-1", None, "04/05/2026"), ("F-1", None, "nada")])
def test_validar_factura_rechaza(args):
    with pytest.raises(ValueError):
        L.validar_factura(*args)


def test_plan_factura_idempotente_y_cambios():
    ps = [{"factura": "F-1", "facturada": 1}, {"factura": "F-1", "facturada": 1}]
    assert L.plan_factura(ps, "F-1", None, None, None, False, 0) is None
    assert L.plan_factura(ps, "F-2", None, None, None, False, 0)["factura"] == "F-2"
    # una partida sin marcar rompe la homogeneidad
    assert L.plan_factura(ps + [{"factura": None, "facturada": 0}], "F-1", None, None, None, False, 0) is not None
    assert L.plan_factura([{"factura": None, "facturada": 0}], None, None, None, None, False, 1) is None
    quitar = L.plan_factura(ps, None, None, None, None, False, 1)
    assert quitar["bajar_enviada"] is True and quitar["toca_cotizacion"] is False


def test_plan_factura_toca_cotizacion_solo_si_principal_y_no_cancelada():
    ps = [{"factura": "F-1", "facturada": 1}]
    cot = {"cancelada": 0, "relacion_factura": "F-1", "metodo_pago": None, "fecha_pago": None}
    assert L.plan_factura(ps, "F-1", "PUE", None, cot, True, 0)["toca_cotizacion"] is True
    assert L.plan_factura(ps, "F-1", "PUE", None, cot, False, 0) is None
    assert L.plan_factura(ps, "F-1", "PUE", None, dict(cot, cancelada=1), True, 0) is None
