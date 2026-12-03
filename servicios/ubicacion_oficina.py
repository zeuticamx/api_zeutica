# Tarjeta «Oficina» de ubicaciones: las ventas la descuentan (y las cancelaciones la reponen).
#
# Reglas (decididas):
# - Solo la tarjeta de ubicaciones puede quedar en negativo; las reglas de stock de las ventas
#   (stock_bodega, 400/409, guard de los jobs) no cambian. Oficina solo baja cuando la venta
#   realmente descontó stock_bodega, y sube cuando una cancelación lo regresa.
# - Se reconocen variantes del nombre (Oficina, 0ficina, OFICINA…); con varias gana la de menor id.
# - Si el SKU no tiene tarjeta Oficina se crea (cama 0) con el movimiento ya aplicado.
# - Se ejecuta DENTRO de la transacción de la venta, pero sin poder romperla: va entre un
#   SAVEPOINT y cualquier fallo (salvo deadlock, donde MySQL ya revirtió todo) se ignora con log.
# - El aviso (campana + WebSocket + Telegram) sale solo al CRUZAR de >= 0 a < 0, y un job
#   diario recuerda las que siguen negativas (jobs/oficina_negativos.py).
import html
import os
import re

import mysql.connector
from dotenv import load_dotenv

from servicios.oficina_logica import (
    NOMBRE_OFICINA, cruza_a_negativo, elegir_tarjeta_oficina, es_oficina, mensaje_negativos,
)

load_dotenv()

ERRNO_DEADLOCK = 1213
TITULO_AVISO = "Stock negativo en Oficina"
SECCION_BITACORA = "Productos"  # misma sección que el resto de movimientos de ubicaciones


def get_db_connection():
    return mysql.connector.connect(host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"),
                                   password=os.getenv("DB_PASSWORD"), database=os.getenv("DB_NAME"))


def _texto(valor):
    return valor.decode("utf-8", "replace") if isinstance(valor, (bytes, bytearray)) else valor


def _fila(r) -> dict:
    """Acepta cursores de diccionario y de tupla (los jobs usan tuplas)."""
    if isinstance(r, dict):
        return {"id": r["id"], "warehouse_id": _texto(r.get("warehouse_id")), "cantidad": r.get("cantidad")}
    return {"id": r[0], "warehouse_id": _texto(r[1]), "cantidad": r[2]}


def mover_oficina(cursor, sku, delta: int) -> dict:
    """Suma `delta` (negativo = venta) a la tarjeta Oficina del SKU y la crea si falta.

    Una sola sentencia de escritura (UPDATE o INSERT), sin piso en 0: la tarjeta puede quedar
    en negativo. El llamador ya debe tener bloqueada la fila de `productos` (así dos ventas del
    mismo SKU no crean dos tarjetas). Devuelve {sku, anterior, nuevo, creada}."""
    cursor.execute(
        "SELECT id, warehouse_id, cantidad FROM stock_ubicacion WHERE sku = %s ORDER BY id FOR UPDATE",
        (sku,),
    )
    tarjeta = elegir_tarjeta_oficina([_fila(r) for r in cursor.fetchall()])
    if tarjeta is None:
        cursor.execute(
            "INSERT INTO stock_ubicacion (sku, warehouse_id, cama, cantidad) VALUES (%s, %s, 0, %s)",
            (sku, NOMBRE_OFICINA, delta),
        )
        return {"sku": sku, "anterior": 0, "nuevo": delta, "creada": True}
    anterior = int(tarjeta["cantidad"] or 0)
    nuevo = anterior + delta
    cursor.execute("UPDATE stock_ubicacion SET cantidad = %s WHERE id = %s", (nuevo, tarjeta["id"]))
    return {"sku": sku, "anterior": anterior, "nuevo": nuevo, "creada": False}


def _mover_seguro(cursor, sku, delta: int):
    """`mover_oficina` aislada con SAVEPOINT: un fallo aquí nunca debe tirar la venta."""
    try:
        cursor.execute("SAVEPOINT oficina_venta")
        return mover_oficina(cursor, sku, delta)
    except Exception as err:
        if getattr(err, "errno", None) == ERRNO_DEADLOCK:
            raise  # MySQL ya revirtió toda la transacción: que el llamador falle y la revierta
        try:
            cursor.execute("ROLLBACK TO SAVEPOINT oficina_venta")
        except Exception as err2:
            print(f"Oficina {sku}: no se pudo volver al savepoint: {err2}")
            raise
        print(f"Oficina {sku}: no se pudo mover la tarjeta ({delta:+d}); la venta sigue: {err}")
        return None


def descontar_oficina(cursor, sku, piezas) -> dict | None:
    """Venta: resta `piezas` de la tarjeta Oficina. None si no aplica o falló sin romper la venta."""
    piezas = int(piezas or 0)
    if not sku or piezas <= 0:
        return None
    return _mover_seguro(cursor, sku, -piezas)


def reponer_oficina(cursor, sku, piezas) -> dict | None:
    """Cancelación: devuelve `piezas` a la tarjeta Oficina."""
    piezas = int(piezas or 0)
    if not sku or piezas <= 0:
        return None
    return _mover_seguro(cursor, sku, piezas)


# ---------- Aviso (post-commit) ----------

def cruces_a_negativo(cambios) -> list:
    return [c for c in cambios if c and cruza_a_negativo(c["anterior"], c["nuevo"])]


async def avisar_negativos(items, titulo: str = TITULO_AVISO) -> None:
    """Campana + WebSocket a todos y Telegram. `items`: [{sku, cantidad}] con la cantidad actual."""
    if not items:
        return
    texto = mensaje_negativos(items)
    try:
        from servicios import notificaciones_service
        await notificaciones_service.crear_y_notificar_todos(titulo, texto, "warn")
    except Exception as err:
        print(f"Oficina negativa: falló persistir la notificación: {err}")
    try:
        from servicios.telegram.notificacion import send_telegram_alert
        await send_telegram_alert(f"⚠️ <b>{html.escape(titulo)}</b>\n\n{html.escape(texto)}")
    except Exception as err:
        print(f"Oficina negativa: falló Telegram: {err}")


async def procesar_cambios(cambios, usuario: str, motivo: str = "venta") -> None:
    """Post-commit: bitácora de cada movimiento y aviso de las tarjetas que cruzaron a negativo.

    Nunca lanza: la venta ya quedó confirmada."""
    cambios = [c for c in (cambios or []) if c]
    if not cambios:
        return
    try:
        from servicios import mov_reg
        for c in cambios:
            extra = " (tarjeta creada)" if c.get("creada") else ""
            mov_reg.registrar_movimiento(
                usuario,
                f"Oficina SKU '{c['sku']}' por {motivo}: {c['anterior']}->{c['nuevo']}{extra}",
                SECCION_BITACORA,
            )
    except Exception as err:
        print(f"Oficina: falló la bitácora: {err}")
    try:
        cruces = cruces_a_negativo(cambios)
        await avisar_negativos([{"sku": c["sku"], "cantidad": c["nuevo"]} for c in cruces])
    except Exception as err:
        print(f"Oficina: falló el aviso de negativos: {err}")


# ---------- Consulta para el recordatorio diario ----------

def negativos_actuales() -> list:
    """Tarjetas Oficina con cantidad < 0: [{sku, warehouse_id, cantidad}] ordenadas por SKU."""
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            "SELECT s.sku, s.warehouse_id, s.cantidad FROM stock_ubicacion s "
            "JOIN productos p ON p.sku = s.sku "
            "WHERE s.cantidad < 0 AND p.eliminado = 0 ORDER BY s.sku, s.id")
        return [{"sku": f["sku"], "warehouse_id": _texto(f["warehouse_id"]), "cantidad": int(f["cantidad"])}
                for f in cur.fetchall() if es_oficina(_texto(f["warehouse_id"]))]
    finally:
        cur.close()
        conn.close()


# ---------- Migración (lifespan) ----------

_TIPO_ENTERO = re.compile(r"^(tinyint|smallint|mediumint|int|integer|bigint)(\(\d+\))?( unsigned)?( zerofill)?$")


def asegurar_tarjetas_oficina() -> dict:
    """Idempotente. (1) Si `stock_ubicacion.cantidad` es UNSIGNED la pasa a con signo (si no, un -1
    fallaría). (2) Crea la tarjeta Oficina (cantidad 0) a cada SKU no eliminado que no tenga una,
    reconociendo variantes. Devuelve {"signo_cambiado": bool, "creadas": n}."""
    conn = get_db_connection()
    cur = conn.cursor()
    resultado = {"signo_cambiado": False, "creadas": 0}
    try:
        cur.execute(
            "SELECT COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'stock_ubicacion' AND COLUMN_NAME = 'cantidad'")
        col = cur.fetchone()
        if col:
            tipo = _texto(col[0]).lower().strip()
            if "unsigned" in tipo:
                base = tipo.replace(" unsigned", "").replace(" zerofill", "")
                if not _TIPO_ENTERO.match(tipo):
                    raise RuntimeError(f"Tipo inesperado en stock_ubicacion.cantidad: {tipo}")
                nulo = "NULL" if _texto(col[1]).upper() == "YES" else "NOT NULL"
                defecto = ""
                if col[2] is not None and re.fullmatch(r"-?\d+", str(_texto(col[2]))):
                    defecto = f" DEFAULT {int(_texto(col[2]))}"
                cur.execute(f"ALTER TABLE stock_ubicacion MODIFY cantidad {base} {nulo}{defecto}")
                resultado["signo_cambiado"] = True

        cur.execute("SELECT sku FROM productos WHERE eliminado = 0")
        skus = [_texto(f[0]) for f in cur.fetchall() if f[0] is not None]
        cur.execute("SELECT sku, warehouse_id FROM stock_ubicacion")
        con_oficina = {str(_texto(f[0])).strip().upper() for f in cur.fetchall() if es_oficina(_texto(f[1]))}
        faltan = [(s, NOMBRE_OFICINA, 0, 0) for s in skus if str(s).strip().upper() not in con_oficina]
        if faltan:
            cur.executemany(
                "INSERT INTO stock_ubicacion (sku, warehouse_id, cama, cantidad) VALUES (%s, %s, %s, %s)", faltan)
        conn.commit()
        resultado["creadas"] = len(faltan)
        return resultado
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()
        conn.close()
