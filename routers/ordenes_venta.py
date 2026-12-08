# Órdenes de venta (spec 002, T5): consulta y marcas manuales. La orden la crea POST /ventas/registrar.
# Lecturas: cualquier sesión. Marcas: cualquier sesión salvo developer (solo lectura, misma regla que
# puede_operar_cliente del CRM). Usuario de la bitácora = token.
import os

import mysql.connector
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, StrictBool

from servicios import mov_reg
from servicios import ordenes_venta_db as db
from servicios import ordenes_venta_logica as logica
from servicios.errores_db import detalle_error_db
from servicios.pendientes_tiempo_logica import ahora_mx
from servicios.permisos import NIVEL_DEVELOPER, nivel_usuario, usuario_autenticado

load_dotenv()

router = APIRouter(tags=["Órdenes de venta"])


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
    )


class Marca(BaseModel):
    valor: StrictBool


def _a_422(fn, *args):
    try:
        return fn(*args)
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err))


@router.get("/ordenes-venta")
def listar(
    filtro: str = "todas",
    q: str = "",
    limite: int = Query(logica.LIMITE_DEFECTO),
    offset: int = Query(0),
    usuario: str = Depends(usuario_autenticado),
):
    filtro = _a_422(logica.validar_filtro, filtro)
    texto = _a_422(logica.validar_busqueda, q)
    limite, offset = _a_422(logica.validar_paginacion, limite, offset)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        total = db.contar_ordenes(cursor, filtro, texto)
        conteos = db.conteos_filtros(cursor)
        filas = db.listar_ordenes(cursor, filtro, texto, limite, offset)
        ordenes = db.armar_ordenes(cursor, filas)
        return {"total": total, "limite": limite, "offset": offset, "conteos": conteos, "ordenes": ordenes}
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al listar órdenes de venta"))
    finally:
        cursor.close()
        conn.close()


# Va antes de /ordenes-venta/{folio} para que «por-cotizacion» no se tome como folio.
@router.get("/ordenes-venta/por-cotizacion/{codigo}")
def por_cotizacion(codigo: str, usuario: str = Depends(usuario_autenticado)):
    folio_cot = logica.normalizar_folio_cotizacion(codigo)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        filas = db.ordenes_de_cotizacion(cursor, folio_cot) if folio_cot else []
        ordenes = db.armar_ordenes(cursor, filas, detalle=True)
        principal = logica.orden_principal(ordenes)
        if principal is None:
            raise HTTPException(status_code=404, detail="Esa cotización no tiene orden de venta")
        return principal
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al consultar la orden"))
    finally:
        cursor.close()
        conn.close()


@router.get("/ordenes-venta/{folio}")
def detalle(folio: str, usuario: str = Depends(usuario_autenticado)):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        orden = db.obtener_orden(cursor, folio)
        if orden is None:
            raise HTTPException(status_code=404, detail="La orden de venta no existe")
        return db.armar_ordenes(cursor, [orden], detalle=True)[0]
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al consultar la orden"))
    finally:
        cursor.close()
        conn.close()


def _aplicar_marca(folio: str, campo: str, nombre: str, valor: bool, usuario: str):
    if nivel_usuario(usuario) == NIVEL_DEVELOPER:
        raise HTTPException(status_code=403, detail="Developer solo puede consultar; no puede cambiar órdenes de venta")
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        orden = db.obtener_orden(cursor, folio, bloquear=True)
        if orden is None:
            conn.rollback()
            raise HTTPException(status_code=404, detail="La orden de venta no existe")
        folio = orden["folio"]
        partidas = db.datos_relacionados(cursor, [orden])["partidas"].get(str(orden["id_ventas"]).strip(), [])
        if logica.estado_orden(p.get("estatus") for p in partidas) != "activa":
            conn.rollback()
            raise HTTPException(status_code=409, detail=f"La orden {folio} está cancelada; no se puede modificar")
        marca = logica.plan_marca(orden.get(campo), valor, usuario, ahora_mx())
        if marca is not None:
            if campo == "factura_enviada" and valor and not logica.estado_factura_orden(partidas)["folio"]:
                conn.rollback()
                raise HTTPException(status_code=409, detail=f"La orden {folio} no tiene factura vinculada")
            db.guardar_marca(cursor, folio, campo, marca)
            conn.commit()
            mov_reg.registrar_movimiento(
                usuario, f"{'Marcó' if valor else 'Quitó la marca de'} «{nombre}» en la orden {folio}", "Ventas")
        else:
            conn.rollback()  # libera el candado sin cambios
        actual = db.obtener_orden(cursor, folio)
        return db.armar_ordenes(cursor, [actual], detalle=True)[0]
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al actualizar la orden"))
    finally:
        cursor.close()
        conn.close()


@router.patch("/ordenes-venta/{folio}/factura-enviada")
def factura_enviada(folio: str, datos: Marca, usuario: str = Depends(usuario_autenticado)):
    return _aplicar_marca(folio, "factura_enviada", "Factura enviada al cliente", datos.valor, usuario)


@router.patch("/ordenes-venta/{folio}/entregada-mostrador")
def entregada_mostrador(folio: str, datos: Marca, usuario: str = Depends(usuario_autenticado)):
    return _aplicar_marca(folio, "entregada_mostrador", "Entregada en mostrador", datos.valor, usuario)
