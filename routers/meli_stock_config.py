# Configuración del job de stock MeLi (página «Stock MeLi», sidebar Comercial).
# Reemplaza las constantes IGNORAR y MULTIPLICADORES de jobs/meli_stock.py: ahora viven en BD
# y se editan desde el panel. Cualquier sesión puede ver y editar (decidido); el usuario de la
# bitácora (mov_reg) sale del token. El job lee la configuración una vez al iniciar cada corrida.
import os
from datetime import datetime
from typing import Any, Optional

import mysql.connector
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from servicios import mov_reg
from servicios.errores_db import detalle_error_db
from jobs import meli_stock
from servicios.permisos import es_gerencia, usuario_autenticado

router = APIRouter(tags=["/meli-stock"], responses={404: {"Mensaje": "No encontrado"}})

load_dotenv()

SECCION = "Stock MeLi"
JOB_ID = "meli_stock"


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME")
    )


def _iso(valor):
    return valor.isoformat() if isinstance(valor, datetime) else None


def _scheduler(request: Request):
    return getattr(request.app.state, "amazon_scheduler", None)


def _info_scheduler(request: Request) -> dict:
    """El job se registra solo si MELI_STOCK_ENABLED=1 en el entorno (apagado maestro de despliegue)."""
    entorno = os.getenv("MELI_STOCK_ENABLED", "1") == "1"
    prox, activo = None, False
    sch = _scheduler(request)
    if sch is not None:
        try:
            job = sch.get_job(JOB_ID)
            activo = job is not None
            nxt = getattr(job, "next_run_time", None) if job else None
            prox = nxt.isoformat() if nxt else None
        except Exception as err:
            print(f"Stock MeLi: no se pudo consultar el scheduler: {err}")
    return {"habilitado_en_entorno": entorno, "scheduler_activo": activo, "proxima_corrida": prox}


def _leer_todo(request: Request) -> dict:
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT habilitado, dry_run, hora, version, actualizado_por, actualizado_en, "
                    "pct_stock, pct_tap, umbral_cambio, minimo_publicar "
                    "FROM meli_stock_config WHERE id = 1")
        cfg = cur.fetchone()
        cur.execute("SELECT i.id_meli, i.nota, i.creado_por, i.creado_en, p.sku "
                    "FROM meli_stock_ignorados i LEFT JOIN publicaciones_meli p ON p.id_meli = i.id_meli "
                    "ORDER BY i.id_meli")
        ignorados = cur.fetchall()
        cur.execute("SELECT m.id_meli, m.multiplicador, m.actualizado_por, m.actualizado_en, p.sku "
                    "FROM meli_stock_multiplicadores m LEFT JOIN publicaciones_meli p ON p.id_meli = m.id_meli "
                    "ORDER BY m.multiplicador, m.id_meli")
        mults = cur.fetchall()
        cur.execute("SELECT p.id_meli, p.sku, pr.nombre, pr.stock_bodega, pr.eliminado, "
                    "CASE WHEN i.id_meli IS NULL THEN 0 ELSE 1 END AS ignorado, m.multiplicador "
                    "FROM publicaciones_meli p "
                    "LEFT JOIN productos pr ON pr.sku = p.sku "
                    "LEFT JOIN meli_stock_ignorados i ON i.id_meli = p.id_meli "
                    "LEFT JOIN meli_stock_multiplicadores m ON m.id_meli = p.id_meli "
                    "ORDER BY p.id_meli")
        publicaciones = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    if not cfg:
        raise HTTPException(status_code=500, detail="Falta la configuración de Stock MeLi en la base de datos")
    lista_ign = [{"id_meli": f["id_meli"], "nota": f.get("nota"), "sku": f.get("sku"),
                  "creado_por": f.get("creado_por"), "creado_en": _iso(f.get("creado_en"))} for f in ignorados]
    lista_mul = [{"id_meli": f["id_meli"], "multiplicador": int(f["multiplicador"]), "sku": f.get("sku"),
                  "actualizado_por": f.get("actualizado_por"), "actualizado_en": _iso(f.get("actualizado_en"))}
                 for f in mults]
    lista_pub = [{
        "id_meli": f["id_meli"],
        "sku": f["sku"],
        "nombre": f.get("nombre"),
        "stock_bodega": None if f.get("stock_bodega") is None else int(f["stock_bodega"]),
        "eliminado": bool(f.get("eliminado") or 0),
        "ignorado": bool(f.get("ignorado") or 0),
        "multiplicador": None if f.get("multiplicador") is None else int(f["multiplicador"]),
    } for f in publicaciones]
    ids_ign = {f["id_meli"] for f in lista_ign}
    return {
        "habilitado": bool(cfg["habilitado"]),
        "dry_run": bool(cfg["dry_run"]),
        "hora": cfg["hora"],
        "version": int(cfg["version"]),
        "actualizado_por": cfg.get("actualizado_por"),
        "actualizado_en": _iso(cfg.get("actualizado_en")),
        "reglas": {k: int(cfg[k]) for k in meli_stock.REGLAS_DEFECTO},
        "reglas_defecto": dict(meli_stock.REGLAS_DEFECTO),
        "ignorados": lista_ign,
        "multiplicadores": lista_mul,
        # Mapeo publicación MeLi → SKU (tabla publicaciones_meli que consulta el job en mapa_db).
        "publicaciones": lista_pub,
        # Ignorado gana sobre multiplicador: estos multiplicadores no se usan mientras sigan ignorados.
        "en_ambas": sorted(ids_ign & {f["id_meli"] for f in lista_mul}),
        "ultimo": meli_stock.LAST_RUN,
        **_info_scheduler(request),
    }


def _a_422(fn, valor):
    try:
        return fn(valor)
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err))


def _publicacion_conocida(cursor, id_meli: str) -> bool:
    cursor.execute("SELECT sku FROM publicaciones_meli WHERE id_meli = %s", (id_meli,))
    return cursor.fetchone() is not None


def _resolver_sku(cursor, valor) -> tuple:
    """(sku_canonico, eliminado, nombre) del catálogo productos; ValueError si no existe.

    El job cruza `productos.sku = publicaciones_meli.sku` de forma exacta, así que se guarda
    el SKU tal como está en `productos` (sin importar mayúsculas/espacios con los que se escribió).
    """
    texto = str(valor or "").strip()
    if not texto:
        raise ValueError("Escribe el SKU del producto")
    if len(texto) > 50:
        raise ValueError("El SKU no puede tener más de 50 caracteres")
    cursor.execute("SELECT sku, nombre, eliminado FROM productos WHERE UPPER(TRIM(sku)) = %s",
                   (texto.upper(),))
    fila = cursor.fetchone()
    if not fila:
        raise ValueError(f"El SKU {texto} no existe en el catálogo de productos")
    return fila["sku"], bool(fila.get("eliminado") or 0), fila.get("nombre")


def _resolver_sku_o_422(cursor, valor) -> tuple:
    try:
        return _resolver_sku(cursor, valor)
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err))


def _aviso_publicacion(cursor, id_meli: str, eliminado: bool):
    avisos = []
    if eliminado:
        avisos.append("El SKU está eliminado del catálogo de productos")
    cursor.execute("SELECT 1 FROM meli_stock_ignorados WHERE id_meli = %s", (id_meli,))
    if cursor.fetchone():
        avisos.append("La publicación está en ignorados: el job no le publicará stock")
    return " · ".join(avisos) or None


class PublicacionIn(BaseModel):
    id_meli: str = Field(min_length=1, max_length=40)
    sku: str = Field(min_length=1, max_length=50)


class SkuIn(BaseModel):
    sku: str = Field(min_length=1, max_length=50)


class LotePublicacionesIn(BaseModel):
    texto: str = Field(min_length=1, max_length=100000)


@router.post("/meli-stock/publicaciones", status_code=201)
async def agregar_publicacion(datos: PublicacionIn, usuario: str = Depends(usuario_autenticado)):
    """Asigna un SKU del catálogo a una publicación de MeLi (mapa que usa el job)."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, datos.id_meli)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        sku, eliminado, nombre = _resolver_sku_o_422(cursor, datos.sku)
        cursor.execute("SELECT sku FROM publicaciones_meli WHERE id_meli = %s", (id_meli,))
        existente = cursor.fetchone()
        if existente:
            conn.rollback()
            raise HTTPException(status_code=409,
                                detail=f"{id_meli} ya está asignada al SKU {existente['sku']}; cámbiala en lugar de agregarla")
        cursor.execute("INSERT INTO publicaciones_meli (sku, id_meli) VALUES (%s, %s)", (sku, id_meli))
        advertencia = _aviso_publicacion(cursor, id_meli, eliminado)
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        if getattr(err, "errno", None) == 1062:
            raise HTTPException(status_code=409, detail=f"{id_meli} ya está asignada a otro SKU")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    mov_reg.registrar_movimiento(usuario, f"Stock MeLi: {id_meli} asignada al SKU {sku}", SECCION)
    return {"id_meli": id_meli, "sku": sku, "nombre": nombre, "advertencia": advertencia}


@router.post("/meli-stock/publicaciones/lote")
async def importar_publicaciones(datos: LotePublicacionesIn, usuario: str = Depends(usuario_autenticado)):
    """Alta masiva: una línea por publicación con 'MLM... SKU' (o 'SKU MLM...').

    No pisa asignaciones existentes: los códigos ya asignados se reportan en `omitidas` con su motivo.
    Las líneas inválidas también se omiten sin abortar el resto.
    """
    lineas = datos.texto.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    validas = [(n, ln.strip()) for n, ln in enumerate(lineas, start=1)
               if ln.strip() and not ln.strip().startswith("#")]
    if not validas:
        raise HTTPException(status_code=422, detail="No hay líneas para importar (los renglones vacíos y los que empiezan con # se ignoran)")
    if len(validas) > meli_stock.MAX_LINEAS_LOTE:
        raise HTTPException(status_code=422,
                            detail=f"Máximo {meli_stock.MAX_LINEAS_LOTE} líneas por importación")
    agregadas, omitidas = [], []
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        for numero, linea in validas:
            try:
                id_meli, sku_texto = meli_stock.parsear_linea_publicacion(linea)
            except ValueError as err:
                omitidas.append({"linea": numero, "texto": linea, "motivo": str(err)})
                continue
            try:
                sku, eliminado, nombre = _resolver_sku(cursor, sku_texto)
            except ValueError as err:
                omitidas.append({"linea": numero, "texto": linea, "motivo": str(err)})
                continue
            cursor.execute("SELECT sku FROM publicaciones_meli WHERE id_meli = %s", (id_meli,))
            existente = cursor.fetchone()
            if existente:
                motivo = (f"{id_meli} ya está asignada al mismo SKU {sku}" if existente["sku"] == sku
                          else f"{id_meli} ya está asignada al SKU {existente['sku']}")
                omitidas.append({"linea": numero, "texto": linea, "motivo": motivo})
                continue
            cursor.execute("INSERT INTO publicaciones_meli (sku, id_meli) VALUES (%s, %s)", (sku, id_meli))
            agregadas.append({"id_meli": id_meli, "sku": sku, "nombre": nombre,
                              "advertencia": _aviso_publicacion(cursor, id_meli, eliminado)})
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    if agregadas:
        mov_reg.registrar_movimiento(
            usuario, f"Stock MeLi: {len(agregadas)} publicación(es) asignada(s) por importación masiva", SECCION)
    return {"agregadas": agregadas, "omitidas": omitidas,
            "resumen": {"lineas": len(validas), "agregadas": len(agregadas), "omitidas": len(omitidas)}}


@router.put("/meli-stock/publicaciones/{id_meli}")
async def guardar_publicacion(id_meli: str, datos: SkuIn, usuario: str = Depends(usuario_autenticado)):
    """Cambia el SKU asignado a una publicación ya mapeada."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, id_meli)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        sku, eliminado, nombre = _resolver_sku_o_422(cursor, datos.sku)
        cursor.execute("SELECT sku FROM publicaciones_meli WHERE id_meli = %s FOR UPDATE", (id_meli,))
        fila = cursor.fetchone()
        if not fila:
            conn.rollback()
            raise HTTPException(status_code=404, detail=f"{id_meli} no tiene SKU asignado")
        anterior = fila["sku"]
        advertencia = _aviso_publicacion(cursor, id_meli, eliminado)
        if anterior != sku:
            cursor.execute("UPDATE publicaciones_meli SET sku = %s WHERE id_meli = %s", (sku, id_meli))
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    if anterior != sku:
        mov_reg.registrar_movimiento(
            usuario, f"Stock MeLi: publicación {id_meli} cambió de SKU {anterior} a {sku}", SECCION)
    return {"id_meli": id_meli, "sku": sku, "nombre": nombre, "advertencia": advertencia,
            "cambio": anterior != sku}


@router.delete("/meli-stock/publicaciones/{id_meli}")
async def quitar_publicacion(id_meli: str, usuario: str = Depends(usuario_autenticado)):
    """Quita la asignación de una publicación (el job la reportará como sin SKU)."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, id_meli)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT sku FROM publicaciones_meli WHERE id_meli = %s", (id_meli,))
        fila = cursor.fetchone()
        if not fila:
            conn.rollback()
            raise HTTPException(status_code=404, detail=f"{id_meli} no tiene SKU asignado")
        cursor.execute("DELETE FROM publicaciones_meli WHERE id_meli = %s", (id_meli,))
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    mov_reg.registrar_movimiento(usuario, f"Stock MeLi: asignación de {id_meli} (SKU {fila['sku']}) quitada", SECCION)
    return {"id_meli": id_meli, "eliminado": True}


@router.get("/meli-stock/config")
async def obtener_config(request: Request, usuario: str = Depends(usuario_autenticado)):
    """Interruptor, dry-run, hora, ignorados, multiplicadores y último run (cualquier sesión)."""
    try:
        return _leer_todo(request)
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))


class ConfigIn(BaseModel):
    habilitado: bool
    dry_run: bool
    hora: str = Field(min_length=1, max_length=10)
    version: int = Field(ge=0)
    # Reglas de publicación (opcionales: un panel viejo que no las manda no las pisa).
    pct_stock: Optional[Any] = None
    pct_tap: Optional[Any] = None
    umbral_cambio: Optional[Any] = None
    minimo_publicar: Optional[Any] = None


def _ahora_mx() -> datetime:
    return datetime.now(meli_stock.CDMX).replace(tzinfo=None, microsecond=0)


@router.put("/meli-stock/config")
async def guardar_config(datos: ConfigIn, request: Request, usuario: str = Depends(usuario_autenticado)):
    """Interruptor del job programado, dry-run, hora y reglas de publicación (porcentajes).
    `version` = la que se leyó (409 si cambió). Cada regla que cambia deja una fila en la auditoría."""
    hora = _a_422(meli_stock.validar_hora, datos.hora)
    nuevas = _a_422(meli_stock.validar_reglas, {k: getattr(datos, k) for k in meli_stock.REGLAS_DEFECTO})
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT hora, pct_stock, pct_tap, umbral_cambio, minimo_publicar "
                       "FROM meli_stock_config WHERE id = 1")
        previa = cursor.fetchone()
        antes = ({k: int(previa[k]) for k in meli_stock.REGLAS_DEFECTO} if previa
                 else dict(meli_stock.REGLAS_DEFECTO))
        reglas = {**antes, **nuevas}
        cursor.execute(
            "UPDATE meli_stock_config SET habilitado = %s, dry_run = %s, hora = %s, "
            "pct_stock = %s, pct_tap = %s, umbral_cambio = %s, minimo_publicar = %s, "
            "version = version + 1, actualizado_por = %s WHERE id = 1 AND version = %s",
            (1 if datos.habilitado else 0, 1 if datos.dry_run else 0, hora,
             reglas["pct_stock"], reglas["pct_tap"], reglas["umbral_cambio"], reglas["minimo_publicar"],
             usuario, datos.version))
        if cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=409, detail="Otra persona cambió la configuración: recarga para ver los valores actuales")
        cambios = [(k, antes[k], reglas[k]) for k in meli_stock.REGLAS_DEFECTO if antes[k] != reglas[k]]
        ahora = _ahora_mx()
        for campo, ant, nuevo in cambios:  # misma transacción que el UPDATE: no hay cambio sin rastro
            cursor.execute(
                "INSERT INTO meli_stock_reglas_auditoria "
                "(usuario, fecha, campo, valor_anterior, valor_nuevo, version_config) VALUES (%s, %s, %s, %s, %s, %s)",
                (usuario, ahora, campo, ant, nuevo, datos.version + 1))
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    # La hora se aplica al momento, sin reiniciar la API (si el job no está registrado, solo se guarda).
    if previa and previa.get("hora") != hora:
        sch = _scheduler(request)
        if sch is not None:
            try:
                sch.reschedule_job(JOB_ID, trigger=meli_stock.crear_trigger(hora))
            except Exception as err:
                print(f"Stock MeLi: no se pudo reprogramar a {hora}: {err}")
    detalle_reglas = "".join(
        f", {meli_stock.ETIQUETAS_REGLAS[k]} {a}→{n}" for k, a, n in cambios)
    mov_reg.registrar_movimiento(
        usuario, f"Stock MeLi: job {'encendido' if datos.habilitado else 'apagado'}, "
                 f"dry-run {'sí' if datos.dry_run else 'no'}, hora {hora}{detalle_reglas}", SECCION)
    return _leer_todo(request)


def _solo_gerencia(usuario: str = Depends(usuario_autenticado)) -> str:
    """Estricto: solo usuarios de USUARIOS_GERENCIA (ni siquiera developer, que en otras rutas puede leer)."""
    if not es_gerencia(usuario):
        raise HTTPException(status_code=403, detail="Solo gerencia puede ver la auditoría de las reglas")
    return usuario


@router.get("/meli-stock/reglas/auditoria")
async def auditoria_reglas(limite: int = Query(100, ge=1, le=500), usuario: str = Depends(_solo_gerencia)):
    """Quién cambió cada porcentaje, cuándo y de qué valor a cuál (las más recientes primero). Solo gerencia."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT id, usuario, fecha, campo, valor_anterior, valor_nuevo, version_config "
            "FROM meli_stock_reglas_auditoria ORDER BY fecha DESC, id DESC LIMIT %s", (limite,))
        filas = cursor.fetchall()
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    return {"datos": [{
        "id": f["id"], "usuario": f["usuario"], "fecha": _iso(f.get("fecha")), "campo": f["campo"],
        "etiqueta": meli_stock.ETIQUETAS_REGLAS.get(f["campo"], f["campo"]),
        "valor_anterior": f.get("valor_anterior"), "valor_nuevo": f["valor_nuevo"],
        "version_config": f.get("version_config")} for f in filas]}


class IgnoradoIn(BaseModel):
    id_meli: str = Field(min_length=1, max_length=40)
    nota: Optional[str] = Field(default=None, max_length=200)


@router.post("/meli-stock/ignorados", status_code=201)
async def agregar_ignorado(datos: IgnoradoIn, usuario: str = Depends(usuario_autenticado)):
    """Marca una publicación como ignorada: el job no le publica stock."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, datos.id_meli)
    nota = (datos.nota or "").strip() or None
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("INSERT IGNORE INTO meli_stock_ignorados (id_meli, nota, creado_por) VALUES (%s, %s, %s)",
                       (id_meli, nota, usuario))
        if cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=409, detail=f"{id_meli} ya está en la lista de ignorados")
        conocida = _publicacion_conocida(cursor, id_meli)
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    mov_reg.registrar_movimiento(usuario, f"Stock MeLi: {id_meli} agregado a ignorados", SECCION)
    return {"id_meli": id_meli, "advertencia": None if conocida else
            "Esa publicación no tiene SKU asignado en el sistema; se guardó de todos modos"}


@router.delete("/meli-stock/ignorados/{id_meli}")
async def quitar_ignorado(id_meli: str, usuario: str = Depends(usuario_autenticado)):
    """Quita una publicación de ignorados: desde la siguiente corrida se le publica stock."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, id_meli)
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM meli_stock_ignorados WHERE id_meli = %s", (id_meli,))
        if cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=404, detail=f"{id_meli} no está en la lista de ignorados")
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    mov_reg.registrar_movimiento(usuario, f"Stock MeLi: {id_meli} quitado de ignorados", SECCION)
    return {"id_meli": id_meli, "eliminado": True}


class MultiplicadorIn(BaseModel):
    multiplicador: Any


@router.put("/meli-stock/multiplicadores/{id_meli}")
async def guardar_multiplicador(id_meli: str, datos: MultiplicadorIn, usuario: str = Depends(usuario_autenticado)):
    """Alta o edición. Un multiplicador de 1 es el valor por defecto, así que equivale a quitarlo."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, id_meli)
    mult = _a_422(meli_stock.validar_multiplicador, datos.multiplicador)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        if mult == 1:
            cursor.execute("DELETE FROM meli_stock_multiplicadores WHERE id_meli = %s", (id_meli,))
            conocida = True
        else:
            cursor.execute(
                "INSERT INTO meli_stock_multiplicadores (id_meli, multiplicador, actualizado_por) VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE multiplicador = VALUES(multiplicador), actualizado_por = VALUES(actualizado_por)",
                (id_meli, mult, usuario))
            conocida = _publicacion_conocida(cursor, id_meli)
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    mov_reg.registrar_movimiento(usuario, f"Stock MeLi: multiplicador de {id_meli} = {mult}", SECCION)
    return {"id_meli": id_meli, "multiplicador": mult,
            "advertencia": None if conocida else "Esa publicación no tiene SKU asignado en el sistema; se guardó de todos modos"}


@router.delete("/meli-stock/multiplicadores/{id_meli}")
async def quitar_multiplicador(id_meli: str, usuario: str = Depends(usuario_autenticado)):
    """Quita el multiplicador: la publicación vuelve a usar 1."""
    id_meli = _a_422(meli_stock.normalizar_id_meli, id_meli)
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM meli_stock_multiplicadores WHERE id_meli = %s", (id_meli,))
        if cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=404, detail=f"{id_meli} no tiene multiplicador")
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos"))
    finally:
        cursor.close()
        conn.close()
    mov_reg.registrar_movimiento(usuario, f"Stock MeLi: multiplicador de {id_meli} quitado", SECCION)
    return {"id_meli": id_meli, "eliminado": True}
