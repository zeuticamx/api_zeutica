"""Normalización de códigos externos antes de interpretar paquetes y logística."""
import re

SUFIJO_MELI = "ML"
SUFIJO_AMAZON = "FBA"


def quitar_sufijo(codigo: str, sufijo: str) -> str:
    codigo = (codigo or "").strip()
    if sufijo and codigo.upper().endswith(sufijo.upper()):
        return codigo[:-len(sufijo)].strip() or codigo
    return codigo


def codigo_venta(codigo: str, sufijo: str, costos: dict) -> str:
    """Quita una sola marca de canal, al final o antes de _N y/o FULL."""
    codigo = (codigo or "").strip()
    if codigo in costos:
        return codigo
    limpio = quitar_sufijo(codigo, sufijo)
    if limpio != codigo:
        return limpio

    base = codigo
    if sufijo == SUFIJO_MELI and base.endswith("FULL"):
        base = base[:-4]
    base = re.sub(r"_[0-9]+$", "", base)
    if base == codigo or base in costos:
        return codigo
    return quitar_sufijo(base, sufijo) + codigo[len(base):]
