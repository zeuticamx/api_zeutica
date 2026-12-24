# Órdenes de venta (spec 002, T5): consulta y marcas manuales. La orden la crea POST /ventas/registrar.
# Lecturas: cualquier sesión. Marcas: cualquier sesión salvo developer (solo lectura, misma regla que
# puede_operar_cliente del CRM). Usuario de la bitácora = token.
import html
import os
from typing import Optional

import mysql.connector
from dotenv import load_dotenv
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool, StrictInt

from servicios import mov_reg
from servicios.telegram.notificacion import send_telegram_alert
from servicios import ordenes_venta_db as db
from servicios import ordenes_venta_logica as logica
from servicios import ubicacion_oficina
from servicios.errores_db import detalle_error_db
from servicios.pendientes_tiempo_logica import ahora_mx
from servicios.permisos import NIVEL_DEVELOPER, nivel_usuario, requerir_gerencia, usuario_autenticado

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


class SeguimientoEnvio(BaseModel):
    valor: str
    detalle: Optional[str] = None
    version: Optional[StrictInt] = None


@router.patch("/ordenes-venta/{folio}/seguimiento")
def seguimiento_envio(folio: str, datos: SeguimientoEnvio, usuario: str = Depends(usuario_autenticado)):
    """Seguimiento manual del envío (etiqueta; no cambia los filtros automáticos). Misma regla que las marcas:
    developer 403, orden cancelada 409, idempotente. `version` opcional: si no coincide, 409."""
    valor, detalle = _a_422(logica.validar_seguimiento_envio, datos.valor, datos.detalle)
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
        if datos.version is not None and datos.version != int(orden.get("seguimiento_envio_version") or 1):
            conn.rollback()
            raise HTTPException(status_code=409, detail="Alguien modificó el seguimiento antes que tú; recarga la orden")
        plan = logica.plan_seguimiento_envio(
            orden.get("seguimiento_envio"), orden.get("seguimiento_envio_detalle"), valor, detalle, usuario, ahora_mx())
        if plan is not None:
            db.guardar_seguimiento_envio(cursor, folio, plan)
            conn.commit()
            texto = logica.seguimiento_envio_de({"seguimiento_envio": valor, "seguimiento_envio_detalle": detalle})["texto"]
            extra = f": {detalle}" if detalle else ""
            mov_reg.registrar_movimiento(
                usuario, f"Cambió el seguimiento del envío de la orden {folio} a «{texto}»{extra}", "Ventas")
        else:
            conn.rollback()
        actual = db.obtener_orden(cursor, folio)
        return db.armar_ordenes(cursor, [actual], detalle=True)[0]
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al actualizar el seguimiento"))
    finally:
        cursor.close()
        conn.close()


class FacturaOrden(BaseModel):
    # `factura` es obligatoria en el cuerpo (null o vacía = quitar la relación): un `{}` no debe borrar nada.
    factura: Optional[str] = Field(...)
    metodo_pago: Optional[str] = None
    fecha_pago: Optional[str] = None


async def _avisar_factura(folio: str, factura: str, codigo, metodo, fecha, usuario: str, partidas: int):
    """Telegram + campana, después del commit; un fallo aquí no afecta lo ya guardado."""
    try:
        mensaje = (
            f"🧾 <b>Factura vinculada a orden de venta</b>\n\n"
            f"• <b>Orden:</b> <code>{html.escape(folio)}</code>\n"
            f"• <b>Factura:</b> {html.escape(factura)}\n"
            + (f"• <b>Cotización:</b> <code>{html.escape(str(codigo))}</code>\n" if codigo else "")
            + f"• <b>Método de pago:</b> {html.escape(str(metodo or '—'))}\n"
            f"• <b>Fecha de pago:</b> {html.escape(str(fecha or '—'))}\n"
            f"• <b>Usuario:</b> {html.escape(usuario)}\n"
            f"• <b>Partidas marcadas facturadas:</b> {partidas}"
        )
        await send_telegram_alert(mensaje)
    except Exception as err:
        print(f"Factura {factura} vinculada a {folio}, pero falló el aviso de Telegram: {err}")
    try:
        from servicios import notificaciones_service
        await notificaciones_service.crear_y_notificar_todos(
            f"Factura {factura} vinculada",
            f"Orden {folio} vinculada a la factura {factura} por {usuario}.",
            "info")
    except Exception as err:
        print(f"Factura {factura} vinculada a {folio}, pero falló persistir la notificación: {err}")


@router.patch("/ordenes-venta/{folio}/factura")
def relacionar_factura(folio: str, datos: FacturaOrden, tareas: BackgroundTasks,
                       usuario: str = Depends(usuario_autenticado)):
    """Relaciona (o quita) la factura de la orden: marca todas las partidas de la venta y, si es la orden
    principal de una cotización no cancelada, copia factura/método/fecha a la cotización. Misma regla que las
    marcas: developer 403, orden cancelada 409, 404, idempotente. Sin factura se quita; y se baja la marca
    «Factura enviada» (ya no hay factura que enviar)."""
    factura, metodo, fecha = _a_422(logica.validar_factura, datos.factura, datos.metodo_pago, datos.fecha_pago)
    if nivel_usuario(usuario) == NIVEL_DEVELOPER:
        raise HTTPException(status_code=403, detail="Developer solo puede consultar; no puede cambiar órdenes de venta")
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        previa = db.obtener_orden(cursor, folio)
        if previa is None:
            raise HTTPException(status_code=404, detail="La orden de venta no existe")
        codigo = previa.get("cotizacion_codigo")
        # Orden de bloqueo: cotización primero y luego la orden (igual que «reabrir»).
        cot = db.bloquear_cotizacion(cursor, codigo) if codigo else None
        orden = db.obtener_orden(cursor, folio, bloquear=True)
        if orden is None:
            conn.rollback()
            raise HTTPException(status_code=404, detail="La orden de venta no existe")
        folio = orden["folio"]
        partidas = db.datos_relacionados(cursor, [orden])["partidas"].get(str(orden["id_ventas"]).strip(), [])
        if logica.estado_orden(p.get("estatus") for p in partidas) != "activa":
            conn.rollback()
            raise HTTPException(status_code=409, detail=f"La orden {folio} está cancelada; no se puede modificar")
        es_principal = False
        if cot is not None and not cot.get("cancelada"):
            hermanas = db.armar_ordenes(cursor, db.ordenes_de_cotizacion(cursor, codigo))
            principal = logica.orden_principal(hermanas)
            es_principal = bool(principal) and principal.get("folio") == folio
        plan = logica.plan_factura(partidas, factura, metodo, fecha, cot, es_principal, orden.get("factura_enviada"))
        if plan is not None:
            db.guardar_factura(cursor, orden["id_ventas"], plan, codigo)
            if plan["bajar_enviada"]:
                db.guardar_marca(cursor, folio, "factura_enviada", logica.plan_marca(True, False, usuario, ahora_mx()))
            conn.commit()
            if factura:
                mov_reg.registrar_movimiento(usuario, f"Vinculó la factura {factura} a la orden {folio}", "Ventas")
                tareas.add_task(_avisar_factura, folio, factura, codigo if plan["toca_cotizacion"] else None,
                                metodo, fecha, usuario, len(partidas))
            else:
                mov_reg.registrar_movimiento(usuario, f"Quitó la factura de la orden {folio}", "Ventas")
        else:
            conn.rollback()  # libera los candados sin cambios
        actual = db.obtener_orden(cursor, folio)
        return db.armar_ordenes(cursor, [actual], detalle=True)[0]
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al relacionar la factura"))
    finally:
        cursor.close()
        conn.close()


@router.get("/ordenes-venta/{folio}/firma")
def firma_de_la_orden(folio: str, usuario: str = Depends(usuario_autenticado)):
    """Firma (PNG en base64) de la cotización de la orden, para «Ver firma». Se pide aparte porque pesa."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        orden = db.obtener_orden(cursor, folio)
        if orden is None:
            raise HTTPException(status_code=404, detail="La orden de venta no existe")
        codigo = orden.get("cotizacion_codigo")
        return {"codigo": codigo, "firma_base64": db.firma_de_cotizacion(cursor, codigo) if codigo else None}
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al consultar la firma"))
    finally:
        cursor.close()
        conn.close()


@router.patch("/ordenes-venta/{folio}/entregada-mostrador")
def entregada_mostrador(folio: str, datos: Marca, usuario: str = Depends(usuario_autenticado)):
    return _aplicar_marca(folio, "entregada_mostrador", "Entregada en mostrador", datos.valor, usuario)


@router.patch("/ordenes-venta/{folio}/despachado")
def despachado(folio: str, datos: Marca, usuario: str = Depends(usuario_autenticado)):
    return _aplicar_marca(folio, "despachado", "Despachado", datos.valor, usuario)


# ---------- Cancelar la venta de una orden (solo gerencia) ----------

class CancelacionVenta(BaseModel):
    motivo: Optional[str] = None


async def _avisar_cancelacion(folio: str, id_ventas, cliente, total, motivo, usuario: str, guias_activas: int):
    """Telegram + campana, después del commit; un fallo aquí no afecta lo ya cancelado."""
    try:
        mensaje = (
            f"🚫 <b>Venta cancelada</b>\n\n"
            f"• <b>Orden:</b> <code>{html.escape(folio)}</code>\n"
            f"• <b>Venta:</b> {html.escape(str(id_ventas))}\n"
            f"• <b>Cliente:</b> {html.escape(str(cliente or '—'))}\n"
            f"• <b>Total:</b> ${float(total or 0):,.2f}\n"
            f"• <b>Motivo:</b> {html.escape(str(motivo or '—'))}\n"
            f"• <b>Usuario:</b> {html.escape(usuario)}\n"
            + (f"• <b>Guías activas sin cancelar:</b> {guias_activas}" if guias_activas else "")
        )
        await send_telegram_alert(mensaje)
    except Exception as err:
        print(f"Venta de {folio} cancelada, pero falló el aviso de Telegram: {err}")
    try:
        from servicios import notificaciones_service
        await notificaciones_service.crear_y_notificar_todos(
            "Venta cancelada",
            f"Orden {folio} cancelada por {usuario}." + (f" Motivo: {motivo}" if motivo else ""),
            "warn")
    except Exception as err:
        print(f"Venta de {folio} cancelada, pero falló persistir la notificación: {err}")


@router.post("/ordenes-venta/{folio}/cancelar")
async def cancelar_venta(folio: str, datos: CancelacionVenta, tareas: BackgroundTasks,
                         usuario: str = Depends(requerir_gerencia)):
    """Cancela la venta de una orden (solo gerencia; developer y ventas reciben 403).

    Es definitiva: pone todas las partidas activas en `cancelada`, repone `productos.stock_bodega` y la
    tarjeta «Oficina», borra la comisión de la venta y guarda el rastro en `ventas_cancelaciones`.
    Se bloquea (409) si ya está cancelada, si tiene factura relacionada o si tiene abonos. La cotización
    de origen sigue vendida (para revenderla, gerencia usa «Reabrir»). Las guías de Skydropx no se cancelan:
    solo se avisa. El usuario sale del token.
    """
    motivo = _a_422(logica.normalizar_motivo, datos.motivo)
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cambios_oficina = []
    try:
        orden = db.obtener_orden(cursor, folio, bloquear=True)
        if orden is None:
            conn.rollback()
            raise HTTPException(status_code=404, detail="La orden de venta no existe")
        folio = orden["folio"]
        id_ventas = str(orden["id_ventas"]).strip()
        partidas = db.bloquear_partidas(cursor, id_ventas)
        estado = logica.estado_orden(p.get("estatus") for p in partidas)
        con_abonos = db.hay_abonos(cursor, id_ventas)
        bloqueo = logica.motivo_no_cancelable(estado, logica.tiene_factura(partidas), con_abonos)
        if bloqueo:
            conn.rollback()
            raise HTTPException(status_code=409, detail=f"{bloqueo} (orden {folio})")

        movimientos = logica.piezas_por_sku(partidas)
        sin_producto = db.devolver_stock(cursor, movimientos)
        for m in movimientos:
            if m["sku"] in sin_producto:
                continue  # sin fila en `productos`: no se crea una tarjeta Oficina huérfana
            cambios_oficina.append(ubicacion_oficina.reponer_oficina(cursor, m["sku"], m["cantidad"]))
        db.cancelar_partidas(cursor, id_ventas, usuario, motivo, ahora_mx())
        db.borrar_comision(cursor, id_ventas)
        conn.commit()

        actual = db.obtener_orden(cursor, folio)
        resultado = db.armar_ordenes(cursor, [actual], detalle=True)[0]
    except HTTPException:
        raise
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error de base de datos al cancelar la venta"))
    finally:
        cursor.close()
        conn.close()

    try:
        mov_reg.registrar_movimiento(
            usuario, f"Canceló la venta '{id_ventas}' (orden {folio})" + (f": {motivo}" if motivo else ""), "Ventas")
    except Exception as err:
        print(f"Venta de {folio} cancelada, pero falló la bitácora: {err}")

    await ubicacion_oficina.procesar_cambios(cambios_oficina, usuario, "cancelación de venta")

    guias_activas = len(logica.guias_activas(resultado.get("guias") or []))
    avisos = []
    if guias_activas:
        avisos.append(f"La cancelación no cancela las {guias_activas} guía(s) de Skydropx ya generadas.")
    if sin_producto:
        avisos.append(f"No se encontró el producto de: {', '.join(sin_producto)}; el stock no se repuso.")
    resultado["avisos"] = avisos

    tareas.add_task(_avisar_cancelacion, folio, id_ventas, resultado.get("cliente"), resultado.get("total"),
                    motivo, usuario, guias_activas)
    return resultado
