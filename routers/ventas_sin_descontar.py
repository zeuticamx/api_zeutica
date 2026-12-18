"""Bandeja y aprobación de ventas de marketplaces sin SKU de inventario."""
import mysql.connector
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictInt, StrictStr

from servicios import ventas_sin_descontar_db as db
from servicios.errores_db import detalle_error_db
from servicios.permisos import (
    NIVEL_DEVELOPER, es_gerencia, get_db_connection, usuario_autenticado,
)

router = APIRouter(tags=["Ventas sin descontar"])


class GrupoSchema(BaseModel):
    origen: StrictStr = Field(min_length=1, max_length=20)
    codigo_origen: StrictStr = Field(max_length=100)
    sku_destino: StrictStr = Field(min_length=1, max_length=100)
    ids: list[StrictInt] = Field(min_length=1, max_length=2000)
    stock_actual: StrictInt | None = None


class EquivalenciaSchema(BaseModel):
    sku_destino: StrictStr = Field(min_length=1, max_length=100)
    multiplicador: StrictInt | None = Field(default=None, ge=1, le=10000)


def _error_db(err, contexto):
    raise HTTPException(status_code=500, detail=detalle_error_db(err, contexto))


def _solo_escritura(usuario):
    if es_gerencia(usuario):
        return
    conn = cur = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT nivel FROM usuarios WHERE nombre_usuario = %s", (usuario,))
        fila = cur.fetchone()
        nivel = str(fila[0]).strip().lower() if fila and fila[0] else ""
    except mysql.connector.Error as err:
        _error_db(err, "No se pudo verificar el permiso de escritura")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()
    if nivel == NIVEL_DEVELOPER:
        raise HTTPException(status_code=403, detail="Tu cuenta tiene permiso de solo lectura")


def _ejecutar(funcion, *args, contexto):
    try:
        return funcion(*args)
    except db.ErrorVentasSinDescontar as err:
        raise HTTPException(status_code=err.status_code, detail=err.detail)
    except mysql.connector.Error as err:
        _error_db(err, contexto)


@router.get("/ventas-sin-descontar")
def listar_ventas_sin_descontar(usuario: str = Depends(usuario_autenticado)):
    return _ejecutar(db.listar_grupos, contexto="No se pudieron cargar las ventas sin descontar")


@router.get("/ventas-sin-descontar/productos")
def buscar_productos(q: str = Query(default="", max_length=100),
                     usuario: str = Depends(usuario_autenticado)):
    return _ejecutar(db.buscar_productos, q, contexto="No se pudieron buscar productos")


@router.get("/ventas-sin-descontar/equivalencias")
def listar_equivalencias(usuario: str = Depends(usuario_autenticado)):
    return _ejecutar(db.listar_equivalencias, contexto="No se pudieron cargar equivalencias")


@router.post("/ventas-sin-descontar/preview")
def previsualizar(payload: GrupoSchema, usuario: str = Depends(usuario_autenticado)):
    return _ejecutar(
        db.previsualizar_grupo, payload.origen, payload.codigo_origen,
        payload.sku_destino, payload.ids,
        contexto="No se pudo calcular la vista previa")


@router.post("/ventas-sin-descontar/aprobar")
async def aprobar(payload: GrupoSchema, usuario: str = Depends(usuario_autenticado)):
    _solo_escritura(usuario)
    resultado = _ejecutar(
        db.aprobar_grupo, payload.origen, payload.codigo_origen,
        payload.sku_destino, payload.ids, usuario, payload.stock_actual,
        contexto="No se pudo aprobar el descuento")
    from servicios import ubicacion_oficina
    await ubicacion_oficina.procesar_cambios(
        resultado.pop("cambios_oficina", []), usuario, "aprobación de venta marketplace")
    return resultado


@router.put("/ventas-sin-descontar/equivalencias/{eq_id}")
def actualizar_equivalencia(eq_id: int, payload: EquivalenciaSchema,
                            usuario: str = Depends(usuario_autenticado)):
    _solo_escritura(usuario)
    return _ejecutar(
        db.actualizar_equivalencia, eq_id, payload.sku_destino,
        payload.multiplicador, usuario,
        contexto="No se pudo actualizar la equivalencia")


@router.delete("/ventas-sin-descontar/equivalencias/{eq_id}")
def desactivar_equivalencia(eq_id: int, usuario: str = Depends(usuario_autenticado)):
    _solo_escritura(usuario)
    return _ejecutar(
        db.desactivar_equivalencia, eq_id, usuario,
        contexto="No se pudo desactivar la equivalencia")
