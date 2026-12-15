# Lógica pura del duplicado de cotizaciones con precio vigente (sin BD).
from decimal import Decimal

from servicios import cotizacion_duplicado_logica as d


def item(sku="A-1", cantidad=2, precio=100.0, lista=None, nombre="Producto"):
    fila = {"sku": sku, "cantidad": cantidad, "precio_unitario": precio, "nombre_producto": nombre}
    if lista is not None:
        fila["lista_precio"] = lista
    return fila


def producto(precio=100.0, precio_2=120.0, precio_3=140.0, eliminado=0, nombre="Producto"):
    return {"sku": "A-1", "nombre": nombre, "precio": precio, "precio_2": precio_2,
            "precio_3": precio_3, "eliminado": eliminado}


def original(**extra):
    base = dict(codigo_cotizacion="ZTC-9", empresa="Cliente SA", subtotal=200.0,
                costo_envio=250.0, total=522.0, descuento_porcentaje=0)
    base.update(extra)
    return base


def test_clave_sku_normaliza():
    assert d.clave_sku("  ab-1  ") == "AB-1"
    assert d.clave_sku(None) == ""


def test_r2_tolera_none_decimal_y_texto():
    assert d.r2(None) == 0.0
    assert d.r2(Decimal("10.556")) == 10.56
    assert d.r2("7.1") == 7.1
    assert d.r2("no es número") == 0.0


def test_lista_de_cae_a_precio_a():
    assert d.lista_de({"lista_precio": "precio_2"}) == "precio_2"
    assert d.lista_de({"lista_precio": "PRECIO_3 "}) == "precio_3"
    assert d.lista_de({"lista_precio": "otra"}) == "precio"
    assert d.lista_de({}) == "precio"


def test_precio_vigente_motivos():
    assert d.precio_vigente(producto(), "precio") == (100.0, None)
    assert d.precio_vigente(None, "precio") == (None, "no existe")
    assert d.precio_vigente(producto(eliminado=1), "precio") == (None, "eliminado")
    assert d.precio_vigente(producto(precio=0), "precio") == (None, "sin precio")
    assert d.precio_vigente(producto(precio=None), "precio") == (None, "sin precio")


def test_plan_usa_la_lista_guardada_y_marca_sube_baja_igual():
    plan = d.plan_duplicado(
        original(),
        [item("A-1", 2, 100.0, "precio_2"), item("A-1", 1, 140.0, "precio_3")],
        {"A-1": producto(precio_2=120.0, precio_3=140.0)},
    )
    precios = [(f["precio_anterior"], f["precio_nuevo"], f["cambio"]) for f in plan["items"]]
    assert precios == [(100.0, 120.0, "sube"), (140.0, 140.0, "igual")]
    # 2*120 + 1*140 = 380 sin descuento
    assert plan["subtotal"] == 380.0
    assert plan["iva"] == round((380.0 + 250.0) * 0.16, 2)


def test_plan_aplica_el_descuento_guardado_sobre_los_precios_nuevos():
    plan = d.plan_duplicado(original(descuento_porcentaje=10),
                            [item(precio=500.0)], {"A-1": producto(precio=400.0)})
    # 2 x 400 = 800; 10 % = 80; neto 720
    assert plan["subtotal"] == 720.0
    assert plan["descuento_monto"] == 80.0
    assert plan["descuento_porcentaje"] == 10.0
    assert plan["iva"] == round((720.0 + 250.0) * 0.16, 2)
    assert plan["total"] == round(720.0 + 250.0 + (720.0 + 250.0) * 0.16, 2)


def test_plan_acota_el_descuento_y_lo_toma_del_original():
    assert d.plan_duplicado(original(descuento_porcentaje=150), [item()], {"A-1": producto()})["descuento_porcentaje"] == 100.0
    assert d.plan_duplicado(original(descuento_porcentaje=-5), [item()], {"A-1": producto()})["descuento_porcentaje"] == 0.0
    assert d.plan_duplicado(original(descuento_porcentaje=None), [item()], {"A-1": producto()})["descuento_porcentaje"] == 0.0


def test_plan_sin_descuento_porcentaje_en_el_original_es_cero():
    cot = original()
    cot.pop("descuento_porcentaje")
    assert d.plan_duplicado(cot, [item()], {"A-1": producto()})["descuento_monto"] == 0.0


def test_plan_envio_gratis_si_el_nuevo_subtotal_supera_7000():
    plan = d.plan_duplicado(original(), [item(cantidad=100)], {"A-1": producto(precio=100.0)})
    assert plan["subtotal"] == 10000.0
    assert plan["costo_envio"] == 0.0
    assert any("gratis" in a for a in plan["avisos"])


def test_plan_conserva_el_envio_si_ya_era_cero_o_no_supera_el_tope():
    assert d.plan_duplicado(original(costo_envio=0), [item()], {"A-1": producto()})["costo_envio"] == 0.0
    plan = d.plan_duplicado(original(), [item()], {"A-1": producto()})
    assert plan["costo_envio"] == 250.0 and plan["avisos"] == []


def test_plan_omite_sku_inexistente_y_eliminado():
    plan = d.plan_duplicado(
        original(),
        [item("A-1"), item("VIEJO"), item("BORRADO")],
        {"A-1": producto(), "BORRADO": producto(eliminado=1)},
    )
    assert [f["sku"] for f in plan["items"]] == ["A-1"]
    motivos = {o["sku"]: o["motivo"] for o in plan["omitidas"]}
    assert "catálogo" in motivos["VIEJO"]
    assert "eliminado" in motivos["BORRADO"]
    assert any("Se omitieron 2" in a for a in plan["avisos"])


def test_plan_sin_precio_vigente_conserva_el_anterior_y_avisa():
    plan = d.plan_duplicado(original(), [item(precio=90.0)], {"A-1": producto(precio=0)})
    fila = plan["items"][0]
    assert fila["precio_nuevo"] == 90.0 and fila["cambio"] == "igual"
    assert "precio anterior" in fila["aviso"]
    assert any("sin precio vigente" in a for a in plan["avisos"])


def test_plan_todas_omitidas_devuelve_items_vacio_y_aviso():
    plan = d.plan_duplicado(original(), [item("X")], {})
    assert plan["items"] == [] and plan["omitidas"][0]["sku"] == "X"
    assert any("Ningún producto" in a for a in plan["avisos"])
    assert plan["subtotal"] == 0.0 and plan["iva"] == 40.0 and plan["total"] == 290.0


def test_plan_usa_el_nombre_vigente_del_producto():
    plan = d.plan_duplicado(original(), [item(nombre="Viejo nombre")],
                            {"A-1": producto(nombre="Nuevo nombre")})
    assert plan["items"][0]["nombre_producto"] == "Nuevo nombre"


def test_resumen_original_redondea():
    resumen = d.resumen_original(original(subtotal=Decimal("100.555"), total=Decimal("116.644")))
    assert resumen["subtotal"] == 100.56 and resumen["total"] == 116.64
    assert resumen["codigo_cotizacion"] == "ZTC-9"
