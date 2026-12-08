# Volcado del seguimiento anterior de las cotizaciones al CRM (spec 002, T7: R36-R40, CL16).
# Por cada cotización con cliente_id y un valor en `seguimiento`, inserta una nota en `crm_interacciones`
# (tipo 'nota', fecha = creación de la cotización, seguimiento_cerrado = 1) y marca
# `cotizaciones.seguimiento_volcado = 1` en la MISMA transacción: la idempotencia depende de la marca, no
# de que la nota siga existiendo (puede editarse o eliminarse). Sin valor = 2. Sin cliente_id queda NULL.
# No llama _asegurar_cartera, no cambia etapa y no cierra seguimientos. Corre en segundo plano al arrancar,
# protegido con GET_LOCK (una sola réplica) y en lotes.
import logging

from servicios.ordenes_venta_db import get_db_connection
from servicios.pendientes_tiempo_logica import ahora_mx

log = logging.getLogger("zeutica.seguimiento_volcado")

NOMBRE_CANDADO = "cotizaciones_seguimiento_volcado"
TAM_LOTE_DEFECTO = 200
MAX_FALLOS_SEGUIDOS = 3
VENDEDOR_SIN_AUTOR = "sistema"
PREFIJO_NOTA = "Seguimiento previo: "

_VALOR = "NULLIF(TRIM(COALESCE(c.seguimiento, '')), '')"

SQL_SIN_VALOR = (
    "/*sv:sin_valor*/ UPDATE cotizaciones c SET c.seguimiento_volcado = 2 "
    f"WHERE c.seguimiento_volcado IS NULL AND {_VALOR} IS NULL"
)
SQL_LOTE = (
    "/*sv:lote*/ SELECT c.id, c.codigo_cotizacion, c.cliente_id, c.seguimiento, c.seguimiento_otros, "
    "c.usuario, c.fecha FROM cotizaciones c "
    f"WHERE c.seguimiento_volcado IS NULL AND c.cliente_id IS NOT NULL AND {_VALOR} IS NOT NULL "
    "AND c.id > %s ORDER BY c.id LIMIT %s"
)
SQL_MARCAR = (
    "/*sv:marcar*/ UPDATE cotizaciones SET seguimiento_volcado = 1 WHERE id = %s AND seguimiento_volcado IS NULL"
)
SQL_NOTA = (
    "/*sv:nota*/ INSERT INTO crm_interacciones (cliente_id, vendedor, tipo, fecha, notas, seguimiento_cerrado, "
    "cotizacion_codigo) VALUES (%s, %s, 'nota', %s, %s, 1, %s)"
)
SQL_ESTADO = (
    "/*sv:estado*/ SELECT "
    f"COALESCE(SUM(CASE WHEN c.seguimiento_volcado IS NULL AND c.cliente_id IS NOT NULL AND {_VALOR} IS NOT NULL "
    "THEN 1 ELSE 0 END), 0) AS pendientes_con_cliente, "
    f"COALESCE(SUM(CASE WHEN c.seguimiento_volcado IS NULL AND c.cliente_id IS NULL AND {_VALOR} IS NOT NULL "
    "THEN 1 ELSE 0 END), 0) AS sin_cliente, "
    "COALESCE(SUM(CASE WHEN c.seguimiento_volcado = 1 THEN 1 ELSE 0 END), 0) AS volcadas "
    "FROM cotizaciones c"
)


def texto_nota(seguimiento, seguimiento_otros) -> str | None:
    """«Seguimiento previo: <valor>[ - <detalle>]». Sin valor devuelve None. El texto libre antiguo va tal cual."""
    valor = str(seguimiento or "").strip()
    if not valor:
        return None
    detalle = str(seguimiento_otros or "").strip()
    texto = f"{PREFIJO_NOTA}{valor}"
    if detalle:
        texto += f" - {detalle}"
    return texto


def contar_estado(cursor) -> dict:
    """{pendientes_con_cliente, sin_cliente, volcadas} (R39)."""
    cursor.execute(SQL_ESTADO)
    fila = cursor.fetchone() or {}
    if not isinstance(fila, dict):
        fila = dict(zip(("pendientes_con_cliente", "sin_cliente", "volcadas"), fila))
    return {k: int(fila.get(k) or 0) for k in ("pendientes_con_cliente", "sin_cliente", "volcadas")}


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
        log.warning("Volcado de seguimiento: no se pudo liberar el candado explícitamente", exc_info=True)


def _volcar_una(conn, fila: dict, ahora) -> bool:
    """Marca e inserta la nota de UNA cotización en la transacción abierta; el commit lo hace el llamador.
    Devuelve False si otra sesión ya la había marcado (no se inserta nada)."""
    cur = conn.cursor()
    try:
        cur.execute(SQL_MARCAR, (fila["id"],))
        if not cur.rowcount:
            return False
        cur.execute(SQL_NOTA, (
            fila["cliente_id"],
            str(fila.get("usuario") or "").strip() or VENDEDOR_SIN_AUTOR,
            fila.get("fecha") or ahora,
            texto_nota(fila.get("seguimiento"), fila.get("seguimiento_otros")),
            str(fila["codigo_cotizacion"]).strip().upper(),
        ))
        return True
    finally:
        cur.close()


def volcar_pendientes(tam_lote: int = TAM_LOTE_DEFECTO) -> dict:
    """Corre el volcado completo. Devuelve {omitido, volcadas, sin_valor, fallidas}.
    Si otra réplica tiene el candado, sale sin error con `omitido = True`."""
    resultado = {"omitido": False, "volcadas": 0, "sin_valor": 0, "fallidas": 0}
    conn_candado = get_db_connection()
    try:
        if not _obtener_candado(conn_candado):
            log.info("Volcado de seguimiento: otra instancia lo está ejecutando; se omite")
            resultado["omitido"] = True
            return resultado
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            try:
                cur.execute(SQL_SIN_VALOR)
                resultado["sin_valor"] = int(cur.rowcount or 0)
            finally:
                cur.close()
            conn.commit()

            ultimo, seguidos = 0, 0
            while True:
                cur = conn.cursor(dictionary=True)
                try:
                    cur.execute(SQL_LOTE, (ultimo, int(tam_lote)))
                    filas = cur.fetchall()
                finally:
                    cur.close()
                conn.commit()  # cierra el snapshot de lectura antes de las transacciones por cotización
                if not filas:
                    break
                detener = False
                for fila in filas:
                    ultimo = max(ultimo, int(fila["id"]))
                    try:
                        if _volcar_una(conn, fila, ahora_mx()):
                            resultado["volcadas"] += 1
                        conn.commit()
                        seguidos = 0
                    except Exception:
                        conn.rollback()
                        resultado["fallidas"] += 1
                        seguidos += 1
                        log.error("Volcado de seguimiento: falló la cotización %s; se reintenta en el siguiente arranque",
                                  fila.get("codigo_cotizacion"), exc_info=True)
                        if seguidos >= MAX_FALLOS_SEGUIDOS:
                            log.error("Volcado de seguimiento: %s fallos seguidos; se detiene", seguidos)
                            detener = True
                            break
                if detener or len(filas) < int(tam_lote):
                    break
            # Señal de cierre (R39): el panel que retira el selector se despliega con pendientes_con_cliente = 0.
            cur = conn.cursor(dictionary=True)
            try:
                estado = contar_estado(cur)
            finally:
                cur.close()
            conn.commit()
            if estado["pendientes_con_cliente"] == 0:
                log.info("Volcado de seguimiento COMPLETO: %s (esta corrida: %s)", estado, resultado)
            else:
                log.warning("Volcado de seguimiento INCOMPLETO: %s (esta corrida: %s)", estado, resultado)
        finally:
            conn.close()
    finally:
        _liberar_candado(conn_candado)
        conn_candado.close()
    return resultado
