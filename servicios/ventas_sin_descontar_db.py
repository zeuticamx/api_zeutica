"""Persistencia y flujo de aprobación de ventas sin SKU (MeLi/Amazon).

Tablas (se crean en el lifespan):
- ventas_sin_sku_incidencias: una fila por partida que no se pudo descontar.
- ventas_sin_sku_equivalencias: código original de marketplace -> SKU del catálogo.
- ventas_sin_sku_barrido: marca del barrido histórico único.

La aprobación es una transacción con bloqueos: guarda la equivalencia, reclasifica
la(s) partida(s) al SKU destino (fusionando si ya existe una línea de esa venta),
descuenta stock (puede quedar negativo, decisión explícita), mueve Oficina y cierra
las incidencias. No vuelve a descontar si se repite.
"""
import os

import mysql.connector
from dotenv import load_dotenv

from servicios import ventas_sin_descontar_logica as L

load_dotenv()

SECCION_BITACORA = "Ventas sin descontar"


class ErrorVentasSinDescontar(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"), user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"), database=os.getenv("DB_NAME"),
    )


def _texto(valor) -> str:
    if isinstance(valor, (bytes, bytearray)):
        return bytes(valor).decode("utf-8", "replace")
    return str(valor if valor is not None else "")


def _fecha_sql(valor):
    if valor is None:
        return None
    if hasattr(valor, "strftime"):
        return valor.strftime("%Y-%m-%d")
    texto = _texto(valor).strip()
    return texto[:10] if texto else None


def _fecha_iso(valor):
    if valor is None:
        return None
    if hasattr(valor, "isoformat"):
        return valor.isoformat()
    return _texto(valor)


def _leer_filas(cursor) -> list:
    if not hasattr(cursor, "fetchall"):
        return []
    try:
        return cursor.fetchall() or []
    except Exception:
        return []


DDL = [
    """CREATE TABLE IF NOT EXISTS ventas_sin_sku_equivalencias (
        id INT NOT NULL AUTO_INCREMENT,
        origen VARCHAR(20) NOT NULL,
        codigo_origen VARCHAR(100) NOT NULL,
        sku_destino VARCHAR(100) NOT NULL,
        multiplicador INT NOT NULL DEFAULT 1,
        activo TINYINT(1) NOT NULL DEFAULT 1,
        creado_por VARCHAR(100) NULL,
        fecha_creacion DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        actualizado_por VARCHAR(100) NULL,
        fecha_actualizacion DATETIME NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_vsd_equivalencia (origen, codigo_origen),
        KEY idx_vsd_equivalencia_sku (sku_destino)
    )""",
    """CREATE TABLE IF NOT EXISTS ventas_sin_sku_incidencias (
        id BIGINT NOT NULL AUTO_INCREMENT,
        origen VARCHAR(20) NOT NULL,
        id_venta VARCHAR(64) NOT NULL,
        codigo_origen VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        sku_venta VARCHAR(100) NOT NULL DEFAULT '',
        producto VARCHAR(255) NULL,
        unidades INT NOT NULL DEFAULT 0,
        multiplicador INT NOT NULL DEFAULT 1,
        piezas INT NOT NULL DEFAULT 0,
        fecha_venta DATE NULL,
        estado VARCHAR(20) NOT NULL DEFAULT 'pendiente',
        historica TINYINT(1) NOT NULL DEFAULT 0,
        sku_destino VARCHAR(100) NULL,
        resuelto_por VARCHAR(100) NULL,
        fecha_resolucion DATETIME NULL,
        motivo_cancelacion VARCHAR(255) NULL,
        fecha_creada DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        fecha_actualizada DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (id),
        UNIQUE KEY uq_vsd_venta (origen, id_venta, codigo_origen, sku_venta),
        KEY idx_vsd_pendientes (origen, estado, codigo_origen)
    )""",
    """CREATE TABLE IF NOT EXISTS ventas_sin_sku_barrido (
        id TINYINT NOT NULL,
        fecha DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        total INT NOT NULL DEFAULT 0,
        PRIMARY KEY (id)
    )""",
]


def asegurar_tablas_ventas_sin_descontar():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for stmt in DDL:
            cur.execute(stmt)
        conn.commit()
        print("Tablas de ventas sin descontar verificadas/creadas.")
        return True
    finally:
        cur.close()
        conn.close()


# ---------- equivalencias (las usan los jobs) ----------

def cargar_equivalencias(cursor, origen: str) -> dict:
    """{CLAVE_ORIGEN: {sku, multiplicador}} activas para un origen."""
    cursor.execute(
        "SELECT codigo_origen, sku_destino, multiplicador FROM ventas_sin_sku_equivalencias "
        "WHERE origen = %s AND activo = 1", (origen,))
    salida = {}
    for r in cursor.fetchall() or []:
        if isinstance(r, dict):
            codigo, sku, mult = r.get("codigo_origen"), r.get("sku_destino"), r.get("multiplicador")
        else:
            codigo, sku, mult = r[0], r[1], r[2]
        codigo_txt = _texto(codigo).strip()
        sku_txt = _texto(sku).strip()
        if not codigo_txt or not sku_txt:
            continue
        salida[L.clave_equivalencia(codigo_txt)] = {
            "sku": sku_txt,
            "multiplicador": max(1, int(mult or 1)),
        }
    return salida


def cargar_skus_aprobados(cursor, origen: str, id_ventas=None) -> dict:
    """Devuelve el SKU que se aprobó para incidencias de órdenes consultadas.

    Se usa al procesar cancelaciones: aunque después se corrija o desactive la
    equivalencia, la devolución debe usar el SKU al que se reclasificó la venta.
    """
    params = [origen]
    filtro = ""
    ids = sorted({str(x) for x in (id_ventas or []) if x is not None})
    if ids:
        filtro = f" AND id_venta IN ({','.join(['%s'] * len(ids))})"
        params.extend(ids)
    cursor.execute(
        "SELECT id_venta, codigo_origen, sku_destino FROM ventas_sin_sku_incidencias "
        "WHERE origen = %s AND estado = 'aplicada' AND sku_destino IS NOT NULL" + filtro +
        " ORDER BY id",
        params)
    salida = {}
    for fila in cursor.fetchall() or []:
        if isinstance(fila, dict):
            venta, codigo, sku = fila.get("id_venta"), fila.get("codigo_origen"), fila.get("sku_destino")
        else:
            venta, codigo, sku = fila[0], fila[1], fila[2]
        if venta is None or codigo is None or not sku:
            continue
        salida[f"{venta}|{_texto(codigo)}"] = _texto(sku).strip()
    return salida


# ---------- registro de incidencias desde los jobs ----------

def registrar_incidencias(cursor, origen: str, items: list) -> dict:
    """INSERT IGNORE de incidencias dentro de la transacción del job.

    `items`: [{id_venta, codigo_origen, sku_venta, producto, unidades,
               multiplicador, piezas, fecha_venta}] (fechas como texto o date).
    Devuelve insertadas y los códigos originales que abrieron un grupo nuevo.
    """
    if not items:
        return {"insertadas": 0, "grupos_nuevos": []}
    codigos = sorted({_texto(i.get("codigo_origen"))
                      for i in items if i.get("id_venta") is not None})
    if not codigos:
        return {"insertadas": 0, "grupos_nuevos": []}
    marcadores = ",".join(["%s"] * len(codigos))
    cursor.execute(
        f"SELECT DISTINCT codigo_origen FROM ventas_sin_sku_incidencias "
        f"WHERE origen = %s AND estado = 'pendiente' AND BINARY codigo_origen IN ({marcadores})",
        [origen, *codigos])
    ya_pendientes = set()
    for r in _leer_filas(cursor):
        if isinstance(r, dict):
            valor = r.get("codigo_origen")
        else:
            try:
                valor = r[0]
            except (TypeError, IndexError):
                valor = ""
        ya_pendientes.add(_texto(valor))
    insertadas = 0
    codigos_tocados = {}
    for i in items:
        codigo = _texto(i.get("codigo_origen"))
        if not i.get("id_venta"):
            continue
        cursor.execute(
            """INSERT IGNORE INTO ventas_sin_sku_incidencias
               (origen, id_venta, codigo_origen, sku_venta, producto, unidades,
                multiplicador, piezas, fecha_venta, estado, historica)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pendiente',%s)""",
            (origen, str(i["id_venta"]), codigo, _texto(i.get("sku_venta") or codigo)[:100],
             _texto(i.get("producto") or "")[:255], int(i.get("unidades") or 0),
             max(1, int(i.get("multiplicador") or 1)), int(i.get("piezas") or 0),
             _fecha_sql(i.get("fecha_venta")), 1 if i.get("historica") else 0))
        if getattr(cursor, "rowcount", 0):
            insertadas += 1
            codigos_tocados[codigo] = codigo
    grupos_nuevos = sorted((raw for clave, raw in codigos_tocados.items() if clave not in ya_pendientes),
                           key=lambda raw: (raw.upper(), raw))
    return {"insertadas": insertadas, "grupos_nuevos": grupos_nuevos}


def cancelar_incidencias_pendientes(cursor, origen: str, id_venta: str, motivo: str = "",
                                    codigos=None) -> int:
    """Cierra como canceladas las incidencias pendientes de una venta cancelada.

    También marca `estatus='cancelada'` en su partida de ventasRegistro (solo si
    no estaba descontada). Acepta cursores de diccionario o tupla.
    """
    params = [origen, str(id_venta)]
    filtro_codigos = ""
    if codigos is not None:
        lista = (codigos if isinstance(codigos, (list, tuple, set))
                 else [c for c in str(codigos).split(", ") if c])
        lista = [_texto(c) for c in lista if c is not None]
        if lista:
            marcadores = ",".join(["%s"] * len(lista))
            filtro_codigos = f" AND codigo_origen IN ({marcadores})"
            params.extend(lista)
    cursor.execute(
        "SELECT id, id_venta, sku_venta, codigo_origen FROM ventas_sin_sku_incidencias "
        "WHERE origen = %s AND id_venta = %s AND estado = 'pendiente'" + filtro_codigos +
        " FOR UPDATE", params)
    filas = _leer_filas(cursor)
    if not filas:
        return 0
    canceladas = 0
    partidas_actualizadas = set()
    for r in filas:
        if isinstance(r, dict):
            if r.get("id") is None:
                continue
            iid, venta, sku = r.get("id"), r.get("id_venta"), r.get("sku_venta")
        else:
            try:
                if len(r) < 3 or r[0] is None:
                    continue
                iid, venta, sku = r[0], r[1], r[2]
            except (TypeError, IndexError):
                continue
        cursor.execute(
            "UPDATE ventas_sin_sku_incidencias SET estado = 'cancelada', "
            "motivo_cancelacion = %s, fecha_resolucion = NOW() WHERE id = %s AND estado = 'pendiente'",
            ((motivo or "Venta cancelada")[:255], iid))
        canceladas += int(getattr(cursor, "rowcount", 0) or 0)
        clave_partida = (str(venta), _texto(sku).strip()) if sku else None
        if clave_partida and clave_partida not in partidas_actualizadas:
            cursor.execute(
                "UPDATE ventasRegistro SET estatus = 'cancelada', inventario_descontado = 0 "
                "WHERE id_ventas = %s AND sku = %s AND plataforma = %s",
                (str(venta), _texto(sku).strip(), origen))
            partidas_actualizadas.add(clave_partida)
    return canceladas


def sku_destino_incidencia_aplicada(cursor, origen: str, id_venta: str, codigo_origen: str):
    """SKU al que se reasignó una venta aprobada (para cancelaciones posteriores)."""
    try:
        cursor.execute(
            "SELECT sku_destino FROM ventas_sin_sku_incidencias "
            "WHERE origen = %s AND id_venta = %s AND codigo_origen = %s AND estado = 'aplicada' "
            "AND sku_destino IS NOT NULL ORDER BY id DESC LIMIT 1",
            (origen, str(id_venta), _texto(codigo_origen).strip()))
    except Exception:
        return None
    if not hasattr(cursor, "fetchone"):
        return None
    try:
        fila = cursor.fetchone()
    except Exception:
        return None
    if not fila:
        return None
    if isinstance(fila, dict):
        valor = fila.get("sku_destino")
    else:
        try:
            valor = fila[0]
        except (TypeError, IndexError):
            valor = None
    valor = _texto(valor).strip()
    return valor or None


# ---------- barrido histórico único ----------

def ejecutar_barrido_historico_si_falta() -> dict:
    """Mete a la bandeja ventas activas no-Full cuyo SKU no existe hoy en productos.

    Corre una sola vez (marca en ventas_sin_sku_barrido). No descuenta nada: solo
    crea incidencias pendientes para que alguien las revise y apruebe.
    """
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT id FROM ventas_sin_sku_barrido WHERE id = 1 FOR UPDATE")
        if cur.fetchone():
            conn.commit()
            return {"ya_ejecutado": True, "insertadas": 0}
        cur.execute(
            """SELECT v.plataforma, v.id_ventas, v.sku, v.producto, v.cantidad, v.fecha
               FROM ventasRegistro v
               LEFT JOIN productos p ON p.sku = v.sku
               LEFT JOIN ventas_sin_sku_equivalencias e
                 ON e.origen = v.plataforma AND UPPER(TRIM(e.codigo_origen)) = UPPER(TRIM(v.sku))
                AND e.activo = 1
               WHERE v.plataforma IN ('MERCADOLIBRE', 'amazon')
                 AND v.estatus = 'activa'
                 AND COALESCE(v.es_full, 0) = 0
                 AND p.sku IS NULL AND e.id IS NULL
                 AND v.sku IS NOT NULL AND TRIM(v.sku) <> ''
                 AND COALESCE(v.cantidad, 0) > 0""")
        filas = cur.fetchall() or []
        insertadas = 0
        for f in filas:
            codigo = _texto(f.get("sku")).strip()
            piezas = int(f.get("cantidad") or 0)
            if not codigo or piezas <= 0:
                continue
            # En el histórico `cantidad` ya son piezas; se guardan unidades = piezas
            # y multiplicador 1 para que la aprobación no las multiplique otra vez.
            cur.execute(
                """INSERT IGNORE INTO ventas_sin_sku_incidencias
                   (origen, id_venta, codigo_origen, sku_venta, producto, unidades,
                    multiplicador, piezas, fecha_venta, estado, historica)
                   VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,'pendiente',1)""",
                (_texto(f.get("plataforma")), str(f.get("id_ventas")), codigo, codigo,
                 _texto(f.get("producto") or "")[:255], piezas, piezas, _fecha_sql(f.get("fecha"))))
            insertadas += 1 if getattr(cur, "rowcount", 0) else 0
        cur.execute(
            "INSERT IGNORE INTO ventas_sin_sku_barrido (id, fecha, total) VALUES (1, NOW(), %s)",
            (insertadas,))
        conn.commit()
        return {"ya_ejecutado": False, "insertadas": insertadas}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


# ---------- consultas para el panel ----------

def listar_grupos() -> dict:
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            """SELECT id, origen, id_venta, codigo_origen, sku_venta, producto, unidades,
                      multiplicador, piezas, fecha_venta, historica
               FROM ventas_sin_sku_incidencias
               WHERE estado = 'pendiente'
               ORDER BY origen, codigo_origen, fecha_venta, id""")
        return L.armar_grupos(cur.fetchall() or [])
    finally:
        cur.close()
        conn.close()


def buscar_productos(q: str = "", limite: int = 40) -> list:
    q = _texto(q or "").strip()
    limite = max(1, min(int(limite or 40), 100))
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        if q:
            texto = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{texto}%"
            cur.execute(
                """SELECT sku, nombre, COALESCE(stock_bodega, 0) AS stock_bodega
                   FROM productos
                   WHERE eliminado = 0 AND (sku LIKE %s OR nombre LIKE %s)
                   ORDER BY CASE WHEN sku = %s THEN 0 ELSE 1 END, sku LIMIT %s""",
                (like, like, q, limite))
        else:
            cur.execute(
                """SELECT sku, nombre, COALESCE(stock_bodega, 0) AS stock_bodega
                   FROM productos WHERE eliminado = 0 ORDER BY sku LIMIT %s""",
                (limite,))
        return [{"sku": _texto(r.get("sku")), "nombre": _texto(r.get("nombre") or ""),
                 "stock_bodega": int(r.get("stock_bodega") or 0)} for r in (cur.fetchall() or [])]
    finally:
        cur.close()
        conn.close()


def listar_equivalencias() -> list:
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            """SELECT e.id, e.origen, e.codigo_origen, e.sku_destino, e.multiplicador,
                      e.activo, e.creado_por, e.fecha_creacion, e.actualizado_por,
                      e.fecha_actualizacion, p.nombre AS producto_nombre
               FROM ventas_sin_sku_equivalencias e
               LEFT JOIN productos p ON p.sku = e.sku_destino
               WHERE e.activo = 1
               ORDER BY e.origen, e.codigo_origen""")
        out = []
        for r in cur.fetchall() or []:
            out.append({
                "id": r.get("id"), "origen": r.get("origen"),
                "origen_label": L.etiqueta_origen(r.get("origen")),
                "codigo_origen": _texto(r.get("codigo_origen")),
                "sku_destino": _texto(r.get("sku_destino")),
                "producto_nombre": _texto(r.get("producto_nombre") or ""),
                "multiplicador": int(r.get("multiplicador") or 1),
                "creado_por": _texto(r.get("creado_por") or ""),
                "fecha_creacion": _fecha_iso(r.get("fecha_creacion")),
                "actualizado_por": _texto(r.get("actualizado_por") or ""),
                "fecha_actualizacion": _fecha_iso(r.get("fecha_actualizacion")),
            })
        return out
    finally:
        cur.close()
        conn.close()


# ---------- validación y cálculo compartido de aprobación/preview ----------

def _validar_grupo(origen, codigo_origen, ids):
    if not L.origen_valido(origen):
        raise ErrorVentasSinDescontar(422, "Plataforma no válida")
    codigo = _texto(codigo_origen or "")
    try:
        ids_limpios = sorted({int(x) for x in (ids or [])})
    except (TypeError, ValueError):
        raise ErrorVentasSinDescontar(422, "Ids de incidencia no válidos")
    if not ids_limpios:
        raise ErrorVentasSinDescontar(422, "No hay líneas pendientes por aprobar")
    if len(ids_limpios) > 2000:
        raise ErrorVentasSinDescontar(422, "Demasiadas líneas en un solo grupo; divide la aprobación")
    return origen, codigo, ids_limpios


def _multiplicador_grupo(incidencias) -> int:
    """Multiplicador a guardar en la equivalencia: el de una incidencia real (no histórica)."""
    for inc in incidencias:
        if not int(inc.get("historica") or 0):
            return max(1, int(inc.get("multiplicador") or 1))
    if incidencias:
        return L.multiplicador_desde_codigo(
            incidencias[0].get("origen"), incidencias[0].get("codigo_origen"))
    return 1


def _plan_incidencia(cursor, incidencia: dict, sku: str, fijar: bool = False) -> dict:
    """Calcula cómo se aplicaría una incidencia (reclasificar, fusionar o ya es el SKU).

    Si la partida original ya estuviera descontada (`inventario_descontado = 1`),
    no se vuelve a descontar: solo se reclasifica/cierra la incidencia.
    """
    piezas = int(incidencia.get("piezas") or 0)
    if piezas <= 0:
        raise ErrorVentasSinDescontar(422, f"La venta {incidencia.get('id_venta')} no tiene piezas válidas")
    id_venta = _texto(incidencia.get("id_venta") or "")
    origen = _texto(incidencia.get("origen") or "")
    sku_venta = _texto(incidencia.get("sku_venta") or incidencia.get("codigo_origen")).strip()
    sufijo_bloqueo = " FOR UPDATE" if fijar else ""
    cursor.execute(
        """SELECT id, sku, cantidad, precio, inventario_descontado
           FROM ventasRegistro
           WHERE id_ventas = %s AND sku = %s AND plataforma = %s""" + sufijo_bloqueo,
        (id_venta, sku_venta, origen))
    fila = cursor.fetchone()
    if not fila:
        raise ErrorVentasSinDescontar(
            409, f"No se encontró la venta {id_venta} con SKU {sku_venta}; no se aplicó ningún cambio")
    piezas_linea = piezas
    ya_descontada = (not bool(int(incidencia.get("historica") or 0))
                     and int(fila.get("inventario_descontado") or 0) == 1)
    base = 0 if ya_descontada else piezas
    extra = 0
    existente = None
    if _texto(fila.get("sku")).strip() == sku:
        accion = "ya_es_sku"
        a_descontar = base
    else:
        cursor.execute(
            """SELECT id, cantidad, precio, inventario_descontado
               FROM ventasRegistro
               WHERE id_ventas = %s AND sku = %s AND plataforma = %s""" + sufijo_bloqueo,
            (id_venta, sku, origen))
        existente = cursor.fetchone()
        if existente:
            accion = "fusionar"
            extra = 0 if int(existente.get("inventario_descontado") or 0) == 1 \
                else int(existente.get("cantidad") or 0)
            a_descontar = base + extra
        else:
            accion = "reclasificar"
            a_descontar = base
    return {
        "incidencia": incidencia,
        "fila": fila,
        "existente": existente,
        "accion": accion,
        "piezas_linea": piezas_linea,
        "extra": extra,
        "a_descontar": a_descontar,
        "ya_descontada": ya_descontada,
        "id_venta": id_venta,
        "sku_venta": sku_venta,
    }


# ---------- preview ----------

def previsualizar_grupo(origen: str, codigo_origen: str, sku_destino: str, ids: list) -> dict:
    """Vista previa sin escribir: líneas que se tocarían y stock resultante (puede ser negativo)."""
    origen, codigo, ids_limpios = _validar_grupo(origen, codigo_origen, ids)
    sku = _texto(sku_destino or "").strip()
    if not sku:
        raise ErrorVentasSinDescontar(422, "Elige un SKU del catálogo")
    marcadores = ",".join(["%s"] * len(ids_limpios))
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            f"""SELECT * FROM ventas_sin_sku_incidencias
                WHERE id IN ({marcadores}) AND origen = %s AND codigo_origen = %s
                  AND estado = 'pendiente'
                ORDER BY id""",
            [*ids_limpios, origen, codigo])
        incidencias = cur.fetchall() or []
        if len(incidencias) != len(ids_limpios):
            raise ErrorVentasSinDescontar(
                409, "Alguien modificó este grupo antes que tú; recarga e inténtalo de nuevo")
        cur.execute(
            "SELECT sku, nombre, COALESCE(stock_bodega, 0) AS stock_bodega "
            "FROM productos WHERE sku = %s AND eliminado = 0", (sku,))
        prod = cur.fetchone()
        if not prod:
            raise ErrorVentasSinDescontar(422, f"El SKU {sku} no existe o está eliminado")
        cur.execute(
            """SELECT id, codigo_origen, sku_destino, multiplicador
               FROM ventas_sin_sku_equivalencias
               WHERE origen = %s AND activo = 1
                 AND UPPER(TRIM(codigo_origen)) = UPPER(TRIM(%s))""",
            (origen, codigo))
        equivalencia = cur.fetchone()
        lineas = []
        avisos = []
        total_piezas = 0
        total_a_descontar = 0
        for inc in incidencias:
            plan = _plan_incidencia(cur, {**inc, "origen": origen}, sku)
            piezas = int(inc.get("piezas") or 0)
            total_piezas += piezas
            total_a_descontar += plan["a_descontar"]
            if plan["extra"]:
                avisos.append(
                    f"La venta {plan['id_venta']} ya tenía {plan['extra']} piezas sin descontar del SKU "
                    f"{sku}; se descontarán junto con este grupo.")
            lineas.append({
                "id": inc.get("id"),
                "id_venta": plan["id_venta"],
                "producto": _texto(inc.get("producto") or ""),
                "unidades": int(inc.get("unidades") or 0),
                "multiplicador": int(inc.get("multiplicador") or 1),
                "piezas": piezas,
                "fecha_venta": L._fecha_texto(inc.get("fecha_venta")),
                "historica": bool(int(inc.get("historica") or 0)),
                "sku_venta": plan["sku_venta"],
                "accion": plan["accion"],
                "piezas_a_descontar": plan["a_descontar"],
                "existente": None if not plan["existente"] else {
                    "cantidad": int(plan["existente"].get("cantidad") or 0),
                    "inventario_descontado": int(plan["existente"].get("inventario_descontado") or 0),
                },
            })
        stock_actual = int(prod.get("stock_bodega") or 0)
        stock_resultante = stock_actual - total_a_descontar
        return {
            "origen": origen,
            "origen_label": L.etiqueta_origen(origen),
            "codigo_origen": codigo,
            "sku_destino": sku,
            "producto_nombre": _texto(prod.get("nombre") or ""),
            "multiplicador": _multiplicador_grupo(incidencias),
            "equivalencia_actual": None if not equivalencia else {
                "id": equivalencia.get("id"),
                "sku_destino": _texto(equivalencia.get("sku_destino")),
                "multiplicador": int(equivalencia.get("multiplicador") or 1),
            },
            "stock_actual": stock_actual,
            "total_incidencias": len(incidencias),
            "total_piezas": total_piezas,
            "total_a_descontar": total_a_descontar,
            "stock_resultante": stock_resultante,
            "stock_negativo": stock_resultante < 0,
            "lineas": lineas,
            "avisos": avisos,
        }
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()
        conn.close()


# ---------- aprobación ----------

def aprobar_grupo(origen: str, codigo_origen: str, sku_destino: str, ids: list, usuario: str,
                  stock_esperado: int | None = None) -> dict:
    """Liga el código al SKU y aprueba el descuento de las incidencias indicadas.

    Todo o nada. Permite stock_bodega negativo (decisión del usuario al aprobar).
    Devuelve el resultado y `cambios_oficina` para procesar tras el commit.
    """
    from servicios import mov_reg, ubicacion_oficina

    origen, codigo, ids_limpios = _validar_grupo(origen, codigo_origen, ids)
    sku = _texto(sku_destino or "").strip()
    if not sku:
        raise ErrorVentasSinDescontar(422, "Elige un SKU del catálogo")
    marcadores = ",".join(["%s"] * len(ids_limpios))

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    cambios_oficina = []
    avisos = []
    try:
        cur.execute(
            f"""SELECT * FROM ventas_sin_sku_incidencias
                WHERE id IN ({marcadores}) AND origen = %s AND codigo_origen = %s
                  AND estado = 'pendiente'
                ORDER BY id FOR UPDATE""",
            [*ids_limpios, origen, codigo])
        incidencias = cur.fetchall() or []
        if not incidencias:
            raise ErrorVentasSinDescontar(409, "Este grupo ya fue resuelto o cancelado; recarga la bandeja")
        if len(incidencias) != len(ids_limpios):
            # Alguien más resolvió una parte: no aprobamos a medias.
            raise ErrorVentasSinDescontar(409, "Alguien modificó este grupo antes que tú; recarga e inténtalo de nuevo")

        cur.execute(
            "SELECT sku, nombre, COALESCE(stock_bodega, 0) AS stock_bodega, costo_total "
            "FROM productos WHERE sku = %s AND eliminado = 0 FOR UPDATE", (sku,))
        prod = cur.fetchone()
        if not prod:
            raise ErrorVentasSinDescontar(422, f"El SKU {sku} no existe o está eliminado")
        stock_anterior = int(prod.get("stock_bodega") or 0)
        if stock_esperado is not None and stock_anterior != int(stock_esperado):
            raise ErrorVentasSinDescontar(
                409, f"El stock cambió desde la vista previa ({stock_esperado} → {stock_anterior}); "
                     "vuelve a previsualizar antes de aprobar")

        mult = _multiplicador_grupo(incidencias)
        # Si el marketplace no mandó código externo, esta aprobación solo aplica
        # a estas partidas: no hay llave segura que reutilizar para ventas futuras.
        if codigo.strip():
            cur.execute(
                """INSERT INTO ventas_sin_sku_equivalencias
                   (origen, codigo_origen, sku_destino, multiplicador, activo, creado_por, actualizado_por,
                    fecha_actualizacion)
                   VALUES (%s,%s,%s,%s,1,%s,%s,NOW())
                   ON DUPLICATE KEY UPDATE sku_destino = VALUES(sku_destino),
                     multiplicador = VALUES(multiplicador), activo = 1,
                     actualizado_por = VALUES(actualizado_por), fecha_actualizacion = NOW()""",
                (origen, L.clave_equivalencia(codigo), sku, mult, usuario, usuario))

        total_piezas = 0
        total_descontado = 0
        costo = float(prod.get("costo_total") or 0)
        for inc in incidencias:
            plan = _plan_incidencia(cur, {**inc, "origen": origen}, sku, fijar=True)
            fila = plan["fila"]
            existente = plan["existente"]
            piezas = int(inc.get("piezas") or 0)
            if plan["accion"] == "ya_es_sku":
                cur.execute(
                    "UPDATE ventasRegistro SET cantidad = %s, costo_unitario = %s, "
                    "inventario_descontado = 1 WHERE id = %s",
                    (piezas, costo, fila["id"]))
            elif plan["accion"] == "fusionar":
                extra = plan["extra"]
                if extra:
                    avisos.append(
                        f"La venta {plan['id_venta']} ya tenía {extra} piezas sin descontar del SKU {sku}; "
                        "se descontaron junto con este grupo.")
                cur.execute(
                    "UPDATE ventasRegistro SET cantidad = COALESCE(cantidad,0) + %s, "
                    "precio = COALESCE(precio,0) + %s, costo_unitario = %s, inventario_descontado = 1 "
                    "WHERE id = %s",
                    (piezas, fila.get("precio") or 0, costo, existente["id"]))
                cur.execute("DELETE FROM ventasRegistro WHERE id = %s", (fila["id"],))
            else:
                cur.execute(
                    "UPDATE ventasRegistro SET sku = %s, cantidad = %s, costo_unitario = %s, "
                    "inventario_descontado = 1 WHERE id = %s",
                    (sku, piezas, costo, fila["id"]))
            piezas_a_descontar = plan["a_descontar"]
            if piezas_a_descontar > 0:
                cur.execute(
                    "UPDATE productos SET stock_bodega = COALESCE(stock_bodega, 0) - %s WHERE sku = %s",
                    (piezas_a_descontar, sku))
                cambio = ubicacion_oficina.descontar_oficina(cur, sku, piezas_a_descontar)
                if cambio:
                    cambios_oficina.append(cambio)
            elif plan["ya_descontada"]:
                avisos.append(
                    f"La venta {plan['id_venta']} ya estaba descontada; solo se reclasificó y cerró la incidencia.")
            total_descontado += piezas_a_descontar
            total_piezas += piezas

        cur.execute(
            f"""UPDATE ventas_sin_sku_incidencias
                SET estado = 'aplicada', sku_destino = %s, resuelto_por = %s,
                    fecha_resolucion = NOW()
                WHERE id IN ({marcadores})""",
            [sku, usuario, *ids_limpios])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    vinculo = (f"Ligó {L.etiqueta_origen(origen)} '{codigo}' al SKU '{sku}'"
               if codigo.strip() else
               f"Asignó ventas de {L.etiqueta_origen(origen)} sin código externo al SKU '{sku}'")
    texto = (f"{vinculo} y descontó {total_descontado} "
             f"pieza(s) de {len(incidencias)} venta(s)")
    try:
        mov_reg.registrar_movimiento(usuario, texto, SECCION_BITACORA)
    except Exception as err:
        print(f"Ventas sin descontar: falló bitácora: {err}")

    return {
        "origen": origen, "codigo_origen": codigo, "sku_destino": sku,
        "incidencias": len(incidencias), "piezas": total_piezas,
        "piezas_descontadas": total_descontado,
        "stock_anterior": stock_anterior,
        "stock_nuevo": stock_anterior - total_descontado,
        "stock_negativo": (stock_anterior - total_descontado) < 0,
        "avisos": avisos, "cambios_oficina": cambios_oficina,
    }


def actualizar_equivalencia(eq_id: int, sku_destino: str, multiplicador, usuario: str) -> dict:
    from servicios import mov_reg

    sku = _texto(sku_destino or "").strip()
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            "SELECT * FROM ventas_sin_sku_equivalencias WHERE id = %s AND activo = 1 FOR UPDATE",
            (eq_id,))
        actual = cur.fetchone()
        if not actual:
            raise ErrorVentasSinDescontar(404, "Equivalencia no encontrada")
        if multiplicador is None:
            mult = max(1, int(actual.get("multiplicador") or 1))
        else:
            try:
                mult = L.validar_multiplicador(multiplicador)
            except ValueError as err:
                raise ErrorVentasSinDescontar(422, str(err))
        if not sku:
            raise ErrorVentasSinDescontar(422, "Elige un SKU del catálogo")
        cur.execute("SELECT sku FROM productos WHERE sku = %s AND eliminado = 0", (sku,))
        if not cur.fetchone():
            raise ErrorVentasSinDescontar(422, f"El SKU {sku} no existe o está eliminado")
        cur.execute(
            "UPDATE ventas_sin_sku_equivalencias SET sku_destino = %s, multiplicador = %s, "
            "actualizado_por = %s, fecha_actualizacion = NOW() WHERE id = %s",
            (sku, mult, usuario, eq_id))
        conn.commit()
        antes = f"{actual.get('sku_destino')} x{actual.get('multiplicador')}"
        try:
            mov_reg.registrar_movimiento(
                usuario,
                f"Corrigió equivalencia {L.etiqueta_origen(actual.get('origen'))} "
                f"'{actual.get('codigo_origen')}': {antes} -> {sku} x{mult}",
                SECCION_BITACORA)
        except Exception as err:
            print(f"Ventas sin descontar: falló bitácora: {err}")
        return {"id": eq_id, "sku_destino": sku, "multiplicador": mult}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def desactivar_equivalencia(eq_id: int, usuario: str) -> dict:
    from servicios import mov_reg

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            "SELECT * FROM ventas_sin_sku_equivalencias WHERE id = %s AND activo = 1 FOR UPDATE",
            (eq_id,))
        actual = cur.fetchone()
        if not actual:
            raise ErrorVentasSinDescontar(404, "Equivalencia no encontrada")
        cur.execute(
            "UPDATE ventas_sin_sku_equivalencias SET activo = 0, actualizado_por = %s, "
            "fecha_actualizacion = NOW() WHERE id = %s", (usuario, eq_id))
        conn.commit()
        try:
            mov_reg.registrar_movimiento(
                usuario,
                f"Quitó equivalencia {L.etiqueta_origen(actual.get('origen'))} "
                f"'{actual.get('codigo_origen')}' -> {actual.get('sku_destino')}",
                SECCION_BITACORA)
        except Exception as err:
            print(f"Ventas sin descontar: falló bitácora: {err}")
        return {"id": eq_id, "activo": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
