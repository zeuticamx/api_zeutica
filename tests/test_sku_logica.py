from servicios.sku_logica import SUFIJO_AMAZON, SUFIJO_MELI, codigo_venta, quitar_sufijo


def test_quita_solo_una_marca_y_respeta_la_base():
    assert quitar_sufijo("  AbcMLml ", SUFIJO_MELI) == "AbcML"
    assert quitar_sufijo("ML", SUFIJO_MELI) == "ML"
    assert quitar_sufijo("AfbaB", SUFIJO_AMAZON) == "AfbaB"
    assert codigo_venta("ABCFBA", SUFIJO_MELI, {}) == "ABCFBA"
    assert codigo_venta("ABCML", SUFIJO_AMAZON, {}) == "ABCML"


def test_base_literal_en_paquete():
    assert codigo_venta("ABCML_3", SUFIJO_MELI, {"ABCML": 0}) == "ABCML_3"
    assert codigo_venta("ABCFBA_3", SUFIJO_AMAZON, {"ABCFBA": 0}) == "ABCFBA_3"
