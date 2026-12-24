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


def formato_folio(n: int, prefijo: str = "OV-") -> str:
    """Prefijo más el número con cuatro dígitos como mínimo y sin tope (R1).
    `OV-` es el formato histórico (backfill); `OV-M-` es el de las órdenes sin cotización."""
    return f"{prefijo}{int(n):04d}"


PREFIJO_SIN_COTIZACION = "OV-M-"


def folio_desde_cotizacion(codigo) -> Optional[str]:
    """`ZTC-422` -> `OV-422`: la orden hereda el número de su cotización, tal cual (con sus ceros:
    `ZTC-007` -> `OV-007`). Devuelve None si el código no tiene la forma `ZTC-<dígitos>`."""
    m = re.fullmatch(r"ZTC-(\d+)", str(codigo or "").strip().upper())
    return f"OV-{m.group(1)}" if m else None


def elegir_folio_heredado(base: str, ocupados: Iterable[str]) -> str:
    """`base` si está libre; si no, `base-2`, `base-3`… (otra venta sobre la misma cotización)."""
    usados = {str(o).strip().upper() for o in (ocupados or [])}
    if base not in usados:
        return base
    n = 2
    while f"{base}-{n}" in usados:
        n += 1
    return f"{base}-{n}"


def numero_folio(folio) -> Optional[int]:
    m = re.fullmatch(r"OV-(?:M-)?(\d+)(?:-\d+)?", str(folio or "").strip().upper())
    return int(m.group(1)) if m else None


def sufijo_folio(folio) -> int:
    """Sufijo de repetición de un folio heredado: `OV-422` = 1, `OV-422-3` = 3."""
    m = re.fullmatch(r"OV-\d+-(\d+)", str(folio or "").strip().upper())
    return int(m.group(1)) if m else 1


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


# ---------- Cancelación de la venta (solo gerencia) ----------
# La orden no tiene estado propio: se deriva de ventasRegistro.estatus. Cancelar la venta pone
# todas sus partidas en 'cancelada' (la orden deja de ser activa) y repone stock. Es definitiva.

MOTIVO_CANCELACION_MAX = 500


def normalizar_motivo(motivo) -> Optional[str]:
    """Trim; vacío = None. Lanza ValueError (→ 422) si pasa del tope."""
    t = str(motivo).strip() if motivo is not None else ""
    if not t:
        return None
    if len(t) > MOTIVO_CANCELACION_MAX:
        raise ValueError(f"El motivo admite máximo {MOTIVO_CANCELACION_MAX} caracteres")
    return t


def tiene_factura(partidas: Iterable[dict]) -> bool:
    """True si alguna partida ya está facturada o trae folio de factura (la cancelación se bloquea)."""
    for p in partidas or []:
        if p.get("facturada") or str(p.get("factura") or "").strip():
            return True
    return False


def motivo_no_cancelable(estado, facturada, tiene_abonos) -> Optional[str]:
    """Texto del 409 si la venta no se puede cancelar; None si sí se puede."""
    if estado != "activa":
        return "La orden ya está cancelada"
    if facturada:
        return "La venta tiene factura relacionada; quítala antes de cancelar"
    if tiene_abonos:
        return "La venta tiene abonos registrados; resuélvelos antes de cancelar"
    return None


def piezas_por_sku(partidas: Iterable[dict]) -> list:
    """Suma las cantidades de las partidas activas por SKU, ordenadas por SKU (mismo orden que las
    ventas, para no provocar deadlocks). Solo incluye cantidades positivas."""
    totales = {}
    for p in partidas or []:
        if str(p.get("estatus") or "").strip().lower() != "activa":
            continue
        sku = str(p.get("sku") or "").strip()
        if not sku:
            continue
        cantidad = int(p.get("cantidad") or 0)
        if cantidad > 0:
            totales[sku] = totales.get(sku, 0) + cantidad
    return [{"sku": sku, "cantidad": totales[sku]} for sku in sorted(totales)]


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


def por_despachar(guias: Iterable[dict], mostrador, estado: str, despachado=False) -> bool:
    return estado == "activa" and not guias_activas(guias) and not mostrador and not despachado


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


# ---------- Relación de factura desde la orden ----------
# La orden de venta es el único lugar donde se captura la factura. Escribe en las partidas de la venta
# (`ventasRegistro.facturada/factura`) y, si la orden es la principal de una cotización no cancelada,
# también en `cotizaciones.relacion_factura/metodo_pago/fecha_pago` (solo lectura en Cotizaciones).

FACTURA_MAX = 100
METODO_PAGO_MAX = 100


def _texto_o_none(v) -> Optional[str]:
    t = str(v).strip() if v is not None else ""
    return t or None


def validar_factura(factura, metodo_pago=None, fecha_pago=None) -> tuple:
    """Devuelve (factura, método, fecha 'AAAA-MM-DD') normalizados o lanza ValueError (→ 422).
    Sin factura (vacía o null) se quita la relación y método y fecha se descartan."""
    f = _texto_o_none(factura)
    if f is None:
        return None, None, None
    if len(f) > FACTURA_MAX:
        raise ValueError(f"La factura admite máximo {FACTURA_MAX} caracteres")
    m = _texto_o_none(metodo_pago)
    if m is not None and len(m) > METODO_PAGO_MAX:
        raise ValueError(f"El método de pago admite máximo {METODO_PAGO_MAX} caracteres")
    d = _texto_o_none(fecha_pago)
    if d is not None:
        try:
            d = date.fromisoformat(d[:10]).isoformat()
        except ValueError:
            raise ValueError("La fecha de pago debe tener el formato AAAA-MM-DD")
    return f, m, d


def plan_factura(partidas, factura, metodo, fecha, cot, es_principal, factura_enviada) -> Optional[dict]:
    """None si no cambia nada (idempotente: partidas y, si aplica, cotización ya coinciden).
    `cot` = fila de la cotización citada (o None); `es_principal` = esta orden es la principal de su folio."""
    partidas = list(partidas or [])
    homogenea = all(
        (_texto_o_none(p.get("factura")) == factura) and (bool(p.get("facturada")) == bool(factura))
        for p in partidas
    )
    toca_cot = bool(cot) and not cot.get("cancelada") and bool(es_principal)
    cot_igual = True
    if toca_cot:
        cot_igual = (
            _texto_o_none(cot.get("relacion_factura")) == factura
            and _texto_o_none(cot.get("metodo_pago")) == metodo
            and (_fecha_iso(cot.get("fecha_pago")) or "")[:10] == (fecha or "")
        )
    if homogenea and cot_igual:
        return None
    return {
        "factura": factura,
        "metodo_pago": metodo,
        "fecha_pago": fecha,
        "toca_cotizacion": toca_cot,
        "bajar_enviada": bool(factura_enviada) and factura is None,
    }


# ---------- Seguimiento manual del envío ----------
# Etiqueta que captura el equipo; NO altera los filtros automáticos (por despachar / en tránsito),
# que siguen saliendo de las guías de Skydropx y de la marca de mostrador. NULL = sin captura (se muestra «Sin envío»).

SEGUIMIENTOS_ENVIO = ("SIN_ENVIO", "POR_DESPACHAR", "EN_TRANSITO", "ENTREGADO", "OTROS")
SEGUIMIENTO_OTROS_MAX = 255

_TEXTO_SEGUIMIENTO = {
    "SIN_ENVIO": "Sin envío",
    "POR_DESPACHAR": "Por despachar",
    "EN_TRANSITO": "En tránsito",
    "ENTREGADO": "Entregado",
    "OTROS": "Otros",
}


def validar_seguimiento_envio(valor, detalle=None):
    """Devuelve (valor normalizado, detalle) o lanza ValueError (→ 422). El valor va en mayúsculas;
    OTROS exige detalle (máx. 255) y con cualquier otro valor el detalle se descarta."""
    v = str(valor).strip().upper().replace(" ", "_") if isinstance(valor, str) else ""
    if v not in SEGUIMIENTOS_ENVIO:
        raise ValueError("Seguimiento de envío inválido; usa " + ", ".join(SEGUIMIENTOS_ENVIO))
    if v != "OTROS":
        return v, None
    d = str(detalle).strip() if detalle is not None else ""
    if not d:
        raise ValueError("«Otros» requiere el detalle del seguimiento")
    if len(d) > SEGUIMIENTO_OTROS_MAX:
        raise ValueError(f"El detalle no puede pasar de {SEGUIMIENTO_OTROS_MAX} caracteres")
    return v, d


def plan_seguimiento_envio(actual, actual_detalle, valor, detalle, usuario, ahora: datetime) -> Optional[dict]:
    """None si no cambia nada (idempotente); si no, lo que se guarda (quién y cuándo)."""
    if (actual or None) == valor and (actual_detalle or None) == detalle:
        return None
    return {"valor": valor, "detalle": detalle, "por": usuario, "fecha": ahora}


def seguimiento_envio_de(o: dict) -> dict:
    valor = o.get("seguimiento_envio") or None
    detalle = o.get("seguimiento_envio_detalle") if valor == "OTROS" else None
    return {
        "valor": valor,
        "texto": _TEXTO_SEGUIMIENTO.get(valor, "Sin envío") if valor else "Sin envío",
        "detalle": detalle,
        "por": o.get("seguimiento_envio_por") if valor else None,
        "fecha": _fecha_iso(o.get("seguimiento_envio_fecha")) if valor else None,
        "version": int(o.get("seguimiento_envio_version") or 1),
    }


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


def armar_orden(o: dict, partidas, abonos, guias, cot: Optional[dict], detalle: bool = False,
                cancelacion: Optional[dict] = None) -> dict:
    """Arma la orden con el esquema de R17 (y R20 si `detalle`). Dato sin valor = None, nunca 0.
    `o` = fila de ordenes_venta; `partidas` = filas de la venta; `abonos` = montos > 0 de ESA venta;
    `guias` = todas las guías del folio de cotización (activas y canceladas); `cot` = fila de cotización;
    `cancelacion` = fila de ventas_cancelaciones (o None)."""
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
    despachado = bool(o.get("despachado"))
    envio["despachado"] = despachado
    envio["despachado_por"] = o.get("despachado_por") if despachado else None
    envio["despachado_fecha"] = _fecha_iso(o.get("despachado_fecha")) if despachado else None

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
        "seguimiento_envio": seguimiento_envio_de(o),
        "flete_cotizado": _num(o.get("flete_cotizado")),
        "cancelacion": None if not cancelacion else {
            "por": cancelacion.get("usuario"),
            "fecha": _fecha_iso(cancelacion.get("fecha")),
            "motivo": cancelacion.get("motivo") or None,
        },
    }
    if detalle:
        resultado["factura"]["folios_distintos"] = fac["folios_distintos"]
        resultado["factura_cotizacion"] = None if not cot or not str(cot.get("relacion_factura") or "").strip() else {
            "relacion_factura": cot.get("relacion_factura"),
            "metodo_pago": cot.get("metodo_pago"),
            "fecha_pago": _fecha_iso(cot.get("fecha_pago")),
        }
        # Para Firma y Complemento de pago en la orden (el complemento se mide contra el total de la cotización).
        resultado["cotizacion_datos"] = None if not cot else {
            "total": _num(cot.get("total")),
            "firmada": bool(cot.get("firmada")),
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
    """La activa más reciente; si no hay activas, la más reciente. «Más reciente» = mayor `id` si las
    filas lo traen (los folios heredados de la cotización ya no crecen con el tiempo) y, si no,
    mayor número de folio y luego mayor sufijo (`OV-422-2` > `OV-422`)."""
    ordenes = list(ordenes or [])
    if not ordenes:
        return None

    def clave(o):
        n = numero_folio(o.get("folio"))
        ident = o.get("id")
        return (ident if isinstance(ident, int) else -1,
                n if n is not None else -1, sufijo_folio(o.get("folio")))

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
