# Backfill de órdenes de venta históricas (spec 002, T6: R32-R35, CL14).
# Crea una orden por cada id_ventas del portal que aún no la tiene, en orden cronológico, con folios del
# mismo contador que las ventas en vivo. Se ejecuta en segundo plano después del arranque, protegido con
# GET_LOCK (una sola réplica) y en lotes, una transacción por lote. Idempotente: lo que ya tiene orden
# no se vuelve a tocar y un lote repetido no cambia folios.
import logging
from collections import defaultdict

from servicios.ordenes_venta_db import get_db_connection, siguiente_folio
from servicios.ordenes_venta_logica import (
    es_venta_portal,
    estado_orden,
    normalizar_folio_cotizacion,
)
from servicios.pendientes_tiempo_logica import ahora_mx

log = logging.getLogger("zeutica.ordenes_backfill")

NOMBRE_CANDADO = "ordenes_venta_backfill"
TAM_LOTE_DEFECTO = 200
MAX_LOTES_FALLIDOS_SEGUIDOS = 3
USUARIO_BACKFILL = "backfill"

_LLAVE = "TRIM(CAST(v.id_ventas AS CHAR))"

# Ventas sin orden con su primer id (orden cronológico). Se avanza por `primer` (keyset) para que las
# ventas omitidas (no del portal) o con un lote fallido no se vuelvan a leer en esta corrida.
SQL_LOTE = (
    f"/*bf:lote*/ SELECT {_LLAVE} AS id_ventas, MIN(v.id) AS primer FROM ventasRegistro v "
    f"WHERE v.id_ventas IS NOT NULL AND {_LLAVE} <> '' "
    f"AND NOT EXISTS (SELECT 1 FROM ordenes_venta o WHERE o.id_ventas = {_LLAVE}) "
    f"GROUP BY {_LLAVE} HAVING MIN(v.id) > %s ORDER BY primer LIMIT %s"
)


def _marcas(n: int) -> str:
    return ", ".join(["%s"] * n)


def _valor(fila, clave, pos=0):
    return fila[clave] if isinstance(fila, dict) else fila[pos]


def _obtener_candado(conn) -> bool:
    cur = conn.cursor()
    try:
        cur.execute("SELECT GET_LOCK(%s, 0)", (NOMBRE_CANDADO,))
        fila = cur.fetchone()
        return bool(fila) and fila[0] == 1
    finally:
        cur.close()


def _liberar_candado(conn) -> None:
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT RELEASE_LOCK(%s)", (NOMBRE_CANDADO,))
            cur.fetchone()
        finally:
            cur.close()
    except Exception:
        # Si la conexión ya murió, MySQL libera el candado solo.
        log.warning("Backfill de órdenes: no se pudo liberar el candado explícitamente", exc_info=True)


def _procesar_lote(conn, ids: list, ahora) -> dict:
    """Crea las órdenes de un lote (en la transacción abierta de `conn`; el commit lo hace el llamador)."""
    cur = conn.cursor(dictionary=True)
    resumen = {"creadas": 0, "omitidas": 0}
    try:
        cur.execute(
            "/*bf:partidas*/ SELECT v.id, TRIM(CAST(v.id_ventas AS CHAR)) AS id_ventas, v.plataforma, "
            "v.nombreComprador, v.estatus, v.cotizacion FROM ventasRegistro v "
            f"WHERE TRIM(CAST(v.id_ventas AS CHAR)) IN ({_marcas(len(ids))}) ORDER BY v.id",
            tuple(ids),
        )
        por_venta = defaultdict(list)
        for p in cur.fetchall():
            por_venta[str(p["id_ventas"]).strip()].append(p)

        ventas = {}
        for idv in ids:
            partidas = por_venta.get(idv, [])
            if not partidas:
                continue
            if not es_venta_portal(partidas):
                resumen["omitidas"] += 1
                continue
            codigo = next((c for c in (normalizar_folio_cotizacion(p.get("cotizacion")) for p in partidas) if c), None)
            ventas[idv] = {"estado": estado_orden(p.get("estatus") for p in partidas), "codigo": codigo}

        codigos = sorted({v["codigo"] for v in ventas.values() if v["codigo"]})
        cots = {}
        if codigos:
            cur.execute(
                "/*bf:cotizaciones*/ SELECT UPPER(TRIM(c.codigo_cotizacion)) AS codigo, c.costo_envio, "
                "COALESCE(c.cancelada, 0) AS cancelada FROM cotizaciones c "
                f"WHERE UPPER(TRIM(c.codigo_cotizacion)) IN ({_marcas(len(codigos))})",
                tuple(codigos),
            )
            for c in cur.fetchall():
                cots[str(c["codigo"])] = c

        a_vender = set()
        # Se respeta el orden cronológico del lote (ids viene ordenado por primer id).
        for idv in ids:
            v = ventas.get(idv)
            if v is None:
                continue
            cot = cots.get(v["codigo"]) if v["codigo"] else None
            codigo = v["codigo"] if cot is not None else None  # folio inexistente = sin cotización de origen
            cancelada = bool(cot and cot.get("cancelada"))
            flete = None if (cot is None or cancelada) else cot.get("costo_envio")
            folio = siguiente_folio(cur)
            cur.execute(
                "INSERT INTO ordenes_venta (folio, id_ventas, cotizacion_codigo, cotizacion_viva, flete_cotizado, "
                "historica, creada_por, fecha_creada) VALUES (%s, %s, %s, NULL, %s, 1, %s, %s)",
                (folio, idv, codigo, flete, USUARIO_BACKFILL, ahora),
            )
            resumen["creadas"] += 1
            if codigo and not cancelada and v["estado"] == "activa":
                a_vender.add(codigo)

        for codigo in sorted(a_vender):
            cur.execute(
                "/*bf:vendido*/ UPDATE cotizaciones SET vendido = 1 "
                "WHERE UPPER(TRIM(codigo_cotizacion)) = %s AND COALESCE(cancelada, 0) = 0",
                (codigo,),
            )

        citadas = sorted({v["codigo"] for v in ventas.values() if v["codigo"] and v["codigo"] in cots})
        if citadas:
            cur.execute(
                "/*bf:multiples*/ SELECT o.cotizacion_codigo, COUNT(*) AS n, GROUP_CONCAT(o.id_ventas) AS ventas "
                f"FROM ordenes_venta o WHERE o.cotizacion_codigo IN ({_marcas(len(citadas))}) "
                "GROUP BY o.cotizacion_codigo HAVING COUNT(*) > 1",
                tuple(citadas),
            )
            for m in cur.fetchall():
                log.warning(
                    "Backfill de órdenes: la cotización %s está citada por %s ventas (%s); cada una tiene su orden "
                    "y la principal es la activa más reciente",
                    m["cotizacion_codigo"], m["n"], m["ventas"],
                )
    finally:
        cur.close()
    return resumen


def ejecutar_backfill(tam_lote: int = TAM_LOTE_DEFECTO) -> dict:
    """Corre el backfill completo. Devuelve {omitido, creadas, omitidas, lotes, lotes_fallidos}.
    Si otra réplica tiene el candado, sale sin error con `omitido = True`."""
    resultado = {"omitido": False, "creadas": 0, "omitidas": 0, "lotes": 0, "lotes_fallidos": 0}
    conn_candado = get_db_connection()
    try:
        if not _obtener_candado(conn_candado):
            log.info("Backfill de órdenes: otra instancia lo está ejecutando; se omite")
            resultado["omitido"] = True
            return resultado
        conn = get_db_connection()
        try:
            ultimo = 0
            seguidos = 0
            while True:
                cur = conn.cursor(dictionary=True)
                try:
                    cur.execute(SQL_LOTE, (ultimo, int(tam_lote)))
                    filas = cur.fetchall()
                finally:
                    cur.close()
                conn.commit()  # cierra el snapshot de lectura antes de abrir la transacción del lote
                if not filas:
                    break
                ids = [str(_valor(f, "id_ventas", 0)).strip() for f in filas]
                ultimo = max(int(_valor(f, "primer", 1)) for f in filas)
                try:
                    r = _procesar_lote(conn, ids, ahora_mx())
                    conn.commit()
                except Exception:
                    conn.rollback()
                    resultado["lotes_fallidos"] += 1
                    seguidos += 1
                    log.error("Backfill de órdenes: falló un lote (%s ventas); se reintenta en el siguiente arranque",
                              len(ids), exc_info=True)
                    if seguidos >= MAX_LOTES_FALLIDOS_SEGUIDOS:
                        log.error("Backfill de órdenes: %s lotes fallidos seguidos; se detiene", seguidos)
                        break
                    continue
                seguidos = 0
                resultado["lotes"] += 1
                resultado["creadas"] += r["creadas"]
                resultado["omitidas"] += r["omitidas"]
                if len(filas) < int(tam_lote):
                    break
        finally:
            conn.close()
    finally:
        _liberar_candado(conn_candado)
        conn_candado.close()
    log.info("Backfill de órdenes terminado: %s", resultado)
    return resultado
