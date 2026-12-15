import mysql.connector
from pydantic import BaseModel, Field, field_validator
from fastapi import APIRouter, Depends, HTTPException
from typing import Optional
import os, html, asyncio
from dotenv import load_dotenv
from datetime import date, datetime, timedelta
from dateutil.relativedelta import relativedelta
from servicios import mov_reg
from servicios.permisos import requerir_gerencia, usuario_autenticado, es_gerencia, puede_ver_todo
from servicios.errores_db import detalle_error_db
from servicios.telegram.notificacion import send_telegram_alert
from servicios import pendientes_tiempo_logica as tiempo
from servicios import pendientes_equipo_logica as equipo

router =APIRouter(tags=["/pendientes"],responses={404: {"Mensaje":"No encontrado"}})
load_dotenv()

# Los avisos de Telegram de las tareas de estos usuarios van al grupo Y además al chat personal
# indicado en el .env (ID_TELEGRAM_DEVELOPER). Sin la variable, solo al grupo.
USUARIOS_AVISO_PERSONAL = ("fparra",)


def _aviso_pendiente(usuario: Optional[str], message: str):
    """Programa el aviso al grupo; si la tarea es de `fparra`, también a su chat personal."""
    asyncio.create_task(send_telegram_alert(message))
    if str(usuario or "").strip().lower() in USUARIOS_AVISO_PERSONAL:
        chat_id = (os.getenv("ID_TELEGRAM_DEVELOPER") or "").strip()
        if chat_id:
            asyncio.create_task(send_telegram_alert(message, chat_id=chat_id))

# Configuración de la conexión
def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME")
    )


# Cronómetro de tareas (solo usuarios de pendientes_tiempo_logica.USUARIOS_CRONOMETRO) y revisión de gerencia.
COLUMNAS_TIEMPO = {
    "inicio_atencion": "DATETIME NULL",
    "fin_atencion": "DATETIME NULL",
    "intercambiado": "TINYINT(1) NOT NULL DEFAULT 0",
    "intercambiado_por": "VARCHAR(100) NULL",
    "fecha_intercambiado": "DATETIME NULL",
}


def asegurar_columnas_tiempos():
    """Agrega a `pendientes` las columnas del cronómetro si faltan (se llama en el lifespan)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'pendientes'")
        existentes = {str(fila[0]).lower() for fila in cursor.fetchall()}
        for columna, definicion in COLUMNAS_TIEMPO.items():
            if columna not in existentes:
                cursor.execute(f"ALTER TABLE pendientes ADD COLUMN {columna} {definicion}")
        conn.commit()
    finally:
        cursor.close()
        conn.close()

@router.get("/pendientes-registro")
async def pendientes(estado: str):
    """
    Traigo los pendientes con su estado y prioridad.
    """
    conn = get_db_connection()
    # Uso dictionary=True para devolver llaves nombradas y armar el JSON directo
    cursor = conn.cursor(dictionary=True)

    # JOIN por el FK id_ventas: del pendiente saco el saldo pendiente, de la venta el resto
    query = """
        SELECT * FROM pendientes WHERE estado = %s ORDER BY id DESC
    """

    try:
        cursor.execute(query, (estado,))
        res = cursor.fetchall()
        # Las columnas del cronómetro se ven en la sección «Tiempos»; no ensucian las tablas del registro.
        return [{k: v for k, v in fila.items() if k not in COLUMNAS_TIEMPO} for fila in res]

    except mysql.connector.Error as err:
        print(f"Error DB pendientes: {err}")
        raise HTTPException(status_code=500, detail="Error interno en DB")  
    
    finally:
        cursor.close()
        conn.close()

class registro(BaseModel):
    usuario: str
    actividad: str
    prioridad: str  
    estado: str
    observaciones: Optional[str] = None
    fecha_promesa: Optional[date] = None

@router.post("/pendientes-agregar")
async def agregar_pendiente(registro: registro):
    """
    Agrego un registro a la tabla pendientes.
    """
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    query = """
        INSERT INTO pendientes (usuario, actividad, prioridad, estado, observaciones, fecha_promesa)
        VALUES (%s, %s, %s, %s, %s, %s)
    """

    try:
        _exigir_usuario_existente(cursor, registro.usuario)
        cursor.execute(query, (registro.usuario, registro.actividad, registro.prioridad, registro.estado, registro.observaciones, registro.fecha_promesa))
        conn.commit()
        
        mov_reg.registrar_movimiento(registro.usuario, "agregar", f"Actividad: {registro.actividad}, Prioridad: {registro.prioridad}, Estado: {registro.estado}, Observaciones: {registro.observaciones}, Fecha Promesa: {registro.fecha_promesa}")

        # Enviamos notificación a Telegram
        message = (
            f"📝 <b>Pendiente Agregado</b>\n\n"
            f"• <b>Usuario:</b> {html.escape(registro.usuario)}\n"
            f"• <b>Actividad:</b> {html.escape(registro.actividad)}\n"
            f"• <b>Prioridad:</b> {html.escape(registro.prioridad)}\n"
            f"• <b>Estado:</b> {html.escape(registro.estado)}\n"
            f"• <b>Observaciones:</b> {html.escape(registro.observaciones or '')}\n"
            f"• <b>Fecha Promesa:</b> {html.escape(str(registro.fecha_promesa))}"
        )
        _aviso_pendiente(registro.usuario, message)

        return {"mensaje": "Registro agregado exitosamente."}

    except mysql.connector.Error as err:
        print(f"Error DB agregar registro: {err}")
        raise HTTPException(status_code=500, detail="Error interno en DB")  
    
    finally:
        cursor.close()
        conn.close()

@router.patch("/pendientes-actualizar/{id_pendiente}")
async def actualizar_pendiente(id_pendiente: int, registro: registro):
    """
    Actualizo un registro en la tabla pendientes.
    """
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    query = """
        UPDATE pendientes
        SET usuario = %s, actividad = %s, prioridad = %s, estado = %s, observaciones = %s, fecha_promesa = %s
        WHERE id = %s
    """

    try:
        # Solo se exige que exista si el dueño cambia: una tarea de un usuario ya eliminado se puede
        # seguir editando (o cerrando) sin reasignarla.
        cursor.execute("SELECT usuario FROM pendientes WHERE id = %s", (id_pendiente,))
        actual = cursor.fetchone()
        if not actual or not _mismo_usuario(actual.get("usuario"), registro.usuario):
            _exigir_usuario_existente(cursor, registro.usuario)
        cursor.execute(query, (registro.usuario, registro.actividad, registro.prioridad, registro.estado, registro.observaciones, registro.fecha_promesa, id_pendiente))
        # Cierre por esta vía (Monitor Gerencia): si la tarea tenía cronómetro abierto, se sella el fin.
        if str(registro.estado or "").strip().lower() in ("terminado", "completado"):
            cursor.execute(
                "UPDATE pendientes SET fin_atencion = %s WHERE id = %s AND inicio_atencion IS NOT NULL AND fin_atencion IS NULL",
                (tiempo.ahora_mx(), id_pendiente),
            )
        conn.commit()

        mov_reg.registrar_movimiento(registro.usuario, "actualizar", f"Actividad: {registro.actividad}, Prioridad: {registro.prioridad}, Estado: {registro.estado}, Observaciones: {registro.observaciones}, Fecha Promesa: {registro.fecha_promesa}")

        # Enviamos notificación a Telegram
        message = (
            f"✏️ <b>Pendiente Actualizado</b>\n\n"
            f"• <b>Usuario:</b> {html.escape(registro.usuario)}\n"
            f"• <b>Actividad:</b> {html.escape(registro.actividad)}\n"
            f"• <b>Prioridad:</b> {html.escape(registro.prioridad)}\n"
            f"• <b>Estado:</b> {html.escape(registro.estado)}\n"
            f"• <b>Observaciones:</b> {html.escape(registro.observaciones or '')}\n"
            f"• <b>Fecha Promesa:</b> {html.escape(str(registro.fecha_promesa))}"
        )
        _aviso_pendiente(registro.usuario, message)

        return {"mensaje": "Pendiente actualizado exitosamente."}

    except mysql.connector.Error as err:
        print(f"Error DB actualizar pendiente: {err}")
        raise HTTPException(status_code=500, detail="Error interno en DB")  
    
    finally:
        cursor.close()
        conn.close()

@router.delete("/pendientes-eliminar/{id_pendiente}")
async def eliminar_pendiente(id_pendiente: int, usuario: str = Depends(requerir_gerencia)):
    """
    Elimino un registro de la tabla pendientes. Solo gerencia; la bitácora lleva a quien lo hizo.
    """
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    query = """
        DELETE FROM pendientes WHERE id = %s
    """

    try:
        # Dueño de la tarea, para decidir a qué chat va el aviso (después del DELETE ya no existe).
        cursor.execute("SELECT usuario FROM pendientes WHERE id = %s", (id_pendiente,))
        fila = cursor.fetchone()
        dueno = fila["usuario"] if fila else None

        cursor.execute(query, (id_pendiente,))
        conn.commit()

        mov_reg.registrar_movimiento(usuario, "eliminar", f"ID: {id_pendiente}")

        # Enviamos notificación a Telegram
        message = (
            f"🗑️ <b>Pendiente Eliminado</b>\n\n"
            f"• <b>ID:</b> {html.escape(str(id_pendiente))}\n"
        )
        _aviso_pendiente(dueno, message)

        return {"mensaje": "Pendiente eliminado exitosamente."}

    except mysql.connector.Error as err:
        print(f"Error DB eliminar pendiente: {err}")
        raise HTTPException(status_code=500, detail="Error interno en DB")  
    
    finally:
        cursor.close()
        conn.close()

class pendientes(BaseModel):
    id_pendiente: int
    usuario: str
    actividad: str
    prioridad: str  
    estado: str
    observaciones: Optional[str] = None
    fecha_promesa: Optional[date] = None

# Endpoints para notificar por telegram cuando un pendiente es tomado o terminado
@router.post("/pendientes-tomar/{id_pendiente}")
async def tomar_pendiente(act: pendientes):
    """
    Tomo un pendiente y notifico por telegram.

    """   
    try:
            # Enviamos notificación a Telegram
        message = (
            f"✅ <b>Pendiente Tomado</b>\n\n"
            f"• <b>ID:</b> {html.escape(str(act.id_pendiente))}\n"
            f"• <b>Usuario:</b> {html.escape(act.usuario)}\n"
            f"• <b>Actividad:</b> {html.escape(act.actividad)}\n"
            f"• <b>Prioridad:</b> {html.escape(act.prioridad)}\n"
            f"• <b>Estado:</b> {html.escape(act.estado)}\n"
            f"• <b>Observaciones:</b> {html.escape(act.observaciones or '')}\n"
            f"• <b>Fecha Promesa:</b> {html.escape(str(act.fecha_promesa))}"
        )
        
        _aviso_pendiente(act.usuario, message)

        return {"mensaje": "Pendiente tomado exitosamente."}

    except mysql.connector.Error as err:
        print(f"Error en telegram: {err}")
        raise HTTPException(status_code=500, detail="Error en modulo telegram")  
    
@router.post("/pendientes-terminar/{id_pendiente}")
async def terminar_pendiente(act: pendientes):
    """
    Termino un pendiente y notifico por telegram.

    """   
    try:
            # Enviamos notificación a Telegram
        message = (
            f"✅ <b>Pendiente Terminado</b>\n\n"
            f"• <b>ID:</b> {html.escape(str(act.id_pendiente))}\n"
            f"• <b>Usuario:</b> {html.escape(act.usuario)}\n"
            f"• <b>Actividad:</b> {html.escape(act.actividad)}\n"
            f"• <b>Prioridad:</b> {html.escape(act.prioridad)}\n"
            f"• <b>Estado:</b> {html.escape(act.estado)}\n"
            f"• <b>Observaciones:</b> {html.escape(act.observaciones or '')}\n"
            f"• <b>Fecha Promesa:</b> {html.escape(str(act.fecha_promesa))}"
        )
        _aviso_pendiente(act.usuario, message)

        return {"mensaje": "Pendiente terminado exitosamente."}

    except mysql.connector.Error as err:
        print(f"Error en telegram: {err}")
        raise HTTPException(status_code=500, detail="Error en modulo telegram")    


# ===========================================================================
# Cola de atención por usuario (migrada de api_java; ver CLAUDE.md)
# ===========================================================================
# Misma tabla `pendientes` y mismo contrato JSON (camelCase) que tenía api_java, pero sin caché en
# memoria: todo sale de MySQL, así que ya no existe «recargar». El usuario sale del token:
# cada quien ve y opera sus tareas; gerencia puede ver y crear las de cualquiera.
#   cola    = estado 'pendiente' y visible (fecha_visible NULL o ya llegada)
#   orden   = prioridad (alta, media, baja) -> la que llegó primero (fecha de registro; el id
#             desempata el mismo día). La fecha_promesa se muestra pero YA NO ordena.
#   atender = 'pendiente' -> 'en proceso'; un usuario puede tener varias abiertas a la vez
#   terminar= -> 'terminado'; si tiene recurrencia, clona la siguiente instancia (oculta hasta su fecha)
PRIORIDADES = ("alta", "media", "baja")
RECURRENCIAS = ("diaria", "semanal", "quincenal", "mensual")
_CAMPOS = "id, fecha, usuario, actividad, prioridad, estado, observaciones, fecha_promesa, recurrencia, fecha_visible, plantilla_id, inicio_atencion, fin_atencion"
_VISIBLE = "(fecha_visible IS NULL OR fecha_visible <= CURDATE())"


def prioridad_numerica(prioridad) -> int:
    """alta=1, media=2, el resto 3 (menor = más urgente)."""
    return {"alta": 1, "media": 2}.get(str(prioridad or "").strip().lower(), 3)


def proxima_fecha(ancla: date, recurrencia: str) -> date:
    """diaria +1 día, semanal +7, quincenal +15, mensual +1 mes (recorta al fin de mes)."""
    return {
        "diaria": ancla + timedelta(days=1),
        "semanal": ancla + timedelta(weeks=1),
        "quincenal": ancla + timedelta(days=15),
        "mensual": ancla + relativedelta(months=1),
    }[str(recurrencia).strip().lower()]


def _iso(valor):
    if valor is None:
        return None
    return (valor.date() if isinstance(valor, datetime) else valor).isoformat()


def pendiente_json(fila: dict) -> dict:
    """Fila de MySQL -> el JSON que consume el panel (mismos nombres que api_java)."""
    json = {
        "id": fila["id"],
        "fecha": _iso(fila.get("fecha")),
        "usuario": fila.get("usuario"),
        "actividad": fila.get("actividad"),
        "prioridad": fila.get("prioridad"),
        "prioridadNumerica": prioridad_numerica(fila.get("prioridad")),
        "estado": fila.get("estado"),
        "observaciones": fila.get("observaciones"),
        "fechaPromesa": _iso(fila.get("fecha_promesa")),
        "recurrencia": fila.get("recurrencia"),
        "fechaVisible": _iso(fila.get("fecha_visible")),
        "plantillaId": fila.get("plantilla_id"),
    }
    # Solo las tareas cronometradas que siguen abiertas traen el tiempo corrido (calculado aquí, en hora
    # de México: el navegador solo suma desde que recibe la respuesta).
    inicio = fila.get("inicio_atencion")
    if isinstance(inicio, datetime) and fila.get("fin_atencion") is None:
        json["segundosTranscurridos"] = tiempo.duracion_segundos(inicio, None, tiempo.ahora_mx())
    return json


def clave_orden(p: dict):
    """Orden de atención sobre pendiente_json(): prioridad (alta, media, baja) y, dentro de cada una,
    la que LLEGÓ PRIMERO (`fecha` de registro; el `id` desempata el mismo día). La fecha promesa se
    muestra en la tarjeta pero no adelanta tareas. Sin fecha (dato viejo) va al final de su nivel."""
    return (p["prioridadNumerica"], p["fecha"] is None, p["fecha"] or "", p["id"])


def _mismo_usuario(a, b) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def _exigir_usuario_existente(cursor, usuario: str) -> None:
    """422 si `usuario` no es una cuenta de `usuarios` (sin distinguir mayúsculas). Los pendientes guardan el
    nombre como texto sin FK: sin esta revisión se podía asignar una tarea a un usuario que no existe."""
    nombre = str(usuario or "").strip()
    cursor.execute("SELECT nombre_usuario FROM usuarios WHERE LOWER(nombre_usuario) = LOWER(%s)", (nombre,))
    if not cursor.fetchone():
        raise HTTPException(status_code=422, detail=f"El usuario «{nombre}» no existe")


def _estado(fila: dict) -> str:
    """Estado en minúsculas: las altas desde Monitor Gerencia (pendientes-agregar) lo guardan como
    'Pendiente'/'En proceso' y MySQL los compara sin distinguir mayúsculas, así que Python tampoco debe."""
    return str(fila.get("estado") or "").strip().lower()


def _visible_para_equipo(cursor, nombre: str) -> bool:
    """¿Se pueden ver entre compañeros las tareas de la cuenta `nombre`? Solo las de nivel `ventas`: gerencia
    (USUARIOS_GERENCIA) y developer no, y una cuenta inexistente tampoco. El nivel se lee en cada petición
    (un cambio de nivel surte efecto al instante) y falla cerrado (ver pendientes_equipo_logica)."""
    nombre = str(nombre or "").strip()
    cursor.execute("SELECT nombre_usuario, nivel FROM usuarios WHERE LOWER(nombre_usuario) = LOWER(%s)", (nombre,))
    fila = cursor.fetchone()
    if not fila:
        return False
    return equipo.visible_para_equipo(fila.get("nivel"), es_gerencia(fila.get("nombre_usuario")))


def _exigir_visible_para_equipo(nombre: str) -> None:
    """403 (el mismo para una cuenta excluida que para una inexistente: no revela cuál es) si las tareas de
    `nombre` no se pueden ver entre compañeros. Un error de BD no deja pasar: falla con 500."""
    conn, cursor = _conexion()
    try:
        visible = _visible_para_equipo(cursor, nombre)
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar pendientes"))
    finally:
        cursor.close()
        conn.close()
    if not visible:
        raise HTTPException(status_code=403, detail="Los pendientes de ese usuario no están disponibles")


def _alcance(usuario_token: str, usuario_param: Optional[str]) -> Optional[str]:
    """Usuario cuyas tareas se consultan; None = todas (solo gerencia y developer, que ven todo). Quien no
    es gerencia ni developer consulta las suyas o, solo LEYENDO, las de un compañero de nivel `ventas`
    (`?usuario=`); las de gerencia y developer no están disponibles (403)."""
    pedido = (usuario_param or "").strip()
    if puede_ver_todo(usuario_token):  # lectura: gerencia y developer
        return pedido or None
    if pedido and not _mismo_usuario(pedido, usuario_token):
        _exigir_visible_para_equipo(pedido)
        return pedido
    return usuario_token


def _lectura_ajena(actual: str, alcance: Optional[str]) -> bool:
    """True si quien consulta lee las tareas de un compañero (no las suyas) sin ser gerencia ni developer."""
    return bool(alcance) and not _mismo_usuario(alcance, actual) and not puede_ver_todo(actual)


def _sin_cronometro(tareas):
    """Quita el tiempo corrido (`segundosTranscurridos`) de lo que ve un compañero: el cronómetro solo lo
    muestran el dueño y los visores de `/pendientes/cronometro`."""
    for t in (tareas if isinstance(tareas, list) else [tareas]):
        t.pop("segundosTranscurridos", None)
    return tareas


def _filtro_usuario(usuario: Optional[str]):
    return (" AND LOWER(usuario) = LOWER(%s)", [usuario]) if usuario else ("", [])


def _cola(cursor, usuario: Optional[str]) -> list:
    filtro, params = _filtro_usuario(usuario)
    cursor.execute(f"SELECT {_CAMPOS} FROM pendientes WHERE estado = 'pendiente' AND {_VISIBLE}{filtro}", tuple(params))
    return sorted((pendiente_json(f) for f in cursor.fetchall()), key=clave_orden)


def _tamano_cola(cursor, usuario: str) -> int:
    cursor.execute(
        f"SELECT COUNT(*) AS n FROM pendientes WHERE estado = 'pendiente' AND {_VISIBLE} AND LOWER(usuario) = LOWER(%s)",
        (usuario,),
    )
    return int((cursor.fetchone() or {}).get("n") or 0)


def _bloquear(cursor, id_pendiente: int):
    cursor.execute(f"SELECT {_CAMPOS}, {_VISIBLE} AS visible FROM pendientes WHERE id = %s FOR UPDATE", (id_pendiente,))
    return cursor.fetchone()


def _conexion():
    conn = get_db_connection()
    return conn, conn.cursor(dictionary=True)


# ---- lecturas (rutas fijas ANTES de /pendientes/{id}) ----

@router.get("/pendientes")
async def cola_listar(usuario: Optional[str] = None, actual: str = Depends(usuario_autenticado)):
    """Cola de atención en orden de prioridad. Sin ?usuario= trae la de todos (solo gerencia)."""
    alcance = _alcance(actual, usuario)
    ajena = _lectura_ajena(actual, alcance)
    conn, cursor = _conexion()
    try:
        cola = _cola(cursor, alcance)
        return _sin_cronometro(cola) if ajena else cola
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar pendientes"))
    finally:
        cursor.close()
        conn.close()


@router.get("/pendientes/en-proceso")
async def cola_en_proceso(usuario: Optional[str] = None, actual: str = Depends(usuario_autenticado)):
    """Tareas abiertas ('en proceso'); un usuario puede tener varias."""
    alcance = _alcance(actual, usuario)
    ajena = _lectura_ajena(actual, alcance)
    filtro, params = _filtro_usuario(alcance)
    conn, cursor = _conexion()
    try:
        cursor.execute(f"SELECT {_CAMPOS} FROM pendientes WHERE estado = 'en proceso'{filtro}", tuple(params))
        tareas = sorted((pendiente_json(f) for f in cursor.fetchall()), key=clave_orden)
        return _sin_cronometro(tareas) if ajena else tareas
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar pendientes en proceso"))
    finally:
        cursor.close()
        conn.close()


@router.get("/pendientes/siguiente")
async def cola_siguiente(usuario: Optional[str] = None, actual: str = Depends(usuario_autenticado)):
    """Próxima tarea a atender (sin tomarla)."""
    alcance = _alcance(actual, usuario)
    ajena = _lectura_ajena(actual, alcance)
    conn, cursor = _conexion()
    try:
        cola = _cola(cursor, alcance)
        if not cola:
            raise HTTPException(status_code=404, detail="Cola vacía")
        return _sin_cronometro(cola[0]) if ajena else cola[0]
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar pendientes"))
    finally:
        cursor.close()
        conn.close()


@router.get("/pendientes/estadisticas")
async def cola_estadisticas(usuario: Optional[str] = None, actual: str = Depends(usuario_autenticado)):
    """Conteos desde la BD: enCola/porPrioridad son de la cola visible; atendidos = en proceso + terminados.
    (api_java contaba en memoria y se reiniciaba con el proceso.)"""
    alcance = _alcance(actual, usuario)
    filtro, params = _filtro_usuario(alcance)
    conn, cursor = _conexion()
    try:
        cursor.execute(
            f"SELECT LOWER(prioridad) AS prioridad, COUNT(*) AS n FROM pendientes"
            f" WHERE estado = 'pendiente' AND {_VISIBLE}{filtro} GROUP BY LOWER(prioridad)", tuple(params))
        por_prioridad = {str(f["prioridad"] or "sin prioridad"): int(f["n"]) for f in cursor.fetchall()}
        cursor.execute(
            f"SELECT estado, COUNT(*) AS n FROM pendientes WHERE estado IN ('en proceso', 'terminado'){filtro} GROUP BY estado",
            tuple(params))
        por_estado = {f["estado"]: int(f["n"]) for f in cursor.fetchall()}
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar estadísticas"))
    finally:
        cursor.close()
        conn.close()
    en_cola = sum(por_prioridad.values())
    estados = {"pendiente": en_cola, **por_estado}
    resp = {
        "enCola": en_cola,
        "atendidos": por_estado.get("en proceso", 0) + por_estado.get("terminado", 0),
        "porPrioridad": por_prioridad,
        "porEstado": {k: v for k, v in estados.items() if v},
    }
    if alcance:
        resp["usuario"] = alcance
    return resp


@router.get("/pendientes/equipo")
async def equipo_visible(actual: str = Depends(usuario_autenticado)):
    """Compañeros cuyos pendientes se pueden ver (solo lectura): las cuentas de nivel `ventas`, sin la propia
    sesión ni gerencia/developer. Cada una con cuántas tareas tiene en cola y en proceso. Abierta a toda sesión."""
    conn, cursor = _conexion()
    try:
        cursor.execute("SELECT nombre_usuario, nivel FROM usuarios")
        cuentas = [(f["nombre_usuario"], f.get("nivel")) for f in cursor.fetchall()]
        nombres = equipo.cuentas_visibles(cuentas, actual, es_gerencia)
        cursor.execute(
            "SELECT LOWER(usuario) AS usuario,"
            f" SUM(CASE WHEN estado = 'pendiente' AND {_VISIBLE} THEN 1 ELSE 0 END) AS en_cola,"
            " SUM(CASE WHEN estado = 'en proceso' THEN 1 ELSE 0 END) AS en_proceso"
            " FROM pendientes GROUP BY LOWER(usuario)"
        )
        conteos = {str(f["usuario"] or "").strip().lower(): f for f in cursor.fetchall()}
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar el equipo"))
    finally:
        cursor.close()
        conn.close()
    return {"usuarios": [
        {"usuario": n,
         "enCola": int((conteos.get(n.lower()) or {}).get("en_cola") or 0),
         "enProceso": int((conteos.get(n.lower()) or {}).get("en_proceso") or 0)}
        for n in nombres
    ]}


def _no_auto_revision(usuario: str):
    if tiempo.se_cronometra(usuario):
        raise HTTPException(status_code=403, detail="No puedes revisar tus propios tiempos")


@router.get("/pendientes/tiempos")
async def tiempos(incluir_intercambiadas: bool = False, actual: str = Depends(requerir_gerencia)):
    """Tiempos de las tareas cronometradas (solo gerencia). El KPI suma las TERMINADAS sin intercambiar
    (siempre, aunque `incluir_intercambiadas` las muestre en la tabla); las abiertas se cuentan aparte.
    Un usuario cronometrado (fparra también está en USUARIOS_GERENCIA) no revisa sus propios tiempos: 403."""
    _no_auto_revision(actual)
    usuarios = list(tiempo.USUARIOS_CRONOMETRO)
    marcas = ", ".join(["%s"] * len(usuarios))
    conn, cursor = _conexion()
    try:
        cursor.execute(
            "SELECT id, usuario, actividad, prioridad, estado, inicio_atencion, fin_atencion, intercambiado,"
            " intercambiado_por, fecha_intercambiado FROM pendientes"
            f" WHERE LOWER(usuario) IN ({marcas}) AND inicio_atencion IS NOT NULL ORDER BY inicio_atencion DESC",
            tuple(usuarios),
        )
        ahora = tiempo.ahora_mx()
        todas = [tiempo.tarea_tiempo_json(f, ahora) for f in cursor.fetchall()]
        visibles = todas if incluir_intercambiadas else [t for t in todas if not t["intercambiado"]]
        return {"tareas": visibles, "kpi": tiempo.resumen_kpi(todas), "usuarios": usuarios,
                "ahora": ahora.strftime(tiempo.FORMATO)}
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar los tiempos"))
    finally:
        cursor.close()
        conn.close()


@router.get("/pendientes/cronometro")
async def cronometro_visor(actual: str = Depends(usuario_autenticado)):
    """Solo lectura: tareas 'en proceso' de los usuarios cronometrados, con su tiempo corrido.
    Para los usuarios de USUARIOS_VISORES (hoy `cecilia` y `fparra`) y quien ve todo (gerencia y developer);
    el resto recibe 403."""
    if not (tiempo.es_visor(actual) or puede_ver_todo(actual)):
        raise HTTPException(status_code=403, detail="Sin permiso para ver el cronómetro")
    usuarios = list(tiempo.USUARIOS_CRONOMETRO)
    marcas = ", ".join(["%s"] * len(usuarios))
    conn, cursor = _conexion()
    try:
        cursor.execute(
            f"SELECT {_CAMPOS} FROM pendientes WHERE LOWER(estado) = 'en proceso' AND LOWER(usuario) IN ({marcas})",
            tuple(usuarios),
        )
        # Solo lo necesario para mostrar la tarjeta; sin observaciones ni datos de la cola.
        en_proceso = [
            {k: p.get(k) for k in ("id", "usuario", "actividad", "prioridad", "estado", "segundosTranscurridos")}
            for p in sorted((pendiente_json(f) for f in cursor.fetchall()), key=clave_orden)
        ]
        # Acumulado de las ya cerradas: el mismo KPI de gerencia (terminadas sin «Intercambiado»).
        cursor.execute(
            "SELECT id, usuario, actividad, prioridad, estado, inicio_atencion, fin_atencion, intercambiado,"
            " intercambiado_por, fecha_intercambiado FROM pendientes"
            f" WHERE LOWER(usuario) IN ({marcas}) AND inicio_atencion IS NOT NULL",
            tuple(usuarios),
        )
        ahora = tiempo.ahora_mx()
        kpi = tiempo.resumen_kpi([tiempo.tarea_tiempo_json(f, ahora) for f in cursor.fetchall()])
        return {
            "en_proceso": en_proceso,
            "acumulado": {
                "segundos": kpi["segundos_sin_intercambiar"],
                "tareas": kpi["tareas_sin_intercambiar"],
                "sin_dato": kpi["tareas_sin_dato"],
            },
        }
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar el cronómetro"))
    finally:
        cursor.close()
        conn.close()


class IntercambioCambio(BaseModel):
    valor: bool = True  # False = quitar la marca


@router.post("/pendientes/{id_pendiente}/intercambiar")
async def intercambiar(id_pendiente: int, datos: Optional[IntercambioCambio] = None, usuario: str = Depends(requerir_gerencia)):
    """Gerencia marca como «Intercambiada» (revisada) una tarea cronometrada ya terminada, o quita la marca.
    404 si no existe o no es una tarea cronometrada; 409 si sigue abierta o ya estaba en ese estado."""
    _no_auto_revision(usuario)
    valor = True if datos is None else datos.valor
    conn, cursor = _conexion()
    try:
        cursor.execute(
            "SELECT id, usuario, actividad, inicio_atencion, fin_atencion, intercambiado FROM pendientes WHERE id = %s FOR UPDATE",
            (id_pendiente,),
        )
        fila = cursor.fetchone()
        if not fila or not tiempo.se_cronometra(fila["usuario"]) or fila.get("inicio_atencion") is None:
            conn.rollback()
            raise HTTPException(status_code=404, detail="No encontrado")
        if fila.get("fin_atencion") is None:
            conn.rollback()
            raise HTTPException(status_code=409, detail="La tarea sigue en curso")
        if bool(fila.get("intercambiado")) == valor:
            conn.rollback()
            raise HTTPException(status_code=409, detail="La tarea ya estaba " + ("intercambiada" if valor else "sin intercambiar"))
        cursor.execute(
            "UPDATE pendientes SET intercambiado = %s, intercambiado_por = %s, fecha_intercambiado = %s WHERE id = %s",
            (1 if valor else 0, usuario if valor else None, tiempo.ahora_mx() if valor else None, id_pendiente),
        )
        conn.commit()
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al marcar la tarea"))
    finally:
        cursor.close()
        conn.close()
    try:
        mov_reg.registrar_movimiento(
            usuario, "intercambiar" if valor else "desintercambiar", f"Pendiente {id_pendiente}: {fila.get('actividad')}")
    except Exception as err:  # ya quedó guardado; la bitácora es secundaria
        print(f"Pendiente #{id_pendiente} marcado, pero falló la bitácora: {err}")
    return {"id": id_pendiente, "intercambiado": valor}


@router.get("/pendientes/{id_pendiente}")
async def cola_detalle(id_pendiente: int, actual: str = Depends(usuario_autenticado)):
    """Una tarea por id, en cualquier estado. Quien no es gerencia ni developer ve las suyas y las de compañeros
    de nivel `ventas` (solo lectura); cualquier otra, o inexistente, da 404."""
    conn, cursor = _conexion()
    try:
        cursor.execute(f"SELECT {_CAMPOS} FROM pendientes WHERE id = %s", (id_pendiente,))
        fila = cursor.fetchone()
        permitido = bool(fila) and (
            puede_ver_todo(actual) or _mismo_usuario(fila["usuario"], actual) or _visible_para_equipo(cursor, fila["usuario"])
        )
        if not permitido:
            raise HTTPException(status_code=404, detail="No encontrado")
        tarea = pendiente_json(fila)
        return _sin_cronometro(tarea) if _lectura_ajena(actual, fila["usuario"]) else tarea
    except mysql.connector.Error as err:
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al consultar el pendiente"))
    finally:
        cursor.close()
        conn.close()


# ---- escrituras ----

class PendienteNuevo(BaseModel):
    actividad: str = Field(min_length=1, max_length=500)
    prioridad: str
    observaciones: Optional[str] = None
    fecha_promesa: Optional[date] = None
    recurrencia: Optional[str] = None
    usuario: Optional[str] = None  # dueño de la tarea; por defecto quien la crea (otro, solo gerencia)

    @field_validator("prioridad")
    @classmethod
    def _prioridad_valida(cls, v):
        if v.strip().lower() not in PRIORIDADES:
            raise ValueError("prioridad debe ser alta, media o baja")
        return v.strip()

    @field_validator("recurrencia")
    @classmethod
    def _recurrencia_valida(cls, v):
        if v is None or not v.strip():
            return None
        if v.strip().lower() not in RECURRENCIAS:
            raise ValueError("recurrencia debe ser diaria, semanal, quincenal o mensual")
        return v.strip().lower()


class RecurrenciaCambio(BaseModel):
    valor: Optional[str] = None  # vacío o null = quitar la recurrencia

    @field_validator("valor")
    @classmethod
    def _valor_valido(cls, v):
        if v is None or not v.strip():
            return None
        if v.strip().lower() not in RECURRENCIAS:
            raise ValueError("valor debe ser diaria, semanal, quincenal o mensual")
        return v.strip().lower()


@router.post("/pendientes/nueva")
async def cola_nueva(datos: PendienteNuevo, actual: str = Depends(usuario_autenticado)):
    """Crea una tarea ('pendiente', visible de inmediato). Para otro usuario se requiere gerencia."""
    dueno = (datos.usuario or "").strip() or actual
    if not _mismo_usuario(dueno, actual) and not es_gerencia(actual):
        raise HTTPException(status_code=403, detail="Solo gerencia puede crear pendientes para otro usuario")
    conn, cursor = _conexion()
    try:
        if not _mismo_usuario(dueno, actual):  # la propia sesión ya prueba que existe
            _exigir_usuario_existente(cursor, dueno)
        cursor.execute(
            "INSERT INTO pendientes (fecha, usuario, actividad, prioridad, estado, observaciones, fecha_promesa, recurrencia)"
            " VALUES (CURDATE(), %s, %s, %s, 'pendiente', %s, %s, %s)",
            (dueno, datos.actividad.strip(), datos.prioridad, (datos.observaciones or "").strip() or None,
             datos.fecha_promesa, datos.recurrencia),
        )
        nuevo_id = cursor.lastrowid
        conn.commit()
        cursor.execute(f"SELECT {_CAMPOS} FROM pendientes WHERE id = %s", (nuevo_id,))
        creada = pendiente_json(cursor.fetchone())
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al crear el pendiente"))
    finally:
        cursor.close()
        conn.close()
    try:
        mov_reg.registrar_movimiento(actual, f"Creó pendiente #{creada['id']} para {dueno}: {creada['actividad']}", "Pendientes")
    except Exception as err:  # la tarea ya quedó guardada; la bitácora es secundaria
        print(f"Pendiente #{creada['id']} creado, pero falló la bitácora: {err}")
    return creada


def _atender(cursor, conn, id_pendiente: int, actual: str) -> dict:
    fila = _bloquear(cursor, id_pendiente)
    if not fila or not _mismo_usuario(fila["usuario"], actual) or _estado(fila) != "pendiente" or not fila["visible"]:
        conn.rollback()
        raise HTTPException(status_code=404, detail="No encontrado en cola")
    cronometrada = tiempo.se_cronometra(actual)
    if cronometrada:
        # Con cronómetro solo puede haber UNA tarea abierta (si no, los tiempos se traslapan).
        cursor.execute(
            "SELECT COUNT(*) AS n FROM pendientes WHERE LOWER(usuario) = LOWER(%s) AND LOWER(estado) = 'en proceso' AND id <> %s",
            (actual, id_pendiente),
        )
        if int((cursor.fetchone() or {}).get("n") or 0) > 0:
            conn.rollback()
            raise HTTPException(status_code=409, detail="Termina tu tarea en proceso antes de tomar otra")
    cursor.execute("UPDATE pendientes SET estado = 'en proceso' WHERE id = %s", (id_pendiente,))
    inicio = None
    if cronometrada:
        inicio = tiempo.ahora_mx()
        cursor.execute("UPDATE pendientes SET inicio_atencion = %s, fin_atencion = NULL WHERE id = %s", (inicio, id_pendiente))
    conn.commit()
    return pendiente_json(dict(fila, estado="en proceso", **({"inicio_atencion": inicio, "fin_atencion": None} if inicio else {})))


@router.post("/pendientes/atender")
async def cola_atender_siguiente(actual: str = Depends(usuario_autenticado)):
    """Toma la siguiente de TU cola (pasa a 'en proceso')."""
    conn, cursor = _conexion()
    try:
        cola = _cola(cursor, actual)
        conn.rollback()  # la lectura no retiene nada; _atender abre su propio bloqueo
        if not cola:
            raise HTTPException(status_code=404, detail="No hay pendientes en cola")
        atendido = _atender(cursor, conn, cola[0]["id"], actual)
        return {"atendido": atendido, "enCola": _tamano_cola(cursor, actual)}
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al atender el pendiente"))
    finally:
        cursor.close()
        conn.close()


@router.post("/pendientes/{id_pendiente}/atender")
async def cola_atender(id_pendiente: int, actual: str = Depends(usuario_autenticado)):
    """Toma una tarea tuya elegida (pasa a 'en proceso'), sin importar su prioridad ni las que ya tengas abiertas."""
    conn, cursor = _conexion()
    try:
        atendido = _atender(cursor, conn, id_pendiente, actual)
        return {"atendido": atendido, "enCola": _tamano_cola(cursor, actual)}
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al atender el pendiente"))
    finally:
        cursor.close()
        conn.close()


@router.post("/pendientes/{id_pendiente}/terminar")
async def cola_terminar(id_pendiente: int, actual: str = Depends(usuario_autenticado)):
    """Marca tu tarea como terminada. Con recurrencia clona la siguiente instancia (oculta hasta su fecha).
    Repetir la llamada no vuelve a clonar."""
    conn, cursor = _conexion()
    try:
        fila = _bloquear(cursor, id_pendiente)
        if not fila or not _mismo_usuario(fila["usuario"], actual):
            conn.rollback()
            raise HTTPException(status_code=404, detail="No encontrado")
        if _estado(fila) == "terminado":
            conn.rollback()
            return {"terminado": True, "id": id_pendiente}
        cursor.execute("UPDATE pendientes SET estado = 'terminado' WHERE id = %s", (id_pendiente,))
        if tiempo.se_cronometra(fila["usuario"]) and fila.get("inicio_atencion") is not None:
            cursor.execute("UPDATE pendientes SET fin_atencion = %s WHERE id = %s AND fin_atencion IS NULL", (tiempo.ahora_mx(), id_pendiente))
        nueva_id = None
        if fila.get("recurrencia"):
            ancla = fila.get("fecha_promesa") or fila.get("fecha") or date.today()
            ancla = ancla.date() if isinstance(ancla, datetime) else ancla
            proxima = proxima_fecha(ancla, fila["recurrencia"])
            cursor.execute(
                "INSERT INTO pendientes (fecha, usuario, actividad, prioridad, estado, observaciones, fecha_promesa,"
                " recurrencia, fecha_visible, plantilla_id) VALUES (CURDATE(), %s, %s, %s, 'pendiente', %s, %s, %s, %s, %s)",
                (fila["usuario"], fila["actividad"], fila["prioridad"], fila["observaciones"], proxima,
                 fila["recurrencia"], proxima, fila.get("plantilla_id") or fila["id"]),
            )
            nueva_id = cursor.lastrowid
        conn.commit()
        return {"terminado": True, "id": id_pendiente, **({"siguiente": nueva_id} if nueva_id else {})}
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al terminar el pendiente"))
    finally:
        cursor.close()
        conn.close()


@router.post("/pendientes/{id_pendiente}/recurrencia")
async def cola_recurrencia(id_pendiente: int, datos: RecurrenciaCambio, actual: str = Depends(usuario_autenticado)):
    """Cambia (o quita) la recurrencia de una tarea. Su dueño o gerencia."""
    conn, cursor = _conexion()
    try:
        fila = _bloquear(cursor, id_pendiente)
        if not fila or not (es_gerencia(actual) or _mismo_usuario(fila["usuario"], actual)):
            conn.rollback()
            raise HTTPException(status_code=404, detail="No encontrado")
        cursor.execute("UPDATE pendientes SET recurrencia = %s WHERE id = %s", (datos.valor, id_pendiente))
        conn.commit()
        return pendiente_json(dict(fila, recurrencia=datos.valor))
    except mysql.connector.Error as err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error al cambiar la recurrencia"))
    finally:
        cursor.close()
        conn.close()
