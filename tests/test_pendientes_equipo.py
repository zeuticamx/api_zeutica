# Lógica pura de visibilidad de pendientes entre compañeros (servicios/pendientes_equipo_logica.py).
import pytest

from servicios import pendientes_equipo_logica as E
from servicios import pendientes_tiempo_logica as T


@pytest.mark.parametrize("nivel,gerencia,esperado", [
    ("ventas", False, True),
    (" Ventas ", False, True),
    ("VENTAS", False, True),
    ("developer", False, False),
    ("ventas", True, False),        # gerencia (por entorno) gana sobre el nivel guardado
    ("gerencia", False, False),
    ("", False, False),             # falla cerrado: sin nivel no se ve
    (None, False, False),           # cuenta inexistente
    ("algo-raro", False, False),
])
def test_visible_para_equipo(nivel, gerencia, esperado):
    assert E.visible_para_equipo(nivel, gerencia) is esperado


def test_cuentas_visibles_quita_la_propia_gerencia_y_developer_y_ordena():
    cuentas = [("Carla", "ventas"), ("ana", "ventas"), ("beto", "ventas"), ("dev", "developer"),
               ("gerencia", "ventas"), ("zeta", None), ("", "ventas")]
    es_ger = lambda n: n.lower() == "gerencia"
    assert E.cuentas_visibles(cuentas, "ANA", es_ger) == ["beto", "Carla"]


def test_los_visores_del_cronometro_son_los_del_panel():
    # Espejo de USUARIOS_VISORES en panel_gerencia/src/pendientes-tiempo.js.
    assert T.USUARIOS_VISORES == ("cecilia", "fparra")
    assert T.es_visor(" Cecilia ") and T.es_visor("fparra") and not T.es_visor("ventas")
