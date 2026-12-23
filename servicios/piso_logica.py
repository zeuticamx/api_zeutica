# Lógica pura de las tarjetas «Piso FULL» y «Piso FBA» (sin SQL, testeable).
# Los traspasos a Mercado Libre FULL y a Amazon FBA descuentan de esas tarjetas. A diferencia
# de los anaqueles (cajas), su cantidad va en PIEZAS (×1), igual que Oficina.
# ESPEJO de tipoPiso() en panel_gerencia/src/ubicaciones-logica.js.
import re
import unicodedata

NOMBRES_PISO = {"full": "Piso FULL", "fba": "Piso FBA"}
# Traspaso (almacen de stock_actual) -> tarjeta de la que sale.
PISO_POR_ALMACEN = {"BAJA": "full", "FBA": "fba"}

# Sobre el texto ya sin acentos, espacios ni signos. Tolera p1so / pis0 / fu11.
_PATRON_PISO = re.compile(r"^p[i1l]s[o0](fu[l1i]{2}|fba)$")


def tipo_piso(warehouse_id) -> str | None:
    """'full', 'fba' o None. Reconoce «Piso FULL», «piso full», «pisofull», «PISOfba»…"""
    texto = unicodedata.normalize("NFKD", str(warehouse_id or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
    encontrado = _PATRON_PISO.match(re.sub(r"[^a-z0-9]", "", texto))
    if not encontrado:
        return None
    return "fba" if encontrado.group(1) == "fba" else "full"


def planear_descuento(tarjetas, tipo: str, piezas: int) -> dict:
    """De las tarjetas de un SKU, cuánto sacar de cada tarjeta Piso del `tipo`.

    Con varias variantes se suman y se descuenta primero la más antigua (menor id). Las que están
    en 0 o negativo no aportan. Devuelve {"existe", "disponible", "cortes": [{id, warehouse_id,
    piezas, nueva}]}; `cortes` queda vacío si no alcanza (nunca un descuento parcial)."""
    propias = sorted((t for t in tarjetas if tipo_piso(t.get("warehouse_id")) == tipo), key=lambda t: t["id"])
    disponible = sum(max(int(t.get("cantidad") or 0), 0) for t in propias)
    cortes, faltan = [], piezas
    if disponible >= piezas:
        for t in propias:
            toma = min(max(int(t.get("cantidad") or 0), 0), faltan)
            if toma:
                cortes.append({"id": t["id"], "warehouse_id": t["warehouse_id"], "piezas": toma,
                               "nueva": int(t["cantidad"]) - toma})
                faltan -= toma
    return {"existe": bool(propias), "disponible": disponible, "cortes": cortes}


def mensaje_sin_piso(sku: str, tipo: str, plan: dict, piezas: int) -> str:
    """Por qué no se puede hacer el traspaso."""
    nombre = NOMBRES_PISO[tipo]
    if not plan["existe"]:
        causa = f"no tiene tarjeta «{nombre}» en Ubicaciones"
    else:
        causa = (f"la tarjeta «{nombre}» tiene {plan['disponible']} piezas y el traspaso es de {piezas} "
                 f"(faltan {piezas - plan['disponible']})")
    return (f"Error en SKU {sku}: {causa}. Registra o pasa las piezas a «{nombre}» en Ubicaciones "
            f"antes de hacer el traspaso.")
