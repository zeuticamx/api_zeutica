import pytest

from routers.productos import multiplo_ubicacion
from servicios import piso_logica as piso
from servicios import ubicacion_piso


@pytest.mark.parametrize("nombre,tipo", [
    ("Piso FULL", "full"), ("piso full", "full"), ("pisofull", "full"), (" PISO-Full ", "full"),
    ("P1so FU11", "full"), ("PISOfba", "fba"), ("Piso FBA", "fba"), ("piso_fba", "fba"),
    ("Piso", None), ("FULL", None), ("Piso FULL 2", None), ("Oficina", None), ("A1-03", None), (None, None),
])
def test_tipo_piso(nombre, tipo):
    assert piso.tipo_piso(nombre) == tipo


def test_las_tarjetas_de_piso_cuentan_piezas():
    assert multiplo_ubicacion("GEL", "Piso FULL") == 1 and multiplo_ubicacion("GEL", "pisofba") == 1
    assert multiplo_ubicacion("GEL", "A1") == 10


def test_varias_variantes_se_suman_y_sale_primero_la_mas_antigua():
    tarjetas = [{"id": 9, "warehouse_id": "pisofull", "cantidad": 5},
                {"id": 2, "warehouse_id": "Piso FULL", "cantidad": 3},
                {"id": 3, "warehouse_id": "Piso FULL", "cantidad": -4}]
    plan = piso.planear_descuento(tarjetas, "full", 7)
    assert plan["disponible"] == 8
    assert [(c["id"], c["piezas"], c["nueva"]) for c in plan["cortes"]] == [(2, 3, 0), (9, 4, 1)]
    assert piso.planear_descuento(tarjetas, "full", 9)["cortes"] == []


class Cursor:
    def __init__(self, rastro, tarjetas):
        self.rastro, self.tarjetas, self.escrituras, self._r = rastro, tarjetas, [], []

    def execute(self, q, params=None):
        q = " ".join(q.split())
        if "FROM traspasos_piso" in q:
            self._r = self.rastro
        elif q.startswith("SELECT id, warehouse_id"):
            self._r = self.tarjetas
        else:
            self.escrituras.append((q.split()[0], params))

    def fetchall(self):
        return self._r


RASTRO = [{"ubicacion_id": 2, "warehouse_id": "Piso FULL", "sku": "A", "piezas": 5}]


def test_reponer_regresa_a_la_tarjeta_original():
    cur = Cursor(RASTRO, [{"id": 1, "warehouse_id": "pisofull", "cantidad": 1},
                          {"id": 2, "warehouse_id": "Piso FULL", "cantidad": 0}])
    assert ubicacion_piso.reponer(cur, 7) == [{"warehouse_id": "Piso FULL", "piezas": 5}]
    assert cur.escrituras == [("UPDATE", (5, 2))]


def test_reponer_crea_la_tarjeta_si_ya_no_hay():
    cur = Cursor(RASTRO, [{"id": 8, "warehouse_id": "Piso FBA", "cantidad": 1}])
    ubicacion_piso.reponer(cur, 7)
    assert cur.escrituras == [("INSERT", ("A", "Piso FULL", 5))]


def test_reponer_traspaso_anterior_no_toca_tarjetas():
    cur = Cursor([], [])
    assert ubicacion_piso.reponer(cur, 7) == [] and cur.escrituras == []
