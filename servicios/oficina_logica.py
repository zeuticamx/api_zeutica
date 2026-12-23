# Lógica pura de la tarjeta «Oficina» de ubicaciones (sin SQL, testeable).
# Las ventas descuentan de esa tarjeta; aquí vive el reconocimiento tolerante del nombre
# de la celda (Oficina, 0ficina, OFICINA, «oficina »…), la elección de la tarjeta cuando hay
# varias variantes y los textos del aviso de stock negativo.
import re
import unicodedata

NOMBRE_OFICINA = "Oficina"  # nombre con el que se crea la tarjeta cuando falta

# Confusiones típicas de captura: cero por «o», uno/ele por «i», cuatro por «a».
_CONFUSIONES = str.maketrans({"0": "o", "1": "i", "l": "i", "4": "a"})
# Sobre el texto normalizado: tolera una «i» faltante (ofcina, oficna), «s»/«z» por «c»
# (ofisina, ofizina) y letras repetidas (officina). ESPEJO de esOficina() en el panel.
_PATRON_OFICINA = re.compile(r"^o+f+i*[csz]+i*n+a+$")
MAX_SKUS_EN_AVISO = 15


def normalizar_celda(warehouse_id) -> str:
    """Minúsculas, sin acentos, sin espacios ni signos y con las confusiones corregidas."""
    texto = unicodedata.normalize("NFKD", str(warehouse_id or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
    texto = re.sub(r"[^a-z0-9]", "", texto)
    return texto.translate(_CONFUSIONES)


def es_oficina(warehouse_id) -> bool:
    """True para Oficina y sus variantes (0ficina, ' oficina ', Of1cina, ofcina, ofisina…)."""
    return _PATRON_OFICINA.match(normalizar_celda(warehouse_id)) is not None


def elegir_tarjeta_oficina(tarjetas):
    """De las tarjetas de un SKU, la Oficina de menor id (con varias variantes gana la más antigua).

    Cada tarjeta es un dict con `id` y `warehouse_id`. None si ninguna es Oficina."""
    candidatas = [t for t in tarjetas if es_oficina(t.get("warehouse_id"))]
    if not candidatas:
        return None
    return min(candidatas, key=lambda t: t["id"])


def cruza_a_negativo(anterior, nuevo) -> bool:
    """Solo el cruce de >= 0 a < 0 genera aviso (no cada venta sobre una tarjeta ya negativa)."""
    return (anterior or 0) >= 0 and (nuevo or 0) < 0


def mensaje_negativos(items) -> str:
    """«{N} tarjeta(s) de Oficina con stock negativo: SKU (−2)… Favor de verificar.»

    `items`: lista de dicts con `sku` y `cantidad` (la cantidad ya negativa)."""
    n = len(items)
    visibles = [f"{i['sku']} ({int(i['cantidad'])})" for i in items[:MAX_SKUS_EN_AVISO]]
    resto = n - len(visibles)
    detalle = ", ".join(visibles) + (f" y {resto} más" if resto > 0 else "")
    sujeto = "1 tarjeta de Oficina cuenta" if n == 1 else f"{n} tarjetas de Oficina cuentan"
    return f"{sujeto} con stock negativo: {detalle}. Favor de verificar."
