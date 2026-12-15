"""
Lógica pura del duplicado de cotizaciones (sin SQL ni reloj).

El duplicado NO copia los precios guardados: vuelve a leer `productos` y recotiza cada
línea con la lista de precios que se usó al crear la cotización (A/B/C) y el descuento
que tenía. Aquí solo se arma el plan (líneas nuevas, líneas omitidas y totales); el
router lee la BD, genera el PDF y `cotizacion_service.guardar_cotizacion_db` inserta.
"""
LISTAS = ("precio", "precio_2", "precio_3")   # Precio A, B y C (las de Cotizaciones)
LISTA_POR_DEFECTO = "precio"                    # cotizaciones viejas, sin lista guardada
IVA = 0.16
ENVIO_GRATIS_DESDE = 7000                       # misma regla del panel (subtotal sin IVA)


def r2(valor) -> float:
    """Redondeo a 2 decimales, tolerante a None, Decimal y cadenas."""
    try:
        return round(float(valor or 0) + 0.0, 2)
    except (TypeError, ValueError):
        return 0.0


def clave_sku(sku) -> str:
    """Llave para cruzar cotizacion_items con productos (sin espacios ni mayúsculas)."""
    return str(sku or "").strip().upper()


def lista_de(item) -> str:
    """Lista de precios guardada en la línea; Precio A si falta o no es una de las válidas."""
    lista = str((item or {}).get("lista_precio") or "").strip().lower()
    return lista if lista in LISTAS else LISTA_POR_DEFECTO


def precio_vigente(producto, lista: str):
    """(precio, motivo). `precio` es None cuando no hay precio vigente y `motivo` dice por qué:
    'no existe', 'eliminado' (la línea se omite) o 'sin precio' (se conserva el anterior)."""
    if not producto:
        return None, "no existe"
    if int(producto.get("eliminado") or 0):
        return None, "eliminado"
    precio = r2(producto.get(lista))
    if precio <= 0:
        return None, "sin precio"
    return precio, None


def resumen_original(cot) -> dict:
    """Lo que necesita el panel para comparar el total anterior con el nuevo."""
    return {
        "codigo_cotizacion": cot.get("codigo_cotizacion"),
        "empresa": cot.get("empresa"),
        "subtotal": r2(cot.get("subtotal")),
        "costo_envio": r2(cot.get("costo_envio")),
        "total": r2(cot.get("total")),
        "descuento_porcentaje": r2(cot.get("descuento_porcentaje")),
    }


def plan_duplicado(original, items, productos_por_sku, descuento_porcentaje=None) -> dict:
    """Recotiza las líneas de `original` con los precios vigentes de `productos_por_sku`
    (llaves normalizadas con `clave_sku`) y devuelve:

    - `items`: líneas que se van a la cotización nueva (precio anterior y nuevo, cambio).
    - `omitidas`: líneas que no se pueden cotizar (SKU inexistente o eliminado).
    - `descuento_porcentaje`, `descuento_monto`, `subtotal`, `costo_envio`, `iva`, `total`.
    - `avisos`: textos para el modal de confirmación.

    El descuento se aplica al subtotal recotizado; el IVA va sobre el subtotal con
    descuento más el envío (la fórmula del panel). Un producto que existe pero no tiene
    precio (0 o NULL) conserva el precio anterior y se avisa; uno eliminado o inexistente
    se omite. Nunca se inventan precios.
    """
    if descuento_porcentaje is None:
        descuento_porcentaje = (original or {}).get("descuento_porcentaje") or 0
    descuento = min(max(r2(descuento_porcentaje), 0.0), 100.0)

    productos = productos_por_sku or {}
    filas, omitidas, avisos = [], [], []
    sin_precio_vigente = 0

    for it in items or []:
        sku = str(it.get("sku") or "").strip()
        cantidad = int(it.get("cantidad") or 0)
        anterior = r2(it.get("precio_unitario"))
        lista = lista_de(it)
        producto = productos.get(clave_sku(sku))
        nuevo, motivo = precio_vigente(producto, lista)

        if nuevo is None and motivo in ("no existe", "eliminado"):
            omitidas.append({
                "sku": sku,
                "nombre_producto": it.get("nombre_producto") or sku,
                "cantidad": cantidad,
                "motivo": "Ya no está en el catálogo" if motivo == "no existe" else "El producto está eliminado",
            })
            continue

        aviso = None
        if nuevo is None:  # 'sin precio': se conserva el precio de la cotización original
            nuevo = anterior
            sin_precio_vigente += 1
            aviso = "Sin precio vigente: se conservó el precio anterior"

        filas.append({
            "sku": sku,
            "nombre_producto": (producto or {}).get("nombre") or it.get("nombre_producto") or sku,
            "cantidad": cantidad,
            "lista_precio": lista,
            "precio_anterior": anterior,
            "precio_nuevo": r2(nuevo),
            "total_linea": r2(nuevo * cantidad),
            "cambio": "sube" if r2(nuevo) > anterior else ("baja" if r2(nuevo) < anterior else "igual"),
            "aviso": aviso,
        })

    subtotal_bruto = r2(sum(f["total_linea"] for f in filas))
    descuento_monto = r2(subtotal_bruto * descuento / 100)
    subtotal = r2(subtotal_bruto - descuento_monto)

    envio_original = r2((original or {}).get("costo_envio"))
    costo_envio = envio_original
    if envio_original > 0 and subtotal > ENVIO_GRATIS_DESDE:
        costo_envio = 0.0
        avisos.append(f"El envío pasa a gratis: el nuevo subtotal supera ${ENVIO_GRATIS_DESDE}")

    iva = r2((subtotal + costo_envio) * IVA)
    total = r2(subtotal + costo_envio + iva)

    if omitidas:
        avisos.append(f"Se omitieron {len(omitidas)} producto(s) que ya no se pueden cotizar")
    if sin_precio_vigente:
        avisos.append(f"{sin_precio_vigente} producto(s) sin precio vigente: se usó el precio anterior")
    if not filas:
        avisos.append("Ningún producto de la cotización se puede volver a cotizar")

    return {
        "items": filas,
        "omitidas": omitidas,
        "descuento_porcentaje": r2(descuento),
        "descuento_monto": descuento_monto,
        "subtotal": subtotal,
        "costo_envio": r2(costo_envio),
        "iva": iva,
        "total": total,
        "avisos": avisos,
    }
