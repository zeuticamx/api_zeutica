"""
Lógica pura de la hoja de inventario físico (PDF con casillas). Sin SQL ni reloj.

Las ubicaciones salen de las tarjetas de stock_ubicacion (solo bodega: FBA y Clean no
tienen ubicación física). `cantidad` va en cajas; las piezas usan el múltiplo que
recibe `armar_hoja` (el mismo del reporte de conteo).
"""
import re

from servicios.oficina_logica import es_oficina

SIN_UBICACION = "Sin ubicación"


def _clave(texto) -> str:
    return str(texto or "").strip().upper()


def orden_natural(texto):
    """A2 antes que A10. Números y letras nunca se comparan entre sí."""
    return [(0, int(p), "") if p.isdigit() else (1, 0, p)
            for p in re.split(r"([0-9]+)", _clave(texto)) if p]


def _numero(valor) -> int:
    return int(valor) if valor is not None else 0


def armar_hoja(productos, tarjetas, multiplo, skus=None, agrupar="sku"):
    """
    productos: [{sku, nombre, stock_bodega, eliminado}] (todo el catálogo)
    tarjetas:  [{sku, warehouse_id, cama, cantidad}]
    multiplo:  función (sku, warehouse_id) -> int
    skus:      None = todo el inventario (incluye tarjetas de SKUs fuera del catálogo)

    Devuelve [{titulo, detalle, sistema, filas}] donde cada fila es
    {sku, nombre, ubicacion, cama, cantidad, multiplo, piezas}; en una fila sin
    ubicación `cantidad`, `multiplo` y `piezas` son None.
    """
    catalogo = {_clave(p["sku"]): p for p in productos}
    pedidos = None if skus is None else {_clave(s) for s in skus}

    def incluido(clave):
        prod = catalogo.get(clave)
        if prod is not None and prod.get("eliminado"):
            return False
        return pedidos is None or clave in pedidos

    por_sku = {c: [] for c in catalogo if incluido(c)}
    for t in tarjetas:
        clave = _clave(t.get("sku"))
        if not incluido(clave):
            continue
        filas = por_sku.setdefault(clave, [])
        ubicacion = str(t.get("warehouse_id") or "").strip()
        cantidad = _numero(t.get("cantidad"))
        # El sistema crea una tarjeta Oficina en 0 por cada SKU: sería una fila vacía por producto.
        if es_oficina(ubicacion) and cantidad == 0:
            continue
        sku = str(t.get("sku") or "").strip()
        factor = multiplo(sku, ubicacion)
        prod = catalogo.get(clave) or {}
        filas.append({
            "sku": sku,
            "nombre": prod.get("nombre") or "",
            "ubicacion": "Oficina" if es_oficina(ubicacion) else (ubicacion or "(sin nombre)"),
            "cama": t.get("cama"),
            "cantidad": cantidad,
            "multiplo": factor,
            "piezas": cantidad * factor,
        })

    for clave, filas in por_sku.items():
        if not filas:
            prod = catalogo.get(clave) or {}
            filas.append({"sku": prod.get("sku") or clave, "nombre": prod.get("nombre") or "",
                          "ubicacion": SIN_UBICACION, "cama": None,
                          "cantidad": None, "multiplo": None, "piezas": None})

    if agrupar == "ubicacion":
        return _por_ubicacion(por_sku)

    bloques = []
    for clave in sorted(por_sku, key=orden_natural):
        prod = catalogo.get(clave) or {}
        filas = sorted(por_sku[clave], key=lambda f: (f["ubicacion"] == SIN_UBICACION, orden_natural(f["ubicacion"])))
        bloques.append({
            "titulo": str(prod.get("sku") or filas[0]["sku"]).strip(),
            "detalle": prod.get("nombre") or "(no está en el catálogo)",
            "sistema": prod.get("stock_bodega"),
            "filas": filas,
        })
    return bloques


def _por_ubicacion(por_sku):
    grupos = {}
    for filas in por_sku.values():
        for f in filas:
            grupo = grupos.setdefault(f["ubicacion"].lower(), {
                "titulo": f["ubicacion"], "detalle": "", "sistema": None, "filas": []})
            grupo["filas"].append(f)
    for grupo in grupos.values():
        grupo["filas"].sort(key=lambda f: orden_natural(f["sku"]))
    # «Sin ubicación» al final: no forma parte del recorrido.
    return sorted(grupos.values(),
                  key=lambda g: (g["titulo"] == SIN_UBICACION, orden_natural(g["titulo"])))
