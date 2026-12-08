import mysql.connector, html, asyncio
from pydantic import BaseModel, Field, StrictInt
from fastapi import APIRouter, Depends, HTTPException
from typing import List
from decimal import Decimal
import datetime
import os
from servicios import mov_reg
from dotenv import load_dotenv
from typing import Optional
from servicios.cotizacion_service import generar_nuevo_codigo, guardar_cotizacion_db, validar_cliente_id
from servicios.telegram.notificacion import send_telegram_alert #notificaciones a telegram
from servicios.errores_db import detalle_error_db
from servicios import cotizacion_cancelacion as cancelacion
from servicios import cotizacion_seguimiento as seguimiento_cat
from servicios import skydropx_envios
from servicios.permisos import usuario_autenticado, es_gerencia, requerir_gerencia
from servicios import ordenes_venta_db
from servicios import cotizacion_seguimiento_volcado as seguimiento_volcado
from servicios import ordenes_venta_logica
from routers.crm import hoy_mx

router =APIRouter(tags=["/cotizaciones"],responses={404: {"Mensaje":"No encontrado"}})
load_dotenv() # Cargar credenciales .env

# Configuración de la conexión
def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME")
    )

from pydantic import BaseModel # Bases clase para recibir la informacion de pdf
from typing import List

class ItemCotizacion(BaseModel):
    sku: str
    nombre_producto: str
    cantidad: int
    precio_unitario: float
    total_linea: float

class CotizacionSchema(BaseModel):
    codigo_cotizacion: str
    empresa: str
    atencion: str    
    email: str
    domicilio: Optional[str] = None
    telefono: str
    subtotal: float
    iva: float    
    total: float
    costo_envio: float  # Cambié de int a float para aceptar decimales
    forma_pago: str
    comentarios: str
    usuario: str
    pdf: str
    # Cliente del catálogo al que se liga la cotización (opcional; entero >= 1 que exista).
    cliente_id: Optional[StrictInt] = Field(default=None, ge=1)
    items: List[ItemCotizacion]

# Creamos el "molde" para los datos que enviará el frontend
class VinculoFactura(BaseModel):
    id: int
    codigo_cotizacion: str  
    relacion_factura: Optional[str] = None
    metodo_pago: Optional[str] = None
    fecha_pago: Optional[str] = None
    usuario: str

@router.get("/cotizaciones/nuevo-codigo")
async def obtener_nuevo_codigo():
    """
    Consulta las cotizaciones registradas para asignar nuevo codigo a la cotizacion siguiente.
    """
    connection = get_db_connection()
    try:
        # La lógica del consecutivo vive en el servicio de raíz para
        # reutilizarla también en /genera-cotizacion.
        nuevo_codigo = generar_nuevo_codigo(connection)
        return {"nuevo_codigo": nuevo_codigo}
    except mysql.connector.Error as err:
        print(f"Error BD en nuevo-codigo: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    finally:
        connection.close()


@router.get("/cotizaciones/seguimiento-volcado/estado")
async def estado_volcado_seguimiento(usuario: str = Depends(requerir_gerencia)):
    """Señal de que terminó el volcado del seguimiento anterior al CRM (spec 002, R39). Solo gerencia
    (developer puede leer). El panel que retira el selector se despliega con pendientes_con_cliente = 0."""
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            estado = seguimiento_volcado.contar_estado(cursor)
        connection.commit()  # cierra el snapshot REPEATABLE READ
        return estado
    except mysql.connector.Error as err:
        connection.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    finally:
        connection.close()


@router.get("/complemento-pago/{codigo_cotizacion}")
async def obtener_complemento_pago(codigo_cotizacion: str):
    """
    Obtiene el complemento de pago para una cotización específica.
    """
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute("SELECT * FROM complemento_pago WHERE id_cot = %s", (codigo_cotizacion,))
            # Una cotización puede tener varios complementos: siempre devolvemos lista
            # (vacía si no hay), para que el front no tenga que tratar el 404 como caso normal.
            return cursor.fetchall()

    # 1. Atrapamos explícitamente las HTTPExceptions y las re-lanzamos sin modificar
    except HTTPException:
        raise

    # 2. Atrapamos cualquier otro error inesperado (fallos en la BD, etc.) como 500
    except Exception as e:
        print(f"Error al obtener complemento de pago: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error interno del servidor"))
    
    finally:
        connection.close()

@router.post("/cotizaciones/guardar")
async def guardar_cotizacion(cot: CotizacionSchema):
    """
    Registra la cotizacion en la tabla cotizaciones de DB.
    """
    connection = get_db_connection()
    try:
        validar_cliente_id(connection, cot.cliente_id)

        # El INSERT vive en el servicio de raíz para reutilizarlo también
        # en /genera-cotizacion.
        cotizacion_id = guardar_cotizacion_db(connection, cot)

        mov_reg.registrar_movimiento(cot.usuario, f"Registró una nueva cotización: {cot.codigo_cotizacion}", "Cotizaciones")

        # Enviamos notificación a Telegram
        empresa_safe = html.escape(str(cot.empresa))
        usuario_safe = html.escape(str(cot.usuario))
        codigo_safe = html.escape(str(cot.codigo_cotizacion))

        message = (
            f"📋 <b>Nueva cotización generada</b>\n\n"
            f"• <b>Código:</b> <code>{codigo_safe}</code>\n"
            f"• <b>Cliente:</b> {empresa_safe}\n"
            f"• <b>Total:</b> <b>${cot.total:,.2f}</b>\n"
            f"• <b>Usuario:</b> {usuario_safe}"
        )
        asyncio.create_task(send_telegram_alert(message))

        return {"status": "success", "id": cotizacion_id}

    except HTTPException:
        raise

    except mysql.connector.Error as err:
        connection.rollback()
        print(f"Error BD al guardar cotización: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    
    except Exception as e:
        connection.rollback()
        print(f"Error inesperado: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error interno del servidor"))
    
    finally:
        connection.close()

def _agregar_proxima_accion(cursor, cotizaciones: list, hoy) -> None:
    """Agrega proxima_accion / proxima_fecha / proxima_vencida a cada cotización según los
    seguimientos abiertos que apuntan a su folio (crm_interacciones.cotizacion_codigo).
    Si la consulta falla (p. ej. columna aún no migrada) no rompe el listado: queda sin próxima acción."""
    por_folio = {}
    try:
        cursor.execute(
            "SELECT id, cotizacion_codigo, fecha, proxima_accion, proxima_fecha, seguimiento_cerrado "
            "FROM crm_interacciones WHERE cotizacion_codigo IS NOT NULL AND eliminado = 0 "
            "AND seguimiento_cerrado = 0 AND proxima_fecha IS NOT NULL"
        )
        for f in cursor.fetchall() or []:
            por_folio.setdefault(f["cotizacion_codigo"], []).append(f)
    except mysql.connector.Error as err:
        print(f"No se pudo leer la próxima acción de las cotizaciones: {err}")
    for cot in cotizaciones:
        prox = ordenes_venta_logica.proxima_accion(por_folio.get(cot["codigo_cotizacion"], []), hoy)
        cot["proxima_accion"] = prox["proxima_accion"] if prox else None
        cot["proxima_fecha"] = str(prox["proxima_fecha"]) if prox else None
        cot["proxima_vencida"] = bool(prox["vencida"]) if prox else False


@router.get("/consulta/cotizacion")
async def consulta_cotizacion():
    """
    Dependencia para consultar cotizaciones con sus items agrupados.
    """
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            # Agregamos c.id al SELECT para poder usarlo en Python
            cursor.execute("""
                SELECT
                    c.id,
                    c.codigo_cotizacion,
                    c.relacion_factura,
                    c.metodo_pago,
                    c.forma_pago,
                    c.fecha_pago,
                    c.empresa,
                    c.fecha,
                    c.subtotal,
                    c.total,
                    c.firma_envio,
                    c.vendido,
                    c.seguimiento,
                    c.seguimiento_otros,
                    c.fecha_vencimiento,
                    c.usuario,
                    c.cliente_id,
                    COALESCE(c.cancelada, 0) AS cancelada,
                    c.fecha_cancelada,
                    c.cancelada_por,
                    c.motivo_cancelacion,
                    i.nombre_producto
                FROM cotizaciones c
                JOIN cotizacion_items i ON c.id = i.cotizacion_id
                ORDER BY c.codigo_cotizacion DESC;
            """)
            
            # CORREGIDO: Un solo fetchall trae toda la información combinada
            filas_combinadas = cursor.fetchall()

            if not filas_combinadas:
                raise HTTPException(status_code=404, detail="No se encontraron cotizaciones")

            # Estructura para agrupar los ítems dentro de su cotización correspondiente
            cotizaciones_acumuladas = {} 

            for fila in filas_combinadas: 
                id_cotizacion = fila["id"]
                
                # Si es la primera vez que vemos esta cotización, creamos su base
                if id_cotizacion not in cotizaciones_acumuladas:
                    cotizaciones_acumuladas[id_cotizacion] = {
                        "id": id_cotizacion,
                        "codigo_cotizacion": fila["codigo_cotizacion"],
                        "relacion_factura": fila["relacion_factura"],
                        "metodo_pago": fila["metodo_pago"],
                        "forma_pago": fila["forma_pago"],
                        "fecha_pago": str(fila["fecha_pago"]) if isinstance(fila["fecha_pago"], (datetime.date, datetime.datetime)) else fila["fecha_pago"],
                        "firma_envio": fila["firma_envio"],
                        "vendido": fila["vendido"],
                        "seguimiento": fila["seguimiento"],
                        "seguimiento_otros": fila.get("seguimiento_otros"),
                        # Se devuelve sin filtrar por fecha: el panel decide que
                        # mostrar con sus pestañas Vigentes / Vencidas / Todas.
                        "fecha_vencimiento": str(fila["fecha_vencimiento"]) if isinstance(fila["fecha_vencimiento"], (datetime.date, datetime.datetime)) else fila["fecha_vencimiento"],
                        "usuario": fila["usuario"],
                        "cliente_id": fila.get("cliente_id"),
                        "cancelada": int(fila["cancelada"] or 0),
                        "fecha_cancelada": str(fila["fecha_cancelada"]) if fila["fecha_cancelada"] else None,
                        "cancelada_por": fila["cancelada_por"],
                        "motivo_cancelacion": fila["motivo_cancelacion"],
                        "empresa": fila["empresa"],
                        "fecha": str(fila["fecha"]) if isinstance(fila["fecha"], (datetime.date, datetime.datetime)) else fila["fecha"],
                        "subtotal": str(fila["subtotal"]) if isinstance(fila["subtotal"], Decimal) else fila["subtotal"],
                        "total": str(fila["total"]) if isinstance(fila["total"], Decimal) else fila["total"],
                        "items": [] # Lista vacía lista para recibir sus productos
                    }
                
                # Extraemos el ítem y lo metemos a la lista de esa cotización
                if fila["nombre_producto"]:
                    cotizaciones_acumuladas[id_cotizacion]["items"].append({
                        "nombre_producto": fila["nombre_producto"]
                    })

            # Convertimos el diccionario acumulador en una lista limpia para retornar como JSON
            lista_final = list(cotizaciones_acumuladas.values())
            _agregar_proxima_accion(cursor, lista_final, hoy_mx())

            return {"cotizaciones": lista_final}

    except Exception as e:
        print(f"Error detectado: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error en BD"))
    finally:
        connection.close()

@router.post("/relacionFactura")
async def vincular_factura(vinculos: List[VinculoFactura]):
    """
    Registra la relacion de cotizacion a factura realizada para vincular pago.
    """
    connection = get_db_connection()
    ventas_marcadas = {}  # codigo_cotizacion -> filas de ventasRegistro actualizadas
    try:
        with connection.cursor() as cursor:
            # Recorremos cada cotización modificada que llegó desde frontend
            for v in vinculos:
                cursor.execute("SELECT relacion_factura, COALESCE(cancelada, 0) FROM cotizaciones WHERE codigo_cotizacion = %s FOR UPDATE",
                               (v.codigo_cotizacion,))
                previa = cursor.fetchall()
                # Una cotización cancelada no se factura ni se le quita la factura: 409 y no se
                # guarda nada del lote (el rollback deshace los vínculos anteriores).
                if previa and previa[0][1]:
                    raise HTTPException(status_code=409, detail=cancelacion.mensaje_cancelada(v.codigo_cotizacion))
                factura_previa = str((previa[0][0] if previa else None) or "").strip() or None

                # Actualizamos el registro.
                sql = "UPDATE cotizaciones SET relacion_factura = %s, metodo_pago = %s, fecha_pago = %s WHERE codigo_cotizacion = %s"
                cursor.execute(sql, (v.relacion_factura, v.metodo_pago, v.fecha_pago, v.codigo_cotizacion))

                # Las ventas que salieron de esta cotización (ventasRegistro.cotizacion, sin FK)
                # quedan facturadas. Si se le quita la factura, regresan a pendientes solo las
                # que tenían esa misma factura (no se pisa una marcada a mano desde Reportes).
                # Cambiar solo forma/fecha de pago sin factura no toca las ventas.
                factura = str(v.relacion_factura or "").strip() or None
                if factura:
                    cursor.execute(
                        "UPDATE ventasRegistro SET facturada = 1, factura = %s WHERE cotizacion = %s",
                        (factura, v.codigo_cotizacion))
                    ventas_marcadas[v.codigo_cotizacion] = cursor.rowcount
                elif factura_previa:
                    cursor.execute(
                        "UPDATE ventasRegistro SET facturada = 0, factura = NULL WHERE cotizacion = %s AND factura = %s",
                        (v.codigo_cotizacion, factura_previa))

            # Guardamos los cambios
            connection.commit()

            # Bitácora: un movimiento por cada vínculo (después del commit, como antes).
            for v in vinculos:
                mov_reg.registrar_movimiento(v.usuario, f"Vinculó factura {v.relacion_factura} a cotización {v.codigo_cotizacion}", "Cotizaciones")

            # Aviso por vínculo (antes solo vivía en el workflow n8n, que nadie llama).
            for v in vinculos:
                if not v.relacion_factura:
                    continue
                codigo_safe = html.escape(str(v.codigo_cotizacion))
                factura_safe = html.escape(str(v.relacion_factura))
                message = (
                    f"🧾 <b>Factura vinculada a cotización</b>\n\n"
                    f"• <b>Cotización:</b> <code>{codigo_safe}</code>\n"
                    f"• <b>Factura:</b> {factura_safe}\n"
                    f"• <b>Método de pago:</b> {html.escape(str(v.metodo_pago or '—'))}\n"
                    f"• <b>Fecha de pago:</b> {html.escape(str(v.fecha_pago or '—'))}\n"
                    f"• <b>Usuario:</b> {html.escape(str(v.usuario))}"
                )
                if ventas_marcadas.get(v.codigo_cotizacion):
                    message += f"\n• <b>Partidas de venta marcadas facturadas:</b> {ventas_marcadas[v.codigo_cotizacion]}"
                asyncio.create_task(send_telegram_alert(message))
            try:
                from servicios import notificaciones_service
                for v in vinculos:
                    if not v.relacion_factura:
                        continue
                    await notificaciones_service.crear_y_notificar_todos(
                        f"Factura {v.relacion_factura} vinculada",
                        f"Cotización {v.codigo_cotizacion} vinculada a factura {v.relacion_factura} "
                        f"({v.metodo_pago or 's/método'}, {v.fecha_pago or 's/fecha'}) por {v.usuario}.",
                        "info")
            except Exception as err:
                print(f"Vinculó factura, pero falló persistir notificaciones: {err}")
            
        return {"status": "success", "mensaje": "Facturas vinculadas"}

    except HTTPException:
        connection.rollback()
        raise
    except Exception as e:
        connection.rollback()
        print(f"Error al vincular factura: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error interno del servidor"))
    finally:
        connection.close()

class vinculoPago(BaseModel):
    codigo_cotizacion: str
    complemento: str
    pago: float
    usuario: Optional[str] = None

@router.post("/complemento-pago")   
async def registrar_complemento_pago(vinculo: vinculoPago):
    """
    Registra un complemento de pago para una cotización específica.
    """
    connection = get_db_connection()
    try:
        with connection.cursor() as cursor:
            cancelacion.exigir_no_cancelada(cursor, vinculo.codigo_cotizacion)
            # Inyectamos el complemento de pago en la cotización
            sql_pago = "INSERT INTO complemento_pago (id_cot, complemento, pago) VALUES (%s, %s, %s)"
            cursor.execute(sql_pago, (vinculo.codigo_cotizacion, vinculo.complemento, vinculo.pago))

            connection.commit()

            mov_reg.registrar_movimiento(vinculo.usuario or "", f"Registró complemento de pago para cotización con ID {vinculo.codigo_cotizacion}", "Cotizaciones")
            
        return {"status": "success", "mensaje": "Complemento de pago registrado"}

    except HTTPException:
        connection.rollback()
        raise
    except Exception as e:
        connection.rollback()
        print(f"Error al registrar complemento de pago: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error interno del servidor"))
    finally:
        connection.close()


class FirmaEnvio(BaseModel):
    codigo_cotizacion: str
    firma_base64: str
    usuario: str
    fecha_firma: str

@router.post("/firma-ventas")
async def guardar_firma(firma: FirmaEnvio):
    """
    Registra firma de cliente cuando retira mercancia de cedis.
    """
    connection = get_db_connection()
    try:
        with connection.cursor() as cursor:
            cancelacion.exigir_no_cancelada(cursor, firma.codigo_cotizacion)
            # Inyecto la firma en la cotización que me piden, nada más
            sql = "UPDATE cotizaciones SET firma_envio = %s WHERE codigo_cotizacion = %s"
            cursor.execute(sql, (firma.firma_base64, firma.codigo_cotizacion))

            if cursor.rowcount == 0:
                # Si no encontró la cotización, aviso antes de hacer commit
                raise HTTPException(status_code=404, detail=f"Cotización {firma.codigo_cotizacion} no encontrada")

            connection.commit()

            mov_reg.registrar_movimiento(firma.usuario, f"Guardó firma para cotización {firma.codigo_cotizacion}", "Cotizaciones")

            try:
                from servicios import notificaciones_service
                await notificaciones_service.crear_y_notificar_todos(
                    f"Firma guardada en cotización {firma.codigo_cotizacion}",
                    f"Por {firma.usuario}.",
                    "info")
            except Exception as err:
                print(f"Firma {firma.codigo_cotizacion} guardada, pero falló notificar en tabla: {err}")

            mensaje = (
                f"📋 <b>Firma de cliente registrada</b>\n\n"
                f"• <b>Código:</b> <code>{html.escape(firma.codigo_cotizacion)}</code>\n"
                f"• <b>Usuario:</b> {html.escape(firma.usuario)}\n"
                f"• <b>Fecha de firma:</b> {html.escape(firma.fecha_firma)}"
                )

            asyncio.create_task(send_telegram_alert(mensaje))

            return {"status": "success", "mensaje": f"Firma guardada en {firma.codigo_cotizacion}"}

    except mysql.connector.Error as err:
        connection.rollback()
        print(f"Error BD al guardar firma: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    
    finally:
        connection.close()


@router.get("/cotizacion/{cotizacion_id}") # Endpoint para items de cotizacion
async def obtener_items_cotizacion(cotizacion_id: int):
    """
    Dependencia para obtener items asignados a cotizacion.
    """
    connection = get_db_connection()
    
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute("SELECT * FROM cotizacion_items WHERE cotizacion_id = %s", (cotizacion_id,))
            
            # ¡AQUÍ ESTÁ EL CAMBIO CLAVE! Usamos fetchall()
            items = cursor.fetchall() 
            
        if not items:
            return []
            
        return items
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=detalle_error_db(e, "Error al obtener items")
        )
    finally:
        connection.close()

class SeguimientoUpdate(BaseModel):
    codigo_cotizacion: str
    seguimiento: Optional[str] = None
    seguimiento_otros: Optional[str] = None
    usuario: Optional[str] = None

@router.post("/cotizaciones/seguimiento")
async def actualizar_seguimiento(datos: SeguimientoUpdate):
    """
    Actualiza el seguimiento de una cotización: catálogo cerrado (ESPERANDO, PAGADO,
    ENVIADO, ENTREGADO, OTROS) y, con OTROS, un detalle de texto libre. Valor fuera del
    catálogo -> 422; vacío = sin seguimiento.
    """
    valor, detalle = seguimiento_cat.normalizar_seguimiento(datos.seguimiento, datos.seguimiento_otros)
    connection = get_db_connection()
    try:
        with connection.cursor() as cursor:
            sql = "UPDATE cotizaciones SET seguimiento = %s, seguimiento_otros = %s WHERE codigo_cotizacion = %s"
            cursor.execute(sql, (valor, detalle, datos.codigo_cotizacion))

            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail=f"Cotización {datos.codigo_cotizacion} no encontrada")

            connection.commit()

            mov_reg.registrar_movimiento(datos.usuario or "", f"Actualizó seguimiento de cotización {datos.codigo_cotizacion}", "Cotizaciones")

            return {"status": "success", "mensaje": f"Seguimiento actualizado en {datos.codigo_cotizacion}"}

    except HTTPException:
        raise
    except mysql.connector.Error as err:
        connection.rollback()
        print(f"Error BD al actualizar seguimiento: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    finally:
        connection.close()

class vendido(BaseModel):
    vendido: int
    codigo_cotizacion: str

@router.post("/cotizaciones/vendido")
async def marcar_vendido(vendido: vendido):
    """
    Marca como vendida una cotización (marca manual, sin orden). Idempotente: marcar una ya
    vendida responde 200. Una cancelada da 409. Desmarcar ya no se permite por aquí (409 siempre):
    la vía es POST /cotizaciones/{codigo}/reabrir, solo gerencia.
    """
    if not vendido.vendido:
        raise HTTPException(status_code=409, detail="Solo gerencia puede reabrir una cotización vendida")
    connection = get_db_connection()
    try:
        with connection.cursor() as cursor:
            cancelacion.exigir_no_cancelada(cursor, vendido.codigo_cotizacion)

            cursor.execute("UPDATE cotizaciones SET vendido = 1 WHERE codigo_cotizacion = %s", (vendido.codigo_cotizacion,))

            connection.commit()
            return {"status": "success"}

    except HTTPException:
        connection.rollback()
        raise
    except Exception as e:
        connection.rollback()
        print(f"Error inesperado: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error interno del servidor"))
    
    finally:
        connection.close()


class ReabrirCotizacion(BaseModel):
    motivo: Optional[str] = None


@router.post("/cotizaciones/{codigo_cotizacion}/reabrir")
async def reabrir_cotizacion(codigo_cotizacion: str, datos: ReabrirCotizacion = ReabrirCotizacion(),
                             usuario: str = Depends(requerir_gerencia)):
    """
    Reabre una cotización vendida (solo gerencia; developer 403 por ser POST). 404 si no existe;
    409 si no está vendida, está cancelada o alguna orden activa la cita. En una transacción con
    FOR UPDATE pone vendido = 0 y libera la unicidad de las órdenes (canceladas) que la citaban.
    """
    motivo = cancelacion.normalizar_motivo(datos.motivo)
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT usuario, COALESCE(vendido, 0) AS vendido, COALESCE(cancelada, 0) AS cancelada "
                "FROM cotizaciones WHERE codigo_cotizacion = %s FOR UPDATE", (codigo_cotizacion,))
            fila = cursor.fetchone()
            if not fila:
                connection.rollback()
                raise HTTPException(status_code=404, detail=f"Cotización {codigo_cotizacion} no encontrada")
            if fila["cancelada"]:
                connection.rollback()
                raise HTTPException(status_code=409, detail=cancelacion.mensaje_cancelada(codigo_cotizacion))
            if not fila["vendido"]:
                connection.rollback()
                raise HTTPException(status_code=409, detail=f"La cotización {codigo_cotizacion} no está vendida")
            if ordenes_venta_db.existe_orden_activa(cursor, codigo_cotizacion):
                connection.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=f"La cotización {codigo_cotizacion} tiene una orden de venta activa; cancela la venta antes de reabrirla")

            cursor.execute("UPDATE cotizaciones SET vendido = 0 WHERE codigo_cotizacion = %s", (codigo_cotizacion,))
            ordenes_venta_db.liberar_cotizacion_viva(cursor, codigo_cotizacion)
            connection.commit()

        detalle = f" Motivo: {motivo}" if motivo else ""
        try:
            mov_reg.registrar_movimiento(usuario, f"Reabrió la cotización {codigo_cotizacion}.{detalle}", "Cotizaciones")
        except mysql.connector.Error as err:
            print(f"Cotización {codigo_cotizacion} reabierta, pero falló la bitácora: {err}")
        return {"status": "success", "mensaje": f"Cotización {codigo_cotizacion} reabierta"}

    except HTTPException:
        raise
    except mysql.connector.Error as err:
        connection.rollback()
        print(f"Error BD al reabrir cotización: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    finally:
        connection.close()

@router.get("/cotizaciones/ventas")
async def cotizaciones_para_venta():
    """
    Exclusivo para la seccion de Ventas: cotizaciones abiertas (no vendidas)
    con sus items completos para cargar directo al carrito.
    No incluye el pdf para mantener la respuesta ligera.
    """
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute("""
                SELECT
                    c.id,
                    c.codigo_cotizacion,
                    c.empresa,
                    c.fecha,
                    c.subtotal,
                    c.total,
                    c.vendido,
                    i.sku,
                    i.nombre_producto,
                    i.cantidad,
                    i.precio_unitario,
                    i.total_linea
                FROM cotizaciones c
                LEFT JOIN cotizacion_items i ON c.id = i.cotizacion_id
                WHERE (c.vendido = 0 OR c.vendido IS NULL) AND COALESCE(c.cancelada, 0) = 0
                ORDER BY c.codigo_cotizacion DESC;
            """)
            filas = cursor.fetchall()

            # Agrupo los items dentro de su cotización correspondiente
            cotizaciones_acumuladas = {}
            for fila in filas:
                id_cotizacion = fila["id"]

                if id_cotizacion not in cotizaciones_acumuladas:
                    cotizaciones_acumuladas[id_cotizacion] = {
                        "id": id_cotizacion,
                        "codigo_cotizacion": fila["codigo_cotizacion"],
                        "empresa": fila["empresa"],
                        "fecha": str(fila["fecha"]) if isinstance(fila["fecha"], (datetime.date, datetime.datetime)) else fila["fecha"],
                        "subtotal": str(fila["subtotal"]) if isinstance(fila["subtotal"], Decimal) else fila["subtotal"],
                        "total": str(fila["total"]) if isinstance(fila["total"], Decimal) else fila["total"],
                        "vendido": fila["vendido"],
                        "items": []
                    }

                # LEFT JOIN puede dejar sku en None si la cotización no tiene items
                if fila["sku"]:
                    cotizaciones_acumuladas[id_cotizacion]["items"].append({
                        "sku": fila["sku"],
                        "nombre_producto": fila["nombre_producto"],
                        "cantidad": fila["cantidad"],
                        "precio_unitario": float(fila["precio_unitario"]) if isinstance(fila["precio_unitario"], Decimal) else fila["precio_unitario"],
                        "total_linea": float(fila["total_linea"]) if isinstance(fila["total_linea"], Decimal) else fila["total_linea"],
                    })

            return {"cotizaciones": list(cotizaciones_acumuladas.values())}

    except Exception as e:
        print(f"Error en cotizaciones/ventas: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error en BD"))
    finally:
        connection.close()

class CancelarCotizacion(BaseModel):
    motivo: Optional[str] = None


def _guias_de_cotizacion(codigo: str) -> int:
    """Guías de Skydropx ya generadas para la cotización (cancelar no las cancela).
    Nunca lanza: es solo para el aviso de la respuesta."""
    try:
        return len(skydropx_envios.listar_envios(codigo))
    except Exception as err:
        print(f"No se pudieron contar las guías de {codigo}: {err}")
        return 0


@router.post("/cotizaciones/{codigo_cotizacion}/cancelar")
async def cancelar_cotizacion(codigo_cotizacion: str, datos: CancelarCotizacion = CancelarCotizacion(),
                              usuario: str = Depends(usuario_autenticado)):
    """
    Cancela (inactiva) una cotización sin eliminarla. Queda fuera de cotizar/comprar guías
    con Skydropx, del modal de Ventas y de los avisos. La puede cancelar su autor o gerencia;
    409 si ya está cancelada, vendida o con factura relacionada. Si ya tiene guías de
    Skydropx se permite y la respuesta lo avisa (las guías no se cancelan).
    El usuario de la bitácora sale del token.
    """
    motivo = cancelacion.normalizar_motivo(datos.motivo)
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT usuario, vendido, relacion_factura, COALESCE(cancelada, 0) AS cancelada "
                "FROM cotizaciones WHERE codigo_cotizacion = %s FOR UPDATE", (codigo_cotizacion,))
            fila = cursor.fetchone()
            if not fila:
                connection.rollback()
                raise HTTPException(status_code=404, detail=f"Cotización {codigo_cotizacion} no encontrada")
            if not cancelacion.es_autor_o_gerencia(usuario, fila["usuario"], es_gerencia):
                connection.rollback()
                raise HTTPException(status_code=403, detail="Solo el autor de la cotización o gerencia puede cancelarla")
            if fila["cancelada"]:
                connection.rollback()
                raise HTTPException(status_code=409, detail=cancelacion.mensaje_cancelada(codigo_cotizacion))
            if fila["vendido"]:
                connection.rollback()
                raise HTTPException(status_code=409, detail=f"La cotización {codigo_cotizacion} ya está vendida y no se puede cancelar")
            if str(fila["relacion_factura"] or "").strip():
                connection.rollback()
                raise HTTPException(status_code=409, detail=f"La cotización {codigo_cotizacion} ya tiene factura relacionada y no se puede cancelar")

            cursor.execute(
                "UPDATE cotizaciones SET cancelada = 1, fecha_cancelada = %s, cancelada_por = %s, "
                "motivo_cancelacion = %s WHERE codigo_cotizacion = %s",
                (cancelacion.ahora_cdmx(), usuario, motivo, codigo_cotizacion))
            connection.commit()

        detalle = f" Motivo: {motivo}" if motivo else ""
        mov_reg.registrar_movimiento(usuario, f"Canceló la cotización {codigo_cotizacion}.{detalle}", "Cotizaciones")

        guias = _guias_de_cotizacion(codigo_cotizacion)
        respuesta = {"status": "success", "mensaje": f"Cotización {codigo_cotizacion} cancelada", "guias_activas": guias}
        if guias:
            respuesta["aviso"] = (f"La cotización tiene {guias} guía(s) de Skydropx ya generadas; "
                                  "cancelarla no las cancela, hay que gestionarlas en Skydropx.")
        return respuesta

    except HTTPException:
        raise
    except mysql.connector.Error as err:
        connection.rollback()
        print(f"Error BD al cancelar cotización: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    finally:
        connection.close()


@router.post("/cotizaciones/{codigo_cotizacion}/reactivar")
async def reactivar_cotizacion(codigo_cotizacion: str, usuario: str = Depends(usuario_autenticado)):
    """Revierte la cancelación (autor o gerencia). 404 si no existe, 409 si no está cancelada."""
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT usuario, COALESCE(cancelada, 0) AS cancelada FROM cotizaciones "
                "WHERE codigo_cotizacion = %s FOR UPDATE", (codigo_cotizacion,))
            fila = cursor.fetchone()
            if not fila:
                connection.rollback()
                raise HTTPException(status_code=404, detail=f"Cotización {codigo_cotizacion} no encontrada")
            if not cancelacion.es_autor_o_gerencia(usuario, fila["usuario"], es_gerencia):
                connection.rollback()
                raise HTTPException(status_code=403, detail="Solo el autor de la cotización o gerencia puede reactivarla")
            if not fila["cancelada"]:
                connection.rollback()
                raise HTTPException(status_code=409, detail=f"La cotización {codigo_cotizacion} no está cancelada")

            cursor.execute(
                "UPDATE cotizaciones SET cancelada = 0, fecha_cancelada = NULL, cancelada_por = NULL, "
                "motivo_cancelacion = NULL WHERE codigo_cotizacion = %s", (codigo_cotizacion,))
            connection.commit()

        mov_reg.registrar_movimiento(usuario, f"Reactivó la cotización {codigo_cotizacion}", "Cotizaciones")
        return {"status": "success", "mensaje": f"Cotización {codigo_cotizacion} reactivada"}

    except HTTPException:
        raise
    except mysql.connector.Error as err:
        connection.rollback()
        print(f"Error BD al reactivar cotización: {err}")
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error BD"))
    finally:
        connection.close()


def _texto(valor):
    """Fechas y montos como texto, igual que GET /consulta/cotizacion."""
    if isinstance(valor, (datetime.date, datetime.datetime, Decimal)):
        return str(valor)
    return valor


@router.get("/cotizaciones/por-cliente/{cliente_id}")
async def cotizaciones_por_cliente(cliente_id: int):
    """
    Cotizaciones ligadas a un cliente (cotizaciones.cliente_id), en todos los
    estados y de la más reciente a la más antigua. Cualquier sesión puede
    consultarla. Nunca devuelve el contenido del PDF, solo `tiene_pdf`.
    """
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute("SELECT id FROM clientes WHERE id = %s AND eliminado = 0", (cliente_id,))
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="Cliente no encontrado")
            cursor.execute("""
                SELECT
                    c.id,
                    c.codigo_cotizacion,
                    c.fecha,
                    c.subtotal,
                    c.total,
                    c.usuario,
                    c.vendido,
                    COALESCE(c.cancelada, 0) AS cancelada,
                    c.fecha_cancelada,
                    c.cancelada_por,
                    c.motivo_cancelacion,
                    c.fecha_vencimiento,
                    c.relacion_factura,
                    c.seguimiento,
                    c.seguimiento_otros,
                    (c.pdf IS NOT NULL AND c.pdf <> '') AS tiene_pdf
                FROM cotizaciones c
                WHERE c.cliente_id = %s
                ORDER BY c.fecha DESC, c.id DESC
            """, (cliente_id,))
            filas = cursor.fetchall()
        lista = []
        for f in filas:
            item = {k: _texto(v) for k, v in f.items()}
            item["cancelada"] = int(f.get("cancelada") or 0)
            item["tiene_pdf"] = bool(f.get("tiene_pdf"))
            lista.append(item)
        return {"cotizaciones": lista}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error al listar cotizaciones por cliente: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error en BD"))
    finally:
        connection.close()


@router.get("/cotizaciones/base64/{codigo_cotizacion}")
async def obtener_pdf_base64(codigo_cotizacion: str):
    """
    Obtiene el PDF en base64 de la cotización especificada.
    """
    connection = get_db_connection()
    try:
        with connection.cursor(dictionary=True) as cursor:
            cursor.execute("SELECT pdf FROM cotizaciones WHERE codigo_cotizacion = %s", (codigo_cotizacion,))
            resultado = cursor.fetchone()
            
            if not resultado or not resultado.get("pdf"):
                raise HTTPException(status_code=404, detail=f"No se encontró PDF para la cotización {codigo_cotizacion}")
            
            return {"pdf_base64": resultado["pdf"]}
    
    except Exception as e:
        print(f"Error al obtener PDF: {e}")
        raise HTTPException(status_code=500, detail=detalle_error_db(e, "Error interno del servidor"))
    
    finally:
        connection.close()