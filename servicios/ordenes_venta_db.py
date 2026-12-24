# Acceso a datos de Órdenes de venta (spec 002): migraciones y contador de folio.
# SQL aislado aquí; la lógica pura vive en ordenes_venta_logica.py.
import os

import mysql.connector
from dotenv import load_dotenv

from servicios.ordenes_venta_logica import (
    ESTATUS_CANCELADOS,
    ESTATUS_EN_CAMINO,
    armar_orden,
    PREFIJO_SIN_COTIZACION,
    elegir_folio_heredado,
    escapar_like,
    folio_desde_cotizacion,
    formato_folio,
    normalizar_folio_cotizacion,
)

load_dotenv()

SQL_TABLA_ORDENES = """
CREATE TABLE IF NOT EXISTS ordenes_venta (
    id INT AUTO_INCREMENT PRIMARY KEY,
    folio VARCHAR(20) NOT NULL,
    id_ventas VARCHAR(50) NOT NULL,
    cotizacion_codigo VARCHAR(100) NULL,
    cotizacion_viva VARCHAR(100) NULL,
    flete_cotizado DECIMAL(12,2) NULL,
    factura_enviada TINYINT NOT NULL DEFAULT 0,
    factura_enviada_por VARCHAR(100) NULL,
    factura_enviada_fecha DATETIME NULL,
    entregada_mostrador TINYINT NOT NULL DEFAULT 0,
    mostrador_por VARCHAR(100) NULL,
    mostrador_fecha DATETIME NULL,
    historica TINYINT NOT NULL DEFAULT 0,
    creada_por VARCHAR(100) NULL,
    fecha_creada DATETIME NULL,
    UNIQUE KEY uq_ov_folio (folio),
    UNIQUE KEY uq_ov_id_ventas (id_ventas),
    UNIQUE KEY uq_ov_cotizacion_viva (cotizacion_viva),
    KEY idx_ov_cotizacion_codigo (cotizacion_codigo)
)
"""

# Una sola fila (id = 1): el folio se toma con SELECT ... FOR UPDATE en la misma
# transacción que inserta la orden (R3). No MAX()+1 ni AUTO_INCREMENT.
SQL_TABLA_CONTADOR = """
CREATE TABLE IF NOT EXISTS ordenes_venta_contador (
    id INT NOT NULL PRIMARY KEY,
    ultimo INT NOT NULL DEFAULT 0
)
"""

# Rastro de la cancelación de una venta del portal (solo gerencia). Una fila por id_ventas; el UNIQUE
# es la red contra una doble cancelación. No se toca ventasRegistro con columnas nuevas.
SQL_TABLA_CANCELACIONES = """
CREATE TABLE IF NOT EXISTS ventas_cancelaciones (
    id INT AUTO_INCREMENT PRIMARY KEY,
    id_ventas VARCHAR(50) NOT NULL,
    usuario VARCHAR(100) NULL,
    motivo VARCHAR(500) NULL,
    fecha DATETIME NULL,
    UNIQUE KEY uq_vc_id_ventas (id_ventas)
)
"""

# (tabla, columna, definición, índice a crear junto con la columna o None)
_COLUMNAS_NUEVAS = (
    ("crm_interacciones", "cotizacion_codigo", "VARCHAR(100) NULL", "idx_crm_inter_cotizacion"),
    ("cotizaciones", "seguimiento_volcado", "TINYINT NULL", None),
    # Seguimiento manual del envío (NULL = sin captura).
    ("ordenes_venta", "seguimiento_envio", "VARCHAR(20) NULL", None),
    ("ordenes_venta", "seguimiento_envio_detalle", "VARCHAR(255) NULL", None),
    ("ordenes_venta", "seguimiento_envio_por", "VARCHAR(100) NULL", None),
    ("ordenes_venta", "seguimiento_envio_fecha", "DATETIME NULL", None),
    ("ordenes_venta", "seguimiento_envio_version", "INT NOT NULL DEFAULT 1", None),
    # Marca manual «Despachado» (mismo patrón que «Entregada en mostrador»).
    ("ordenes_venta", "despachado", "TINYINT NOT NULL DEFAULT 0", None),
    ("ordenes_venta", "despachado_por", "VARCHAR(100) NULL", None),
    ("ordenes_venta", "despachado_fecha", "DATETIME NULL", None),
)


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
    )


def asegurar_tablas_ordenes():
    """Crea tablas y columnas nuevas (lifespan). Idempotente. Si falla, el lifespan lo registra
    y las rutas de órdenes romperán: no se tolera en silencio."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(SQL_TABLA_ORDENES)
        cursor.execute(SQL_TABLA_CONTADOR)
        cursor.execute(SQL_TABLA_CANCELACIONES)
        cursor.execute("INSERT IGNORE INTO ordenes_venta_contador (id, ultimo) VALUES (1, 0)")
        for tabla, columna, definicion, indice in _COLUMNAS_NUEVAS:
            cursor.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                (tabla,),
            )
            existentes = {str(f[0]).lower() for f in cursor.fetchall()}
            if columna not in existentes:
                cursor.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}")
                if indice:
                    cursor.execute(f"ALTER TABLE {tabla} ADD INDEX {indice} ({columna})")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def siguiente_folio(cursor, prefijo: str = "OV-") -> str:
    """Toma el siguiente folio del contador (`OV-NNNN`; `OV-M-NNNN` con prefijo). Debe correr dentro
    de la transacción que inserta la orden: el FOR UPDATE retiene el contador hasta el commit y un
    rollback deshace el incremento."""
    cursor.execute("SELECT ultimo FROM ordenes_venta_contador WHERE id = 1 FOR UPDATE")
    fila = cursor.fetchone()
    if fila is None:
        raise RuntimeError("El contador de folios de órdenes de venta no existe")
    ultimo = fila["ultimo"] if isinstance(fila, dict) else fila[0]
    nuevo = int(ultimo) + 1
    cursor.execute("UPDATE ordenes_venta_contador SET ultimo = %s WHERE id = 1", (nuevo,))
    return formato_folio(nuevo, prefijo)


def folio_para_orden(cursor, codigo) -> str:
    """Folio de una orden nueva. Con cotización `ZTC-N` hereda `OV-N` (si ya hay una orden con ese
    folio, `OV-N-2`, `OV-N-3`…; el FOR UPDATE ve las existentes y el UNIQUE de `folio` es la red).
    Sin cotización, o con un código que no es `ZTC-<dígitos>`, usa el contador con prefijo `OV-M-`."""
    base = folio_desde_cotizacion(codigo)
    if base is None:
        return siguiente_folio(cursor, PREFIJO_SIN_COTIZACION)
    cursor.execute("SELECT folio FROM ordenes_venta WHERE folio = %s OR folio LIKE %s FOR UPDATE",
                   (base, base + "-%"))
    ocupados = [f["folio"] if isinstance(f, dict) else f[0] for f in cursor.fetchall()]
    return elegir_folio_heredado(base, ocupados)


def crear_orden(cursor, id_ventas, cotizacion, flete, usuario, ahora) -> str:
    """Inserta la orden de una venta del portal y devuelve su folio `OV-NNNN` (R1, R3, R4, R5, R10, R13).

    Debe correr dentro de la transacción de la venta (el folio retiene el contador hasta el commit).
    `cotizacion` = {"codigo": folio normalizado, "cancelada": bool} o None si la venta no cita una
    cotización existente. `flete` = costo_envio de la cotización (None = sin dato; 0 es un valor real).
    Una cotización cancelada deja el folio pero no `cotizacion_viva`, no copia flete (R13).
    La factura vive en ventasRegistro: aquí no se guarda."""
    codigo = cotizacion["codigo"] if cotizacion else None
    cancelada = bool(cotizacion and cotizacion.get("cancelada"))
    viva = codigo if codigo and not cancelada else None
    flete_guardado = None if (cancelada or flete is None) else flete
    folio = folio_para_orden(cursor, codigo)
    cursor.execute(
        "INSERT INTO ordenes_venta (folio, id_ventas, cotizacion_codigo, cotizacion_viva, flete_cotizado, "
        "historica, creada_por, fecha_creada) VALUES (%s, %s, %s, %s, %s, 0, %s, %s)",
        (folio, str(id_ventas), codigo, viva, flete_guardado, usuario, ahora),
    )
    return folio


def folio_de_orden(cursor, id_ventas):
    """Folio de la orden de una venta, o None (para el 409 por doble clic, R12)."""
    cursor.execute("SELECT folio FROM ordenes_venta WHERE id_ventas = %s LIMIT 1", (str(id_ventas),))
    filas = cursor.fetchall()
    if not filas:
        return None
    fila = filas[0]
    return fila["folio"] if isinstance(fila, dict) else fila[0]


def existe_orden_activa(cursor, codigo) -> bool:
    """True si alguna orden cuya venta sigue activa cita esa cotización (R9)."""
    cursor.execute(
        "SELECT 1 FROM ordenes_venta o WHERE o.cotizacion_codigo = %s AND EXISTS ("
        "SELECT 1 FROM ventasRegistro v WHERE TRIM(CAST(v.id_ventas AS CHAR)) = o.id_ventas "
        "AND v.estatus = 'activa') LIMIT 1",
        (codigo,),
    )
    return len(cursor.fetchall()) > 0


# ---------- Consultas de la API (T5: R16-R23) ----------
# Los filtros y conteos se calculan en SQL (no en Python) para no romper la paginación. Los comentarios
# /*f:...*/ y /*q*/ identifican el fragmento (los dobles de prueba los usan). Todo lo que se interpola
# en el SQL son constantes de este módulo; los valores del usuario van siempre como parámetros.

_CANCELADOS_SQL = ", ".join(f"'{e}'" for e in sorted(ESTATUS_CANCELADOS))
_EN_CAMINO_SQL = ", ".join(f"'{e}'" for e in sorted(ESTATUS_EN_CAMINO))

# Misma llave de cruce que las demás consultas: TRIM(CAST(id_ventas AS CHAR)) (id_ventas puede ser numérico o texto).
_PARTIDA = "FROM ventasRegistro v WHERE TRIM(CAST(v.id_ventas AS CHAR)) = o.id_ventas"
_ACTIVA = f"EXISTS (SELECT 1 {_PARTIDA} AND v.estatus = 'activa')"
_GUIA = "FROM skydropx_envios g WHERE g.codigo_cotizacion = o.cotizacion_codigo"
_GUIA_ACTIVA = f"{_GUIA} AND LOWER(COALESCE(g.estatus, '')) NOT IN ({_CANCELADOS_SQL})"

_FILTROS_SQL = {
    "todas": "/*f:todas*/ 1 = 1",
    "por_facturar": (
        f"/*f:por_facturar*/ ({_ACTIVA} AND EXISTS (SELECT 1 {_PARTIDA} AND COALESCE(v.facturable, 0) = 1) "
        f"AND NOT EXISTS (SELECT 1 {_PARTIDA} AND TRIM(COALESCE(v.factura, '')) <> ''))"
    ),
    "por_despachar": (
        f"/*f:por_despachar*/ ({_ACTIVA} AND o.entregada_mostrador = 0 AND o.despachado = 0 "
        f"AND NOT EXISTS (SELECT 1 {_GUIA_ACTIVA}))"
    ),
    "en_transito": (
        f"/*f:en_transito*/ ({_ACTIVA} AND EXISTS (SELECT 1 {_GUIA_ACTIVA} "
        f"AND LOWER(COALESCE(g.estatus, '')) IN ({_EN_CAMINO_SQL})))"
    ),
}

_SQL_BUSQUEDA = (
    "/*q*/ (o.folio LIKE %s ESCAPE '\\\\' OR o.cotizacion_codigo LIKE %s ESCAPE '\\\\' "
    f"OR EXISTS (SELECT 1 {_PARTIDA} AND (v.nombreComprador LIKE %s ESCAPE '\\\\' OR v.factura LIKE %s ESCAPE '\\\\')) "
    f"OR EXISTS (SELECT 1 {_GUIA} AND g.tracking_number LIKE %s ESCAPE '\\\\'))"
)


def _where(filtro, q):
    sql = _FILTROS_SQL[filtro]
    params = []
    if q:
        sql += " AND " + _SQL_BUSQUEDA
        params = [f"%{escapar_like(q)}%"] * 5
    return sql, params


def contar_ordenes(cursor, filtro, q=None) -> int:
    where, params = _where(filtro, q)
    cursor.execute(f"SELECT COUNT(*) AS n FROM ordenes_venta o WHERE {where}", tuple(params))
    fila = cursor.fetchone()
    return int((fila["n"] if isinstance(fila, dict) else fila[0]) or 0)


def conteos_filtros(cursor) -> dict:
    """Conteos de los tres filtros sobre todas las órdenes activas, sin q, limite ni offset (R17)."""
    return {f: contar_ordenes(cursor, f) for f in ("por_facturar", "por_despachar", "en_transito")}


def listar_ordenes(cursor, filtro, q, limite, offset) -> list:
    where, params = _where(filtro, q)
    cursor.execute(
        f"SELECT o.* FROM ordenes_venta o WHERE {where} ORDER BY o.id DESC LIMIT %s OFFSET %s",
        tuple(params) + (int(limite), int(offset)),
    )
    return list(cursor.fetchall())


def obtener_orden(cursor, folio, bloquear=False):
    cursor.execute(
        "SELECT o.* FROM ordenes_venta o WHERE o.folio = %s" + (" FOR UPDATE" if bloquear else ""),
        (str(folio).strip().upper(),),
    )
    filas = cursor.fetchall()
    return filas[0] if filas else None


def ordenes_de_cotizacion(cursor, codigo) -> list:
    cursor.execute(
        "SELECT o.* FROM ordenes_venta o WHERE o.cotizacion_codigo = %s ORDER BY o.id DESC", (codigo,)
    )
    return list(cursor.fetchall())


def _marcas(n) -> str:
    return ", ".join(["%s"] * n)


def datos_relacionados(cursor, ordenes) -> dict:
    """Trae en pocas consultas lo que necesita `armar_orden` para un conjunto de órdenes:
    partidas y abonos por id_ventas, guías y cotización por folio. Nunca trae el PDF de la cotización."""
    ids = sorted({str(o["id_ventas"]).strip() for o in ordenes})
    codigos = sorted({o["cotizacion_codigo"] for o in ordenes if o.get("cotizacion_codigo")})
    partidas, abonos, guias, cots, cancelaciones = {}, {}, {}, {}, {}
    if ids:
        cursor.execute(
            "SELECT v.id, TRIM(CAST(v.id_ventas AS CHAR)) AS id_ventas, v.sku, v.producto, v.cantidad, v.precio, "
            "v.total, v.nombreComprador, v.usuario, v.fecha, v.fecha_registro, v.estatus, v.facturable, "
            "v.facturada, v.factura, v.condicion_pago, v.saldo_pendiente FROM ventasRegistro v "
            f"WHERE TRIM(CAST(v.id_ventas AS CHAR)) IN ({_marcas(len(ids))}) ORDER BY v.id",
            tuple(ids),
        )
        for p in cursor.fetchall():
            partidas.setdefault(str(p["id_ventas"]).strip(), []).append(p)
        cursor.execute(
            "SELECT TRIM(a.id_ventas) AS id_ventas, a.saldo_abonado FROM abonos a "
            f"WHERE TRIM(a.id_ventas) IN ({_marcas(len(ids))}) AND a.saldo_abonado > 0",
            tuple(ids),
        )
        for a in cursor.fetchall():
            abonos.setdefault(str(a["id_ventas"]).strip(), []).append(a["saldo_abonado"])
        cursor.execute(
            "SELECT TRIM(c.id_ventas) AS id_ventas, c.usuario, c.motivo, c.fecha FROM ventas_cancelaciones c "
            f"WHERE TRIM(c.id_ventas) IN ({_marcas(len(ids))})",
            tuple(ids),
        )
        for c in cursor.fetchall():
            cancelaciones[str(c["id_ventas"]).strip()] = c
    if codigos:
        cursor.execute(
            "SELECT g.id, g.codigo_cotizacion, g.numero_envio, g.carrier, g.tracking_number, g.estatus "
            f"FROM skydropx_envios g WHERE g.codigo_cotizacion IN ({_marcas(len(codigos))}) ORDER BY g.numero_envio, g.id",
            tuple(codigos),
        )
        for g in cursor.fetchall():
            guias.setdefault(normalizar_folio_cotizacion(g["codigo_cotizacion"]), []).append(g)
        cursor.execute(
            "SELECT c.codigo_cotizacion, COALESCE(c.cancelada, 0) AS cancelada, COALESCE(c.vendido, 0) AS vendido, "
            "c.relacion_factura, c.metodo_pago, c.fecha_pago, c.total, "
            "(c.firma_envio IS NOT NULL AND c.firma_envio <> '') AS firmada FROM cotizaciones c "
            f"WHERE c.codigo_cotizacion IN ({_marcas(len(codigos))})",
            tuple(codigos),
        )
        for c in cursor.fetchall():
            cots[normalizar_folio_cotizacion(c["codigo_cotizacion"])] = c
    return {"partidas": partidas, "abonos": abonos, "guias": guias, "cotizaciones": cots,
            "cancelaciones": cancelaciones}


def armar_ordenes(cursor, ordenes, detalle=False) -> list:
    datos = datos_relacionados(cursor, ordenes)
    resultado = []
    for o in ordenes:
        idv = str(o["id_ventas"]).strip()
        cod = o.get("cotizacion_codigo")
        resultado.append(armar_orden(
            o,
            datos["partidas"].get(idv, []),
            datos["abonos"].get(idv, []),
            datos["guias"].get(cod, []) if cod else [],
            datos["cotizaciones"].get(cod) if cod else None,
            detalle=detalle,
            cancelacion=datos["cancelaciones"].get(idv),
        ))
    return resultado


# Columnas de cada marca (constantes: nunca vienen del cliente).
MARCAS = {
    "factura_enviada": ("factura_enviada", "factura_enviada_por", "factura_enviada_fecha"),
    "entregada_mostrador": ("entregada_mostrador", "mostrador_por", "mostrador_fecha"),
    "despachado": ("despachado", "despachado_por", "despachado_fecha"),
}


def guardar_marca(cursor, folio, campo, marca: dict) -> None:
    c_valor, c_por, c_fecha = MARCAS[campo]
    cursor.execute(
        f"UPDATE ordenes_venta SET {c_valor} = %s, {c_por} = %s, {c_fecha} = %s WHERE folio = %s",
        (1 if marca["valor"] else 0, marca["por"], marca["fecha"], folio),
    )


def guardar_seguimiento_envio(cursor, folio, plan: dict) -> None:
    """Guarda el seguimiento manual y sube la versión (chequeo optimista en el router)."""
    cursor.execute(
        "UPDATE ordenes_venta SET seguimiento_envio = %s, seguimiento_envio_detalle = %s, "
        "seguimiento_envio_por = %s, seguimiento_envio_fecha = %s, "
        "seguimiento_envio_version = COALESCE(seguimiento_envio_version, 1) + 1 WHERE folio = %s",
        (plan["valor"], plan["detalle"], plan["por"], plan["fecha"], folio),
    )


def bloquear_cotizacion(cursor, codigo):
    """Fila de la cotización citada con `FOR UPDATE` (o None). Se pide ANTES de bloquear la orden:
    es el mismo orden que usa «reabrir» (cotización y luego órdenes), para no provocar deadlocks."""
    cursor.execute(
        "SELECT c.codigo_cotizacion, COALESCE(c.cancelada, 0) AS cancelada, c.relacion_factura, "
        "c.metodo_pago, c.fecha_pago FROM cotizaciones c WHERE c.codigo_cotizacion = %s FOR UPDATE",
        (codigo,),
    )
    filas = cursor.fetchall()
    return filas[0] if filas else None


def guardar_factura(cursor, id_ventas, plan: dict, codigo_cotizacion) -> None:
    """Escribe la factura en TODAS las partidas de la venta (la orden es la unidad) y, si el plan lo pide,
    en la cotización. Sin factura quita la relación en ambos lados."""
    llave = str(id_ventas).strip()
    if plan["factura"]:
        cursor.execute(
            "UPDATE ventasRegistro SET facturada = 1, factura = %s WHERE TRIM(CAST(id_ventas AS CHAR)) = %s",
            (plan["factura"], llave),
        )
    else:
        cursor.execute(
            "UPDATE ventasRegistro SET facturada = 0, factura = NULL WHERE TRIM(CAST(id_ventas AS CHAR)) = %s",
            (llave,),
        )
    if plan["toca_cotizacion"]:
        cursor.execute(
            "UPDATE cotizaciones SET relacion_factura = %s, metodo_pago = %s, fecha_pago = %s WHERE codigo_cotizacion = %s",
            (plan["factura"], plan["metodo_pago"], plan["fecha_pago"], codigo_cotizacion),
        )


def firma_de_cotizacion(cursor, codigo):
    """Firma (base64) de la cotización, o None."""
    cursor.execute("SELECT c.firma_envio FROM cotizaciones c WHERE c.codigo_cotizacion = %s", (codigo,))
    filas = cursor.fetchall()
    if not filas:
        return None
    fila = filas[0]
    valor = fila["firma_envio"] if isinstance(fila, dict) else fila[0]
    return valor or None


def liberar_cotizacion_viva(cursor, codigo) -> None:
    """Pone `cotizacion_viva` en NULL en las órdenes de ese folio (R10): permite una venta nueva
    tras reabrir. Las órdenes (canceladas) se conservan como historial."""
    cursor.execute(
        "UPDATE ordenes_venta SET cotizacion_viva = NULL WHERE cotizacion_codigo = %s AND cotizacion_viva IS NOT NULL",
        (codigo,),
    )


# ---------- Cancelación de la venta (solo gerencia) ----------

def bloquear_partidas(cursor, id_ventas) -> list:
    """Partidas de la venta con `FOR UPDATE`, ordenadas por SKU (mismo orden que las ventas: sin deadlocks)."""
    cursor.execute(
        "SELECT v.id, v.sku, v.producto, v.cantidad, v.estatus, v.facturable, v.facturada, v.factura, "
        "v.nombreComprador, v.precio, v.total, v.fecha, v.fecha_registro, v.condicion_pago, v.saldo_pendiente "
        "FROM ventasRegistro v WHERE TRIM(CAST(v.id_ventas AS CHAR)) = %s ORDER BY v.sku, v.id FOR UPDATE",
        (str(id_ventas).strip(),),
    )
    return list(cursor.fetchall())


def hay_abonos(cursor, id_ventas) -> bool:
    """True si la venta ya tiene algún abono (la cancelación se bloquea: hay dinero cobrado)."""
    cursor.execute(
        "SELECT 1 FROM abonos a WHERE TRIM(a.id_ventas) = %s AND a.saldo_abonado > 0 LIMIT 1",
        (str(id_ventas).strip(),),
    )
    return bool(cursor.fetchall())


def devolver_stock(cursor, movimientos) -> list:
    """Regresa a bodega las piezas ya agrupadas por SKU. Devuelve los SKU sin producto (no rompe)."""
    sin_producto = []
    for m in movimientos:
        cursor.execute(
            "UPDATE productos SET stock_bodega = COALESCE(stock_bodega, 0) + %s WHERE sku = %s",
            (int(m["cantidad"]), m["sku"]),
        )
        if cursor.rowcount == 0:
            sin_producto.append(m["sku"])
    return sin_producto


def cancelar_partidas(cursor, id_ventas, usuario, motivo, ahora) -> None:
    """Marca `cancelada` todas las partidas activas y guarda el rastro de quién y cuándo."""
    llave = str(id_ventas).strip()
    cursor.execute(
        "UPDATE ventasRegistro SET estatus = 'cancelada' "
        "WHERE TRIM(CAST(id_ventas AS CHAR)) = %s AND estatus = 'activa'",
        (llave,),
    )
    cursor.execute(
        "INSERT INTO ventas_cancelaciones (id_ventas, usuario, motivo, fecha) VALUES (%s, %s, %s, %s)",
        (llave, usuario, motivo, ahora),
    )


def borrar_comision(cursor, id_ventas) -> None:
    """Quita la comisión congelada de esa venta (el vínculo CRM `venta_seguimiento` se conserva)."""
    cursor.execute("DELETE FROM comisiones_ventas WHERE id_ventas = %s", (str(id_ventas).strip(),))
