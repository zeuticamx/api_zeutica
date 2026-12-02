# Tests del job stock MeLi: solo funciones puras (sin red ni DB).
import pytest

from jobs import meli_stock as job


def test_multiplicador_y_15_porciento():
    # 100 uds, mult 5 -> 20 paquetes -> 15% = 3
    nuevo, paq = job.calcular_nuevo_stock("ABC", "buy_it_now", 100, 5)
    assert (nuevo, paq) == (3, 20)


def test_tap_usa_8_porciento():
    nuevo, paq = job.calcular_nuevo_stock("TAPETE1", "1", 100, 1)
    assert nuevo == 8 and paq == 100  # floor(100 * .08)


def test_minimo_2_si_hay_paquetes():
    nuevo, paq = job.calcular_nuevo_stock("ABC", "buy_it_now", 3, 1)
    assert nuevo == 2 and paq == 3  # floor(3*.15)=0 -> mínimo 2


def test_umbral_50_porciento():
    ok, motivo, _ = job.debe_actualizar(3, 10)
    assert ok and motivo == "Cambio > 50%"
    ok, _, _ = job.debe_actualizar(9, 10)
    assert not ok
    ok, motivo, _ = job.debe_actualizar(5, 0)
    assert ok and motivo == "Reabastecimiento"
    ok, motivo, _ = job.debe_actualizar(0, 4)
    assert ok and motivo == "Agotado"


def test_reglas_personalizadas_cambian_el_calculo():
    reglas = {"pct_stock": 20, "pct_tap": 10, "minimo_publicar": 5}
    assert job.calcular_nuevo_stock("ABC", "buy_it_now", 100, 1, reglas) == (20, 100)
    assert job.calcular_nuevo_stock("TAPETE1", "1", 100, 1, reglas) == (10, 100)
    assert job.calcular_nuevo_stock("ABC", "buy_it_now", 3, 1, reglas) == (5, 3)   # % da 0 -> mínimo propio


def test_minimo_cero_no_fuerza_publicacion():
    assert job.calcular_nuevo_stock("ABC", "buy_it_now", 3, 1, {"minimo_publicar": 0}) == (0, 3)


def test_calculo_entero_sin_errores_de_coma_flotante():
    # 0.15 * 20 en float da 3.0000000000000004; con enteros es exacto.
    assert job.calcular_nuevo_stock("ABC", "buy_it_now", 20, 1)[0] == 3
    assert job.calcular_nuevo_stock("ABC", "buy_it_now", 100, 1, {"pct_stock": 29})[0] == 29


def test_umbral_personalizado():
    ok, motivo, _ = job.debe_actualizar(7, 10, 20)       # cambio 30 % > 20 %
    assert ok and motivo == "Cambio > 20%"
    ok, _, _ = job.debe_actualizar(8, 10, 20)             # exactamente 20 %: no supera
    assert not ok
    ok, _, _ = job.debe_actualizar(3, 10, 100)
    assert not ok                                         # con 100 % solo reabastece o agota
    ok, motivo, _ = job.debe_actualizar(0, 4, 100)
    assert ok and motivo == "Agotado"


def test_decidir_usa_las_reglas_inyectadas():
    db = {"MLM1": {"sku": "ABC", "stock_bodega": 100}}
    det = [{"id": "MLM1", "title": "P", "available_quantity": 0, "variations": [], "buying_mode": ""}]
    ups, _ = job.decidir_actualizaciones(det, db, reglas={"pct_stock": 30})
    assert ups[0]["nuevo"] == 30


@pytest.mark.parametrize("valor", [1, 15, 100, "8", " 50 ", 20.0])
def test_porcentaje_valido(valor):
    assert job.validar_porcentaje(valor) == int(float(str(valor).strip()))


@pytest.mark.parametrize("valor", [0, 101, -5, 12.5, "x", "", None, True, "1e1"])
def test_porcentaje_invalido(valor):
    with pytest.raises(ValueError):
        job.validar_porcentaje(valor)


def test_validar_reglas_solo_valida_las_presentes():
    assert job.validar_reglas({"pct_stock": 20, "pct_tap": None}) == {"pct_stock": 20}
    assert job.validar_reglas({}) == {}
    with pytest.raises(ValueError):
        job.validar_reglas({"minimo_publicar": 101})


def test_resumen_incluye_las_reglas_si_se_pasan():
    texto = "\n".join(job.build_resumen([], {}, [], {"pct_stock": 20}))
    assert "20 % del stock" in texto and "cambio > 50 %" in texto
    assert "Reglas" not in "\n".join(job.build_resumen([], {}, []))


def test_variante_color_unica():
    variantes = [
        {"id": "V1", "available_quantity": 5,
         "attribute_combinations": [{"name": "Color", "value_name": "Rojo"}]},
        {"id": "V2", "available_quantity": 7,
         "attribute_combinations": [{"name": "Color", "value_name": "Azul"}]},
    ]
    var = job.encontrar_variante_color(variantes, "GUANTE ROJ")
    assert var and var["id"] == "V1"


def test_variante_ambigua_no_match():
    variantes = [
        {"id": "V1", "available_quantity": 5,
         "attribute_combinations": [{"name": "Color", "value_name": "Rojo"}]},
        {"id": "V2", "available_quantity": 7,
         "attribute_combinations": [{"name": "Color", "value_name": "Rojo oscuro"}]},
    ]
    assert job.encontrar_variante_color(variantes, "GUANTE ROJ") is None


def test_excepcion_pur_violeta():
    variantes = [{"id": "V9", "available_quantity": 2,
                  "attribute_combinations": [{"name": "Color", "value_name": "Violeta"}]}]
    var = job.encontrar_variante_color(variantes, "FUNDA PUR")
    assert var and var["id"] == "V9"


def test_decidir_respeta_ignorar_y_sin_match():
    dets = [{"id": "MLM2505625865", "title": "X", "available_quantity": 1, "variations": [], "buying_mode": ""},
            {"id": "MLM1", "title": "Prod", "available_quantity": 0, "variations": [], "buying_mode": "",
             }]
    db = {"MLM1": {"sku": "ABC", "stock_bodega": 100}}
    ups, sin = job.decidir_actualizaciones(dets, db, ignorar={"MLM2505625865"})
    assert [u["item_id"] for u in ups] == ["MLM1"]
    assert ups[0]["nuevo"] == 15
    dets2 = [{"id": "MLM2", "title": "Y", "available_quantity": 1, "variations": [], "buying_mode": ""}]
    ups2, sin2 = job.decidir_actualizaciones(dets2, {})
    assert ups2 == [] and sin2[0]["motivo"] == "sin registro en DB"


def test_resumen_compacto():
    chunks = job.build_resumen(
        [{"item_id": "MLM1", "sku": "ABC", "titulo": "Producto largo de prueba para recorte",
          "anterior": 1, "nuevo": 15, "motivo": "Cambio > 50%"}],
        {}, [{"item_id": "MLM9", "sku_db": "ZZZ", "motivo": "sin registro en DB"}])
    texto = "\n".join(chunks)
    assert "<code>MLM1</code>" in texto and "1→15" in texto
    assert "<code>MLM9</code>" in texto
