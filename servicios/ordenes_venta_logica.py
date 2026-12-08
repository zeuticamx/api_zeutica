# Lógica pura de Órdenes de venta (spec 002): sin SQL y sin reloj.
# Todo lo que depende de «hoy» o «ahora» entra por parámetro.
import re
from datetime import date, datetime
from typing import Any, Iterable, Optional

from servicios.comisiones_calc import _norm, canal_excluido

FILTROS = ("todas", "por_facturar", "por_despachar", "en_transito")
LIMITE_DEFECTO = 50
LIMITE_MAXIMO = 200
BUSQUEDA_MAX = 100

# Estatus de guía (Skydropx) que cuentan como «en tránsito» (R23).
ESTATUS_EN_CAMINO = frozenset({"picked_up", "in_transit", "out_for_delivery"})
ESTATUS_CANCELADOS = frozenset({"canceled", "cancelled"})

_TEXTO_ESTATUS = {
    "created": "Creada",
    "label_created": "Etiqueta creada",
    "generated": "Generada",
    "waiting": "En espera",
    "waiting_pickup": "Esperando recolección",
    "picked_up": "Recolectada",
    "in_transit": "En tránsito",
    "out_for_delivery": "En reparto",
    "delivered": "Entregado",
    "returned": "Devuelta",
    "canceled": "Cancelada",
    "cancelled": "Cancelada",
    "failed": "Fallida",
    "expired": "Expirada",
    "exception": "Incidencia",
}


# ---------- Folios ----------

def normalizar_folio_cotizacion(texto) -> Optional[str]:
    """Trim y mayúsculas; vacío = None (R2, R27, CL21)."""
    if texto is None:
        return None
    t = str(texto).strip().upper()
    return t or None


def formato_folio(n: int) -> str:
    """OV- más el número con cuatro dígitos como mínimo y sin tope (R1)."""
    return f"OV-{int(n):04d}"


def numero_folio(folio) -> Optional[int]:
    m = re.fullmatch(r"OV-(\d+)", str(folio or "").strip().upper())
    return int(m.group(1)) if m else None


# ---------- Venta del portal (R31) ----------

def es_venta_portal(partidas: Iterable[dict]) -> bool:
    """True si NINGUNA partida es de un canal excluido. Una venta mixta se trata como excluida.
    Cada partida trae `plataforma` y `nombreComprador`. Una venta sin partidas no es del portal."""
    partidas = list(partidas or [])
    if not partidas:
        return False
    for pt in partidas:
        plataforma = pt.get("plataforma")
        comprador = pt.get("nombreComprador")
        if canal_excluido(plataforma, comprador):
            return False
        if _norm(plataforma) == "BODEGA":
            return False
        if _norm(comprador) == "USO DE BODEGA":
            return False
    return True


# ---------- Pago (R19) ----------

def _a_numero(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def estado_pago(condicion, saldos: Iterable, abonos: Iterable) -> Optional[str]:
    """Pagado / Pendiente / Parcial, o None (sin dato; nunca Pagado por omisión).
    `condicion` se compara exacta con "CREDITO". `abonos` = montos de los abonos de ESA venta."""
    cond = str(condicion).strip() if condicion is not None else ""
    if not cond:
        return None
    if cond != "CREDITO":
        return "Pagado"
    validos = [s for s in (_a_numero(x) for x in (saldos or [])) if s is not None]
    if not validos:
        return None
    if max(validos) <= 0:
        return "Pagado"
    con_abono = any((m or 0) > 0 for m in (_a_numero(x) for x in (abonos or [])) if m is not None)
    return "Parcial" if con_abono else "Pendiente"


# ---------- Estado de la orden ----------

def estado_orden(estatus_partidas: Iterable) -> str:
    """`activa` si alguna partida está activa; si no (o sin partidas), `cancelada` (R10, R33)."""
    for e in estatus_partidas or []:
        if str(e or "").strip().lower() == "activa":
            return "activa"
    return "cancelada"


# ---------- Envío (R18, R23) ----------

def estatus_texto(estatus) -> Optional[str]:
    if estatus is None or str(estatus).strip() == "":
        return None
    clave = str(estatus).strip().lower()
    return _TEXTO_ESTATUS.get(clave, str(estatus))


def _estatus_min(guia: dict) -> str:
    return str(guia.get("estatus") or "").strip().lower()


def guias_activas(guias: Iterable[dict]) -> list:
    return [g for g in (guias or []) if _estatus_min(g) not in ESTATUS_CANCELADOS]


def ultimo_envio(guias: Iterable[dict]) -> Optional[dict]:
    """Guía activa del mayor numero_envio; entre sus paquetes, la de mayor id."""
    activas = guias_activas(guias)
    if not activas:
        return None
    return max(activas, key=lambda g: (int(g.get("numero_envio") or 0), int(g.get("id") or 0)))


def resumen_envio(guias: Iterable[dict], mostrador: bool) -> dict:
    activas = guias_activas(guias)
    ultimo = ultimo_envio(guias)
    return {
        "activos": len({int(g.get("numero_envio") or 0) for g in activas}),
        "ultimo": None if ultimo is None else {
            "carrier": ultimo.get("carrier"),
            "guia": ultimo.get("tracking_number"),
            "estatus": ultimo.get("estatus"),
            "estatus_texto": estatus_texto(ultimo.get("estatus")),
            "numero_envio": int(ultimo.get("numero_envio") or 0),
        },
        "entregada_mostrador": bool(mostrador),
    }


def en_transito(guias: Iterable[dict]) -> bool:
    return any(_estatus_min(g) in ESTATUS_EN_CAMINO for g in guias_activas(guias))


def por_despachar(guias: Iterable[dict], mostrador, estado: str) -> bool:
    return estado == "activa" and not guias_activas(guias) and not mostrador


def por_facturar(facturable, folio, estado: str) -> bool:
    return estado == "activa" and bool(facturable) and not (str(folio).strip() if folio is not None else "")


# ---------- Factura de la orden (CL18) ----------

def estado_factura_orden(partidas: Iterable[dict]) -> dict:
    """facturable = alguna partida lo es; facturada = todas las facturables lo están
    (si ninguna es facturable, todas las partidas); folio = el de la partida de menor id."""
    partidas = list(partidas or [])
    facturables = [p for p in partidas if p.get("facturable")]
    base = facturables or partidas
    con_folio = sorted(
        (p for p in partidas if str(p.get("factura") or "").strip()),
        key=lambda p: int(p.get("id") or 0),
    )
    folios = {str(p["factura"]).strip() for p in con_folio}
    return {
        "facturable": bool(facturables),
        "facturada": bool(base) and all(bool(p.get("facturada")) for p in base),
        "folio": str(con_folio[0]["factura"]).strip() if con_folio else None,
        "folios_distintos": len(folios) > 1,
    }


# ---------- Marcas de la orden (R21) ----------

def plan_marca(actual, valor: bool, usuario, ahora: datetime) -> Optional[dict]:
    """None si la marca ya tiene ese valor (idempotente, sin cambios). Si no, lo que se guarda:
    al marcar, quién y cuándo (`ahora` entra por parámetro); al quitar, se limpian."""
    if bool(actual) == bool(valor):
        return None
    if valor:
        return {"valor": True, "por": usuario, "fecha": ahora}
    return {"valor": False, "por": None, "fecha": None}


# ---------- Armado de la orden (R17, R20) ----------

def _fecha_iso(v) -> Optional[str]:
    if v is None or v == "":
        return None
    return v.isoformat() if isinstance(v, (date, datetime)) else str(v)


def _num(v) -> Optional[float]:
    return _a_numero(v)


def _monto_partida(p: dict) -> Optional[float]:
    total = _num(p.get("total"))
    if total is not None:
        return total
    cant, precio = _num(p.get("cantidad")), _num(p.get("precio"))
    return None if cant is None or precio is None else cant * precio


def armar_orden(o: dict, partidas, abonos, guias, cot: Optional[dict], detalle: bool = False) -> dict:
    """Arma la orden con el esquema de R17 (y R20 si `detalle`). Dato sin valor = None, nunca 0.
    `o` = fila de ordenes_venta; `partidas` = filas de la venta; `abonos` = montos > 0 de ESA venta;
    `guias` = todas las guías del folio de cotización (activas y canceladas); `cot` = fila de cotización."""
    partidas = sorted(partidas or [], key=lambda p: int(p.get("id") or 0))
    guias = list(guias or [])
    primera = partidas[0] if partidas else {}
    estado = estado_orden(p.get("estatus") for p in partidas)
    fac = estado_factura_orden(partidas)
    montos = [m for m in (_monto_partida(p) for p in partidas) if m is not None]

    condicion = next((str(p["condicion_pago"]).strip() for p in partidas if str(p.get("condicion_pago") or "").strip()), None)
    saldos = [_num(p.get("saldo_pendiente")) for p in partidas]
    saldos_validos = [s for s in saldos if s is not None]
    es_credito = condicion == "CREDITO"

    mostrador = bool(o.get("entregada_mostrador"))
    envio = resumen_envio(guias, mostrador)
    envio["mostrador_por"] = o.get("mostrador_por") if mostrador else None
    envio["mostrador_fecha"] = _fecha_iso(o.get("mostrador_fecha")) if mostrador else None

    codigo = o.get("cotizacion_codigo")
    if not codigo:
        cotizacion = None
    else:
        cotizacion = {
            "codigo": codigo,
            "cancelada": None if cot is None else bool(cot.get("cancelada")),
            "vendida": None if cot is None else bool(cot.get("vendido")),
        }

    enviada = bool(o.get("factura_enviada"))
    resultado = {
        "folio": o.get("folio"),
        "id_ventas": o.get("id_ventas"),
        "fecha": _fecha_iso(primera.get("fecha_registro")) or _fecha_iso(primera.get("fecha")),
        "cliente": (str(primera["nombreComprador"]).strip() or None) if primera.get("nombreComprador") else None,
        "vendedor": primera.get("usuario") or None,
        "total": sum(montos) if montos else None,
        "estado": estado,
        "cotizacion": cotizacion,
        "factura": {
            "facturable": fac["facturable"],
            "facturada": fac["facturada"],
            "folio": fac["folio"],
            "enviada_cliente": enviada,
            "enviada_por": o.get("factura_enviada_por") if enviada else None,
            "enviada_fecha": _fecha_iso(o.get("factura_enviada_fecha")) if enviada else None,
        },
        "pago": {
            "estado": estado_pago(condicion, saldos, abonos),
            "saldo": max(saldos_validos) if es_credito and saldos_validos else None,
            "condicion": condicion,
        },
        "envio": envio,
        "flete_cotizado": _num(o.get("flete_cotizado")),
    }
    if detalle:
        resultado["factura"]["folios_distintos"] = fac["folios_distintos"]
        resultado["factura_cotizacion"] = None if not cot or not str(cot.get("relacion_factura") or "").strip() else {
            "relacion_factura": cot.get("relacion_factura"),
            "metodo_pago": cot.get("metodo_pago"),
            "fecha_pago": _fecha_iso(cot.get("fecha_pago")),
        }
        resultado["partidas"] = [
            {"sku": p.get("sku"), "producto": p.get("producto"), "cantidad": p.get("cantidad"),
             "precio": _num(p.get("precio"))}
            for p in partidas
        ]
        resultado["guias"] = [
            {"carrier": g.get("carrier") or None, "tracking_number": g.get("tracking_number") or None,
             "numero_envio": int(g.get("numero_envio") or 0), "estatus": g.get("estatus"),
             "estatus_texto": estatus_texto(g.get("estatus"))}
            for g in sorted(guias, key=lambda g: (int(g.get("numero_envio") or 0), int(g.get("id") or 0)))
        ]
    return resultado


# ---------- Orden principal ----------

def orden_principal(ordenes: Iterable[dict]) -> Optional[dict]:
    """La activa de mayor folio; si no hay activas, la de mayor folio."""
    ordenes = list(ordenes or [])
    if not ordenes:
        return None

    def clave(o):
        n = numero_folio(o.get("folio"))
        return n if n is not None else -1

    activas = [o for o in ordenes if o.get("estado") == "activa"]
    return max(activas or ordenes, key=clave)


# ---------- Próxima acción (R29) ----------

def _a_fecha(v) -> Optional[date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return datetime.fromisoformat(str(v)).date()
    except ValueError:
        return None


def _a_datetime(v) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return datetime.min


def proxima_accion(interacciones: Iterable[dict], hoy: date) -> Optional[dict]:
    """La más reciente con seguimiento abierto y proxima_fecha. `vencida` si fecha < hoy."""
    candidatas = [
        i for i in (interacciones or [])
        if not i.get("seguimiento_cerrado") and _a_fecha(i.get("proxima_fecha")) is not None
    ]
    if not candidatas:
        return None
    i = max(candidatas, key=lambda x: (_a_datetime(x.get("fecha")), int(x.get("id") or 0)))
    fecha = _a_fecha(i.get("proxima_fecha"))
    return {"proxima_accion": i.get("proxima_accion"), "proxima_fecha": fecha, "vencida": fecha < hoy}


# ---------- Volcado del seguimiento anterior (R36-R38) ----------

def armar_nota_volcado(valor, otros=None) -> Optional[str]:
    v = str(valor).strip() if valor is not None else ""
    if not v:
        return None
    if v.upper() == "OTROS":
        detalle = str(otros).strip() if otros is not None else ""
        return f"Seguimiento previo: OTROS - {detalle}" if detalle else "Seguimiento previo: OTROS"
    return f"Seguimiento previo: {v}"


def plan_volcado(cot: dict) -> str:
    """`ya_marcada` (no se repite), `sin_valor` (se marca 2), `sin_cliente` (queda NULL) o `volcar`."""
    if cot.get("seguimiento_volcado") is not None:
        return "ya_marcada"
    if not str(cot.get("seguimiento") or "").strip():
        return "sin_valor"
    if not cot.get("cliente_id"):
        return "sin_cliente"
    return "volcar"


# ---------- Validación de parámetros (R16) ----------

def validar_filtro(filtro) -> str:
    f = filtro or "todas"
    if f not in FILTROS:
        raise ValueError("filtro inválido: use todas, por_facturar, por_despachar o en_transito")
    return f


def validar_busqueda(q) -> Optional[str]:
    t = str(q).strip() if q is not None else ""
    if not t:
        return None
    if len(t) > BUSQUEDA_MAX:
        raise ValueError(f"La búsqueda admite máximo {BUSQUEDA_MAX} caracteres")
    return t


def validar_paginacion(limite, offset) -> tuple:
    lim = LIMITE_DEFECTO if limite is None else int(limite)
    off = 0 if offset is None else int(offset)
    if lim < 1 or lim > LIMITE_MAXIMO:
        raise ValueError(f"limite debe estar entre 1 y {LIMITE_MAXIMO}")
    if off < 0:
        raise ValueError("offset debe ser 0 o mayor")
    return lim, off


def escapar_like(texto: str) -> str:
    """Escapa \\, % y _ para un LIKE ... ESCAPE '\\\\'."""
    return str(texto).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
