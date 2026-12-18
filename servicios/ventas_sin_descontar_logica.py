"""Lógica pura de las ventas de marketplace que no pudieron descontar inventario.

El caso principal es un SKU de MeLi/Amazon que no existe en `productos`: la venta se
registra, pero el descuento no se aplica. Estas funciones no tocan SQL ni red.
"""
import re

ORIGEN_MELI = "MERCADOLIBRE"
ORIGEN_AMAZON = "amazon"
ORIGENES = (ORIGEN_MELI, ORIGEN_AMAZON)

ETIQUETA_ORIGEN = {
    ORIGEN_MELI: "Mercado Libre",
    ORIGEN_AMAZON: "Amazon",
}

ESTADO_PENDIENTE = "pendiente"
ESTADO_APLICADA = "aplicada"
ESTADO_CANCELADA = "cancelada"


def clave_equivalencia(codigo) -> str:
    """Llave para buscar equivalencias sin depender de espacios ni mayúsculas."""
    return str(codigo or "").strip().upper()


def origen_valido(origen) -> bool:
    return str(origen or "") in ORIGENES


def etiqueta_origen(origen) -> str:
    return ETIQUETA_ORIGEN.get(str(origen or ""), str(origen or ""))


def multiplicador_desde_codigo(origen, codigo) -> int:
    """Sugerencia de piezas por unidad según el patrón del código (solo para mostrar).

    El job ya calcula el multiplicador real; esto sirve para el barrido histórico.
    """
    texto = str(codigo or "").strip()
    if not texto:
        return 1
    if origen == ORIGEN_MELI:
        sin_full = texto
        if sin_full.upper().endswith("FULL"):
            sin_full = sin_full[:-4]
        if sin_full == "500_ESCFANBLA" or sin_full.startswith("500_ESCFANBLA_") \
                or sin_full.upper().startswith("500_ESCFANBLA"):
            return 5
    m = re.search(r"_([0-9]+)$", texto)
    if m:
        try:
            n = int(m.group(1))
            return n if n > 0 else 1
        except ValueError:
            return 1
    return 1


def validar_multiplicador(valor) -> int:
    try:
        n = int(valor)
    except (TypeError, ValueError):
        raise ValueError("El multiplicador debe ser un número entero")
    if n < 1 or n > 10000:
        raise ValueError("El multiplicador debe estar entre 1 y 10000")
    return n


def _fecha_texto(valor) -> str:
    if valor is None:
        return ""
    if hasattr(valor, "strftime"):
        return valor.strftime("%Y-%m-%d")
    return str(valor)[:10]


def armar_grupos(filas: list) -> dict:
    """Agrupa incidencias pendientes por (origen, codigo_origen) para el modal.

    `filas` usa los nombres de columnas de ventas_sin_sku_incidencias. Devuelve
    los grupos ordenados por piezas y los totales para el contador.
    """
    grupos: dict = {}
    for f in filas or []:
        origen = str(f.get("origen") or "")
        codigo = str(f.get("codigo_origen") or "")
        clave = (origen, codigo)
        inc = {
            "id": f.get("id"),
            "id_venta": str(f.get("id_venta") or ""),
            "producto": f.get("producto") or "",
            "unidades": int(f.get("unidades") or 0),
            "multiplicador": int(f.get("multiplicador") or 1),
            "piezas": int(f.get("piezas") or 0),
            "fecha_venta": _fecha_texto(f.get("fecha_venta")),
            "historica": bool(int(f.get("historica") or 0)),
            "sku_venta": f.get("sku_venta") or codigo,
        }
        if clave not in grupos:
            grupos[clave] = {
                "origen": origen,
                "origen_label": etiqueta_origen(origen),
                "codigo_origen": codigo,
                "titulo": inc["producto"],
                "incidencias": 0,
                "piezas": 0,
                "multiplicador": inc["multiplicador"],
                "primera_fecha": inc["fecha_venta"],
                "ultima_fecha": inc["fecha_venta"],
                "historica": inc["historica"],
                "ejemplos": [],
                "ids": [],
                "_titulos": {},
                "_mult_real": not inc["historica"],
            }
        g = grupos[clave]
        g["incidencias"] += 1
        g["piezas"] += inc["piezas"]
        g["ids"].append(inc["id"])
        if inc["producto"]:
            g["_titulos"][inc["producto"]] = g["_titulos"].get(inc["producto"], 0) + 1
        if inc["fecha_venta"]:
            if not g["primera_fecha"] or inc["fecha_venta"] < g["primera_fecha"]:
                g["primera_fecha"] = inc["fecha_venta"]
            if not g["ultima_fecha"] or inc["fecha_venta"] > g["ultima_fecha"]:
                g["ultima_fecha"] = inc["fecha_venta"]
        g["historica"] = g["historica"] or inc["historica"]
        if not inc["historica"] and not g["_mult_real"]:
            g["multiplicador"] = inc["multiplicador"]
            g["_mult_real"] = True
        if len(g["ejemplos"]) < 5:
            g["ejemplos"].append(inc)
        else:
            # se conservan los ejemplos más recientes para que el modal sea útil
            if inc["fecha_venta"] > g["ejemplos"][-1]["fecha_venta"]:
                g["ejemplos"][-1] = inc

    salida = []
    for g in grupos.values():
        titulos = g.pop("_titulos")
        mult_real = g.pop("_mult_real", False)
        if not mult_real:
            g["multiplicador"] = multiplicador_desde_codigo(g["origen"], g["codigo_origen"])
        if titulos:
            g["titulo"] = max(titulos.items(), key=lambda kv: kv[1])[0]
        g["ejemplos"] = sorted(g["ejemplos"], key=lambda x: (x["fecha_venta"], x["id_venta"]), reverse=True)
        salida.append(g)
    salida.sort(key=lambda g: (-g["piezas"], g["origen"], g["codigo_origen"]))
    return {
        "total_grupos": len(salida),
        "total_incidencias": sum(g["incidencias"] for g in salida),
        "total_piezas": sum(g["piezas"] for g in salida),
        "grupos": salida,
    }


def texto_grupos_nuevos(origen, codigos: list) -> str:
    etiqueta = etiqueta_origen(origen)
    lista = ", ".join(str(c) if str(c).strip() else "(sin código externo)"
                      for c in (codigos or [])[:8])
    if len(codigos or []) > 8:
        lista += "…"
    return (f"{len(codigos or [])} código(s) de {etiqueta} no tienen SKU en el catálogo: {lista}. "
            "No se descontó inventario; liga cada código a un SKU en Inventario > Ventas sin descontar.")
