# CRM ligero: bitácora de interacciones, etapa comercial por cliente,
# "Mis seguimientos" del vendedor y métricas para gerencia.
#
# Permisos (el usuario SIEMPRE sale del token, nunca de un parámetro):
#   - Gerencia (permisos.es_gerencia) ve y gestiona todo; solo ella reasigna
#     cartera y exporta la bitácora a Excel. Las métricas del dashboard y la lista de
#     vendedores (solo lectura) las ve cualquier sesión.
#   - Actividades diarias (seguimientos, bitácora y agenda): las VE cualquier sesión.
#     Cualquier sesión de nivel ventas puede EDITAR/cerrar una actividad ajena sin
#     quitarle el dueño: queda en mov_reg, en editado_por/fecha_editado y se avisa
#     a Telegram. Developer solo edita lo suyo. Eliminar: autor o gerencia. El chequeo
#     de versión (409) evita pisar lo que otra persona acaba de cambiar.
#   - Cartera de clientes ABIERTA al equipo (lectura y escritura): cualquier sesión de nivel
#     ventas lista, registra interacciones, cambia etapa y agenda sobre cualquier cliente sin
#     quitarle el dueño (puede_operar_cliente). Developer sigue en solo lectura sobre ajenos.
#     Dueño de un cliente = crm_cartera.vendedor; si el cliente aún no entra al CRM, su dueno
#     provisional es clientes.usuario (quien lo dio de alta). Un cliente sin
#     ninguno de los dos lo "toma" quien registre la primera interacción. Reasignar sigue
#     siendo solo de gerencia.
import asyncio
import html
import os
from datetime import date, datetime, timedelta, timezone
from typing import List, Literal, Optional

import mysql.connector
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator

from servicios import crm_busqueda
from servicios import crm_exportacion
from servicios import crm_metricas
from servicios import prospectos_agenda
from servicios import mov_reg
from servicios import ordenes_venta_logica
from servicios.permisos import NIVEL_DEVELOPER, es_gerencia, nivel_usuario, puede_ver_todo, requerir_gerencia, usuario_autenticado
from servicios.telegram.notificacion import send_telegram_alert
from servicios.errores_db import detalle_error_db

router = APIRouter(tags=["/crm"], responses={404: {"Mensaje": "No encontrado"}})
load_dotenv()

_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql", "crm_schema.sql")

RANGO_MAX_DIAS = 366
EXPORT_MAX_FILAS = int(os.getenv("CRM_EXPORT_MAX_FILAS", "5000"))
DIAS_PROXIMOS = 7  # "Mis seguimientos" muestra también lo de la próxima semana

Tipo = Literal["llamada", "correo", "whatsapp", "reunion"]
# Solo para filtrar: `nota` la escriben otros flujos (spec 002); no se puede crear desde aquí.
TipoLectura = Literal["llamada", "correo", "whatsapp", "reunion", "nota"]
Etapa = Literal["contacto_inicial", "en_seguimiento", "cotizado", "seg_cotizacion", "ganado", "perdido"]
Resultado = Literal["contesto", "no_contesto", "interesado", "no_interesado", "pidio_cotizacion"]
EstadoSeguimiento = Literal["vencidos", "hoy", "proximos"]
TipoEvento = Literal["cita", "tarea", "llamada", "reunion", "whatsapp", "correo"]
EstadoEvento = Literal["pendiente", "hecho", "cancelado"]


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME")
    )


# México no tiene horario de verano desde 2022: si el SO no trae la base IANA
# (Windows sin tzdata) UTC-6 fijo da la misma hora.
try:
    from zoneinfo import ZoneInfo
    _TZ_MX = ZoneInfo("America/Mexico_City")
except Exception:
    _TZ_MX = timezone(timedelta(hours=-6))


def ahora_mx() -> datetime:
    """Hora local de México sin tzinfo (así se guarda en DATETIME)."""
    return datetime.now(_TZ_MX).replace(tzinfo=None, microsecond=0)


def hoy_mx() -> date:
    return ahora_mx().date()


def crear_tablas_crm():
    """Crea las tablas del CRM si no existen (se llama en el lifespan). Idempotente."""
    with open(_SCHEMA_PATH, encoding="utf-8") as f:
        lineas = [l for l in f if not l.strip().startswith("--")]
    statements = [s.strip() for s in "".join(lineas).split(";") if s.strip()]

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        for stmt in statements:
            cursor.execute(stmt)
        conn.commit()
        print("Tablas del CRM verificadas/creadas.")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Error creando tablas del CRM: {err}")
    finally:
        cursor.close()
        conn.close()


_COLUMNAS_EDICION = {
    "version": "INT NOT NULL DEFAULT 1",
    "editado_por": "VARCHAR(50) NULL",
    "fecha_editado": "DATETIME NULL",
}


def asegurar_columnas_edicion():
    """Agrega version / editado_por / fecha_editado a las tablas viejas (lifespan). Idempotente.
    Si falla, las consultas que las leen rompen: el lifespan lo registra."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        for tabla in ("crm_interacciones", "crm_eventos"):
            cursor.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                (tabla,),
            )
            existentes = {str(f[0]).lower() for f in cursor.fetchall()}
            for columna, definicion in _COLUMNAS_EDICION.items():
                if columna not in existentes:
                    cursor.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}")
        conn.commit()
    finally:
        cursor.close()
        conn.close()


# ---------- Schemas ----------

def _texto_opcional(v):
    if v is None:
        return None
    v = str(v).strip()
    return v or None


def _validar_proxima_fecha(v):
    if v is not None and v < hoy_mx():
        raise ValueError("La fecha compromiso no puede estar en el pasado")
    return v


class InteraccionNueva(BaseModel):
    # Solo cliente y tipo son obligatorios: lo demás se captura si hay tiempo.
    cliente_id: int = Field(gt=0)
    tipo: Tipo
    fecha: Optional[datetime] = None  # por defecto, ahora
    resultado: Optional[Resultado] = None
    notas: Optional[str] = Field(None, max_length=2000)
    proxima_accion: Optional[str] = Field(None, max_length=255)
    proxima_fecha: Optional[date] = None
    etapa: Optional[Etapa] = None  # cambio de etapa en la misma captura
    motivo_perdida: Optional[str] = Field(None, max_length=255)
    cotizacion_codigo: Optional[str] = None  # folio de la cotización a la que da seguimiento

    _limpiar = field_validator("notas", "proxima_accion", "motivo_perdida")(_texto_opcional)
    _proxima = field_validator("proxima_fecha")(_validar_proxima_fecha)

    @field_validator("cotizacion_codigo")
    @classmethod
    def folio_normalizado(cls, v):
        folio = ordenes_venta_logica.normalizar_folio_cotizacion(v)
        if folio is not None and len(folio) > 100:
            raise ValueError("El folio de cotización no puede pasar de 100 caracteres")
        return folio

    @field_validator("fecha")
    @classmethod
    def fecha_no_futura(cls, v):
        if v is None:
            return v
        if v.tzinfo is not None:
            v = v.astimezone(_TZ_MX).replace(tzinfo=None)
        if v > ahora_mx() + timedelta(minutes=5):
            raise ValueError("La fecha de la interacción no puede estar en el futuro")
        return v.replace(microsecond=0)


class InteraccionEditar(BaseModel):
    resultado: Optional[Resultado] = None
    notas: Optional[str] = Field(None, max_length=2000)
    proxima_accion: Optional[str] = Field(None, max_length=255)
    proxima_fecha: Optional[date] = None
    seguimiento_cerrado: Optional[bool] = None
    version: Optional[int] = Field(None, ge=1)  # la que leyó el cliente; distinta → 409

    _limpiar = field_validator("notas", "proxima_accion")(_texto_opcional)
    _proxima = field_validator("proxima_fecha")(_validar_proxima_fecha)


class EtapaCambio(BaseModel):
    etapa: Etapa
    motivo_perdida: Optional[str] = Field(None, max_length=255)

    _limpiar = field_validator("motivo_perdida")(_texto_opcional)


class AsignacionVendedor(BaseModel):
    vendedor: str = Field(min_length=1, max_length=50)

    @field_validator("vendedor")
    @classmethod
    def no_vacio(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("El vendedor es obligatorio")
        return v


def _fecha_hora_naive(v):
    # datetime-local del panel llega sin zona; si trae offset se convierte a MX.
    if v is not None and isinstance(v, datetime) and v.tzinfo is not None:
        v = v.astimezone(_TZ_MX).replace(tzinfo=None)
    return v.replace(microsecond=0) if isinstance(v, datetime) else v


class EventoNuevo(BaseModel):
    # cliente_id ausente/None = tarea interna (sin validación de cartera).
    cliente_id: Optional[int] = Field(None, gt=0)
    tipo: TipoEvento = "cita"
    titulo: str = Field(min_length=3, max_length=255)
    descripcion: Optional[str] = Field(None, max_length=2000)
    inicio: datetime
    fin: Optional[datetime] = None
    todo_dia: bool = False
    origen_seguimiento_id: Optional[int] = Field(None, gt=0)

    _limpiar = field_validator("titulo", "descripcion")(_texto_opcional)

    @field_validator("titulo")
    @classmethod
    def titulo_minimo(cls, v):
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("El título debe tener al menos 3 caracteres")
        return v

    @field_validator("inicio", "fin")
    @classmethod
    def naive(cls, v):
        return _fecha_hora_naive(v)

    @field_validator("fin")
    @classmethod
    def fin_posterior(cls, v, info):
        inicio = (info.data or {}).get("inicio")
        if v is not None and inicio is not None and v < inicio:
            raise ValueError("El fin no puede ser anterior al inicio")
        return v


class EventoEditar(BaseModel):
    tipo: Optional[TipoEvento] = None
    titulo: Optional[str] = Field(None, min_length=3, max_length=255)
    descripcion: Optional[str] = Field(None, max_length=2000)
    inicio: Optional[datetime] = None
    fin: Optional[datetime] = None
    todo_dia: Optional[bool] = None
    estado: Optional[EstadoEvento] = None
    version: Optional[int] = Field(None, ge=1)  # la que leyó el cliente; distinta → 409

    _limpiar = field_validator("titulo", "descripcion")(_texto_opcional)

    @field_validator("inicio", "fin")
    @classmethod
    def naive(cls, v):
        return _fecha_hora_naive(v)


# ---------- Reglas de permisos (puras) ----------

def vendedor_efectivo(fila) -> Optional[str]:
    """Dueño del cliente: el de la cartera CRM o, si no ha entrado, quien lo registró."""
    for campo in ("vendedor", "registrado_por"):
        valor = str(fila.get(campo) or "").strip()
        if valor:
            return valor
    return None


def puede_gestionar(usuario: str, vendedor: Optional[str]) -> bool:
    if es_gerencia(usuario):
        return True
    if vendedor is None:  # cliente sin dueno: cualquiera lo puede tomar
        return True
    return vendedor.strip().lower() == str(usuario).strip().lower()


def puede_operar_cliente(usuario: str, vendedor: Optional[str]) -> bool:
    """Cartera abierta al equipo: cualquier sesión de nivel ventas (y gerencia) puede registrar interacciones,
    cambiar etapa y agendar sobre cualquier cliente SIN quitarle el dueño. Developer sigue en solo lectura,
    salvo sobre sus propios clientes (como antes). Aparte de puede_gestionar, que usa Comisiones."""
    if puede_gestionar(usuario, vendedor):
        return True
    return nivel_usuario(usuario) != NIVEL_DEVELOPER


def _yo(usuario) -> str:
    return str(usuario or "").strip().lower()


def clasificar_cambio(usuario: str, propietarios) -> bool:
    """True si la actividad es ajena (no es del autor ni del dueño). Cualquier sesión puede aplicar cambios
    sobre una ajena, salvo developer (solo lectura): 403. Gerencia puede siempre. No toca la BD salvo para
    resolver el nivel de quien NO es propietario."""
    propios = {_yo(p) for p in propietarios if p}
    if _yo(usuario) in propios:
        return False
    if not es_gerencia(usuario) and nivel_usuario(usuario) == NIVEL_DEVELOPER:
        raise HTTPException(status_code=403, detail="Developer solo puede consultar; no aplica cambios sobre actividades de otros")
    return True


def debe_avisar_cambio_ajeno(usuario: str, ajeno: bool, editado_previo) -> bool:
    """Aviso a Telegram solo cuando una persona (no gerencia) interviene una actividad ajena y no era
    ya quien la había tocado por última vez (evita un aviso por cada tecla)."""
    return bool(ajeno) and not es_gerencia(usuario) and _yo(editado_previo) != _yo(usuario)


def validar_rango(desde: Optional[date], hasta: Optional[date]):
    """Por defecto los últimos 30 días. 422 si el rango está invertido o es enorme."""
    hasta = hasta or hoy_mx()
    desde = desde or (hasta - timedelta(days=29))
    if desde > hasta:
        raise HTTPException(status_code=422, detail="'desde' no puede ser posterior a 'hasta'")
    if (hasta - desde).days + 1 > RANGO_MAX_DIAS:
        raise HTTPException(status_code=422, detail=f"El rango máximo es de {RANGO_MAX_DIAS} días")
    return desde, hasta


def _en(columna: str, valores) -> tuple:
    """Fragmento 'columna IN (%s, ...)' con sus parámetros."""
    return f"{columna} IN ({', '.join(['%s'] * len(valores))})", list(valores)


# ---------- Acceso a datos ----------

def _fila_cliente(cursor, cliente_id: int):
    cursor.execute(
        """SELECT c.id, c.nombre, c.empresa, c.telefono, c.email, c.usuario AS registrado_por,
                  cc.cliente_id AS en_cartera, cc.vendedor, cc.etapa, cc.motivo_perdida, cc.etapa_actualizada
           FROM clientes c LEFT JOIN crm_cartera cc ON cc.cliente_id = c.id
           WHERE c.id = %s AND c.eliminado = 0""",
        (cliente_id,),
    )
    return cursor.fetchone()


def _cliente_autorizado(cursor, cliente_id: int, usuario: str, lectura: bool = False):
    """Cartera abierta: leer (lectura=True) lo puede cualquier sesión; escribir, cualquiera salvo developer
    sobre clientes ajenos (403, solo lectura). El dueño no cambia al escribir."""
    fila = _fila_cliente(cursor, cliente_id)
    if not fila:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if not (lectura or puede_operar_cliente(usuario, vendedor_efectivo(fila))):
        raise HTTPException(status_code=403, detail="Developer solo puede consultar clientes de otros vendedores")
    return fila


def _asegurar_cartera(cursor, fila, usuario: str) -> str:
    """Mete al cliente al CRM si aún no está. Devuelve la etapa actual."""
    if fila.get("en_cartera"):
        return fila["etapa"]
    dueno = vendedor_efectivo(fila) or usuario
    cursor.execute(
        "INSERT INTO crm_cartera (cliente_id, vendedor, etapa) VALUES (%s, %s, 'contacto_inicial')",
        (fila["id"], dueno),
    )
    cursor.execute(
        "INSERT INTO crm_etapas_historial (cliente_id, etapa_anterior, etapa_nueva, usuario) VALUES (%s, NULL, 'contacto_inicial', %s)",
        (fila["id"], usuario),
    )
    fila.update({"en_cartera": fila["id"], "vendedor": dueno, "etapa": "contacto_inicial"})
    return "contacto_inicial"


def _cambiar_etapa(cursor, cliente_id: int, anterior: str, nueva: str, motivo: Optional[str], usuario: str) -> bool:
    if nueva == anterior and nueva != "perdido":
        return False
    motivo = motivo if nueva == "perdido" else None
    cursor.execute(
        "UPDATE crm_cartera SET etapa = %s, motivo_perdida = %s, etapa_actualizada = %s WHERE cliente_id = %s",
        (nueva, motivo, ahora_mx(), cliente_id),
    )
    if nueva != anterior:
        cursor.execute(
            "INSERT INTO crm_etapas_historial (cliente_id, etapa_anterior, etapa_nueva, usuario) VALUES (%s, %s, %s, %s)",
            (cliente_id, anterior, nueva, usuario),
        )
    return nueva != anterior


# ---------- Alertas de Telegram (resumen de lo importante) ----------

_ICONOS_TIPO = {"llamada": "📞", "correo": "✉️", "whatsapp": "💬", "reunion": "🤝"}
_ETAPAS_TXT = {
    "contacto_inicial": "Contacto inicial", "en_seguimiento": "En seguimiento",
    "cotizado": "Cotizado", "seg_cotizacion": "Seguimiento a cotización",
    "ganado": "Ganado ✅", "perdido": "Perdido ❌",
}
_RESULTADOS_TXT = {
    "contesto": "Contestó", "no_contesto": "No contestó", "interesado": "Interesado",
    "no_interesado": "No interesado", "pidio_cotizacion": "Pidió cotización",
}


def _esc(valor) -> str:
    return html.escape(str(valor))


def _etapa_txt(etapa) -> str:
    return _ETAPAS_TXT.get(etapa, str(etapa))


def _alertar(mensaje: str):
    """Envía el aviso a Telegram sin esperar la respuesta (nunca bloquea ni rompe la petición)."""
    asyncio.create_task(send_telegram_alert(mensaje))


def _msg_interaccion(usuario, fila, datos, etapa_anterior, etapa_final, cambio_etapa) -> str:
    lineas = [
        f"{_ICONOS_TIPO.get(datos.tipo, '📋')} <b>CRM · {_esc(datos.tipo.capitalize())} registrada</b>",
        "",
        f"• <b>Cliente:</b> {_esc(fila['nombre'])}",
        f"• <b>Vendedor:</b> {_esc(usuario)}",
    ]
    if getattr(datos, "cotizacion_codigo", None):
        lineas.append(f"• <b>Cotización:</b> {_esc(datos.cotizacion_codigo)}")
    if datos.resultado:
        lineas.append(f"• <b>Resultado:</b> {_RESULTADOS_TXT.get(datos.resultado, _esc(datos.resultado))}")
    if cambio_etapa:
        lineas.append(f"• <b>Etapa:</b> {_etapa_txt(etapa_anterior)} → {_etapa_txt(etapa_final)}")
        if etapa_final == "perdido" and datos.motivo_perdida:
            lineas.append(f"• <b>Motivo:</b> {_esc(datos.motivo_perdida)}")
    else:
        lineas.append(f"• <b>Etapa:</b> {_etapa_txt(etapa_final)}")
    if datos.proxima_accion or datos.proxima_fecha:
        siguiente = " · ".join(str(x) for x in (datos.proxima_accion, datos.proxima_fecha) if x)
        lineas.append(f"• <b>Siguiente paso:</b> {_esc(siguiente)}")
    if datos.notas:
        nota = datos.notas if len(datos.notas) <= 150 else datos.notas[:147] + "..."
        lineas.append(f"• <b>Notas:</b> {_esc(nota)}")
    return "\n".join(lineas)


def _msg_etapa(usuario, fila, anterior, nueva, motivo) -> str:
    icono = {"ganado": "🎉", "perdido": "⚠️"}.get(nueva, "🔄")
    lineas = [
        f"{icono} <b>CRM · Cambio de etapa</b>",
        "",
        f"• <b>Cliente:</b> {_esc(fila['nombre'])}",
        f"• <b>Etapa:</b> {_etapa_txt(anterior)} → {_etapa_txt(nueva)}",
        f"• <b>Usuario:</b> {_esc(usuario)}",
    ]
    if nueva == "perdido" and motivo:
        lineas.append(f"• <b>Motivo:</b> {_esc(motivo)}")
    return "\n".join(lineas)


def _msg_asignacion(usuario, fila, vendedor, anterior) -> str:
    return "\n".join([
        "👤 <b>CRM · Cliente asignado</b>",
        "",
        f"• <b>Cliente:</b> {_esc(fila['nombre'])}",
        f"• <b>Vendedor:</b> {_esc(anterior or 'Sin dueño')} → {_esc(vendedor)}",
        f"• <b>Asignó:</b> {_esc(usuario)}",
    ])


def _error_db(conn, err, contexto: str):
    try:
        conn.rollback()
    except Exception:
        pass
    print(f"Error DB CRM ({contexto}): {err}")
    raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error en DB"))


# Dueño efectivo en SQL (mismo criterio que vendedor_efectivo)
_DUENO_SQL = "COALESCE(cc.vendedor, NULLIF(TRIM(c.usuario), ''))"


# ---------- Clientes ----------

@router.get("/crm/clientes")
async def crm_clientes(
    q: Optional[str] = Query(None, max_length=100),
    etapa: Optional[Etapa] = None,
    vendedor: Optional[str] = None,
    solo_mios: bool = False,
    limit: int = Query(20, ge=1, le=500),
    usuario: str = Depends(usuario_autenticado),
):
    """
    Buscador / cartera, abierta a toda sesión: devuelve todos los clientes. ?vendedor= filtra por dueño;
    solo_mios=true deja solo los del usuario del token (vendedor, si viene, tiene prioridad).
    """
    where, params = ["c.eliminado = 0"], []
    if q and q.strip():
        like = f"%{q.strip()}%"
        where.append("(c.nombre LIKE %s OR c.empresa LIKE %s OR c.contacto LIKE %s OR CAST(c.telefono AS CHAR) LIKE %s)")
        params += [like] * 4
    if etapa:
        where.append("cc.etapa = %s")
        params.append(etapa)
    if vendedor:
        where.append(f"{_DUENO_SQL} = %s")
        params.append(vendedor)
    elif solo_mios:
        where.append(f"{_DUENO_SQL} = %s")
        params.append(usuario)

    query = f"""
        SELECT c.id, c.nombre, c.empresa, c.contacto, c.telefono, c.email,
               {_DUENO_SQL} AS vendedor, cc.etapa,
               (SELECT MAX(i.fecha) FROM crm_interacciones i
                 WHERE i.cliente_id = c.id AND i.eliminado = 0) AS ultima_interaccion,
               (SELECT MIN(i.proxima_fecha) FROM crm_interacciones i
                 WHERE i.cliente_id = c.id AND i.eliminado = 0 AND i.seguimiento_cerrado = 0
                   AND i.proxima_fecha IS NOT NULL) AS proximo_seguimiento
        FROM clientes c LEFT JOIN crm_cartera cc ON cc.cliente_id = c.id
        WHERE {' AND '.join(where)}
        ORDER BY c.nombre
        LIMIT %s
    """
    params.append(limit)

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(query, tuple(params))
        return cursor.fetchall()
    except mysql.connector.Error as err:
        _error_db(conn, err, "clientes")
    finally:
        cursor.close()
        conn.close()


@router.get("/crm/clientes/{cliente_id}")
async def crm_cliente_ficha(
    cliente_id: int,
    cotizacion_codigo: Optional[str] = Query(None),
    usuario: str = Depends(usuario_autenticado),
):
    """Ficha: datos, dueno, etapa, últimas 20 interacciones e historial de etapas.
    Con `cotizacion_codigo` las interacciones se limitan a las de esa cotización."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        # Ficha abierta a toda sesión (spec 001, D2/S1): solo 404 si no existe. La escritura sigue
        # protegida en _cliente_autorizado; aquí solo se avisa con puede_editar (misma regla).
        fila = _fila_cliente(cursor, cliente_id)
        if not fila:
            raise HTTPException(status_code=404, detail="Cliente no encontrado")
        puede_editar = bool(puede_operar_cliente(usuario, vendedor_efectivo(fila)))
        folio = ordenes_venta_logica.normalizar_folio_cotizacion(cotizacion_codigo)
        if folio:
            cursor.execute(
                """SELECT id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha, seguimiento_cerrado, cotizacion_codigo
                   FROM crm_interacciones WHERE cliente_id = %s AND eliminado = 0 AND cotizacion_codigo = %s
                   ORDER BY fecha DESC, id DESC LIMIT 20""",
                (cliente_id, folio),
            )
        else:
            cursor.execute(
                """SELECT id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha, seguimiento_cerrado, cotizacion_codigo
                   FROM crm_interacciones WHERE cliente_id = %s AND eliminado = 0
                   ORDER BY fecha DESC, id DESC LIMIT 20""",
                (cliente_id,),
            )
        interacciones = cursor.fetchall()
        cursor.execute(
            """SELECT etapa_anterior, etapa_nueva, usuario, fecha FROM crm_etapas_historial
               WHERE cliente_id = %s ORDER BY fecha DESC, id DESC LIMIT 10""",
            (cliente_id,),
        )
        historial = cursor.fetchall()
        cliente = {k: v for k, v in fila.items() if k not in ("en_cartera", "registrado_por")}
        cliente["vendedor"] = vendedor_efectivo(fila)
        return {"cliente": cliente, "interacciones": interacciones, "historial_etapas": historial, "puede_editar": puede_editar}
    except mysql.connector.Error as err:
        _error_db(conn, err, "ficha")
    finally:
        cursor.close()
        conn.close()


@router.patch("/crm/clientes/{cliente_id}/etapa")
async def crm_cambiar_etapa(cliente_id: int, datos: EtapaCambio, usuario: str = Depends(usuario_autenticado)):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _cliente_autorizado(cursor, cliente_id, usuario)
        anterior = _asegurar_cartera(cursor, fila, usuario)
        cambio = _cambiar_etapa(cursor, cliente_id, anterior, datos.etapa, datos.motivo_perdida, usuario)
        conn.commit()
        if cambio:
            mov_reg.registrar_movimiento(usuario, f"Cambió etapa de {fila['nombre']}: {anterior} → {datos.etapa}", "CRM")
            _alertar(_msg_etapa(usuario, fila, anterior, datos.etapa, datos.motivo_perdida))
        return {"cliente_id": cliente_id, "etapa": datos.etapa, "etapa_anterior": anterior, "cambio": cambio}
    except mysql.connector.Error as err:
        _error_db(conn, err, "etapa")
    finally:
        cursor.close()
        conn.close()


@router.put("/crm/clientes/{cliente_id}/vendedor")
async def crm_asignar_vendedor(cliente_id: int, datos: AsignacionVendedor, usuario: str = Depends(requerir_gerencia)):
    """Asigna o reasigna el cliente a un vendedor (solo gerencia)."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _fila_cliente(cursor, cliente_id)
        if not fila:
            raise HTTPException(status_code=404, detail="Cliente no encontrado")
        cursor.execute("SELECT nombre_usuario FROM usuarios WHERE nombre_usuario = %s", (datos.vendedor,))
        existe = cursor.fetchone()
        if not existe:
            raise HTTPException(status_code=422, detail=f"El usuario '{datos.vendedor}' no existe")
        vendedor = existe["nombre_usuario"]
        if fila.get("en_cartera"):
            cursor.execute("UPDATE crm_cartera SET vendedor = %s WHERE cliente_id = %s", (vendedor, cliente_id))
        else:
            cursor.execute(
                "INSERT INTO crm_cartera (cliente_id, vendedor, etapa) VALUES (%s, %s, 'contacto_inicial')",
                (cliente_id, vendedor),
            )
            cursor.execute(
                "INSERT INTO crm_etapas_historial (cliente_id, etapa_anterior, etapa_nueva, usuario) VALUES (%s, NULL, 'contacto_inicial', %s)",
                (cliente_id, usuario),
            )
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Asignó el cliente {fila['nombre']} a {vendedor}", "CRM")
        anterior = vendedor_efectivo(fila)
        if (anterior or "").strip().lower() != vendedor.strip().lower():
            _alertar(_msg_asignacion(usuario, fila, vendedor, anterior))
        return {"cliente_id": cliente_id, "vendedor": vendedor, "vendedor_anterior": anterior}
    except mysql.connector.Error as err:
        _error_db(conn, err, "asignar")
    finally:
        cursor.close()
        conn.close()


@router.get("/crm/vendedores")
async def crm_vendedores(usuario: str = Depends(usuario_autenticado)):
    """Usuarios activos, para los filtros del CRM (lectura abierta) y la reasignación de gerencia."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT u.nombre_usuario AS vendedor FROM usuarios u
               LEFT JOIN empleados e ON e.usuario = u.nombre_usuario
               WHERE COALESCE(e.estatus, 1) = 1 ORDER BY u.nombre_usuario"""
        )
        return [f["vendedor"] for f in cursor.fetchall()]
    except mysql.connector.Error as err:
        _error_db(conn, err, "vendedores")
    finally:
        cursor.close()
        conn.close()


# ---------- Interacciones ----------

def _validar_y_ligar_cotizacion(cursor, folio: str, cliente_id: int) -> None:
    """Bloquea la cotización y la valida para recibir seguimiento de este cliente. Si no tenía
    cliente, la liga (en la misma transacción que la interacción)."""
    cursor.execute(
        "SELECT id, cliente_id, COALESCE(vendido, 0) AS vendido, COALESCE(cancelada, 0) AS cancelada FROM cotizaciones WHERE codigo_cotizacion = %s FOR UPDATE",
        (folio,),
    )
    cot = cursor.fetchone()
    if not cot:
        raise HTTPException(status_code=422, detail=f"La cotización {folio} no existe")
    ligado = cot.get("cliente_id")
    if ligado is not None and int(ligado) != cliente_id:
        raise HTTPException(status_code=422, detail=f"La cotización {folio} pertenece a otro cliente")
    if int(cot.get("cancelada") or 0):
        raise HTTPException(status_code=409, detail=f"La cotización {folio} está cancelada")
    if int(cot.get("vendido") or 0):
        raise HTTPException(status_code=409, detail=f"La cotización {folio} ya está vendida")
    if ligado is None:
        cursor.execute(
            "UPDATE cotizaciones SET cliente_id = %s WHERE codigo_cotizacion = %s AND cliente_id IS NULL",
            (cliente_id, folio),
        )
        if cursor.rowcount < 1:
            raise HTTPException(status_code=409, detail=f"La cotización {folio} acaba de ligarse a otro cliente")


@router.post("/crm/interacciones")
async def crm_registrar_interaccion(datos: InteraccionNueva, usuario: str = Depends(usuario_autenticado)):
    """
    Registra una interacción. Si el cliente no estaba en el CRM entra en
    'contacto_inicial'. Los seguimientos abiertos del cliente se cierran: esta
    interacción es el seguimiento. Opcionalmente cambia la etapa en la misma captura.
    Con `cotizacion_codigo` la interacción da seguimiento a esa cotización: solo se cierran los
    seguimientos de ese folio (no los demás del cliente) y, si la cotización no tenía cliente, se liga.
    Sin folio es una interacción general del cliente: cierra solo los seguimientos generales
    (los que no están atados a una cotización), para no tumbar los pendientes de cada cotización.
    """
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _cliente_autorizado(cursor, datos.cliente_id, usuario)
        folio = datos.cotizacion_codigo
        if folio:
            _validar_y_ligar_cotizacion(cursor, folio, datos.cliente_id)
        etapa_actual = _asegurar_cartera(cursor, fila, usuario)

        if folio:
            cursor.execute(
                "UPDATE crm_interacciones SET seguimiento_cerrado = 1, version = version + 1 WHERE cliente_id = %s AND cotizacion_codigo = %s AND seguimiento_cerrado = 0 AND eliminado = 0",
                (datos.cliente_id, folio),
            )
        else:
            cursor.execute(
                "UPDATE crm_interacciones SET seguimiento_cerrado = 1, version = version + 1 "
                "WHERE cliente_id = %s AND cotizacion_codigo IS NULL AND seguimiento_cerrado = 0 AND eliminado = 0",
                (datos.cliente_id,),
            )
        cerrados = cursor.rowcount

        valores = (datos.cliente_id, usuario, datos.tipo, datos.fecha or ahora_mx(), datos.resultado,
                   datos.notas, datos.proxima_accion, datos.proxima_fecha)
        if folio:
            cursor.execute(
                """INSERT INTO crm_interacciones
                   (cliente_id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha, cotizacion_codigo)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                valores + (folio,),
            )
        else:
            cursor.execute(
                """INSERT INTO crm_interacciones
                   (cliente_id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                valores,
            )
        nuevo_id = cursor.lastrowid

        etapa_final = etapa_actual
        cambio_etapa = False
        if datos.etapa:
            cambio_etapa = _cambiar_etapa(cursor, datos.cliente_id, etapa_actual, datos.etapa, datos.motivo_perdida, usuario)
            etapa_final = datos.etapa

        conn.commit()
        sufijo = f" (cotización {folio})" if folio else ""
        mov_reg.registrar_movimiento(usuario, f"Registró {datos.tipo} con {fila['nombre']}{sufijo}", "CRM")
        _alertar(_msg_interaccion(usuario, fila, datos, etapa_actual, etapa_final, cambio_etapa))
        respuesta = {
            "id": nuevo_id,
            "cliente_id": datos.cliente_id,
            "etapa": etapa_final,
            "seguimientos_cerrados": max(cerrados or 0, 0),
        }
        if folio:
            respuesta["cotizacion_codigo"] = folio
        return respuesta
    except mysql.connector.Error as err:
        _error_db(conn, err, "registrar")
    finally:
        cursor.close()
        conn.close()


@router.get("/crm/interacciones")
async def crm_bitacora(
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    vendedor: Optional[List[str]] = Query(None),
    tipo: Optional[List[TipoLectura]] = Query(None),
    resultado: Optional[List[Resultado]] = Query(None),
    q: Optional[str] = Query(None, max_length=crm_busqueda.Q_MAX),
    cliente_id: Optional[int] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    usuario: str = Depends(usuario_autenticado),
):
    """
    Bitácora filtrable. Con cliente_id devuelve todo el historial de ese cliente
    (si es de tu cartera o eres gerencia/developer). Sin cliente_id trae la del equipo
    (lectura abierta); ?vendedor= filtra.
    """
    desde, hasta = validar_rango(desde, hasta)
    where = ["i.eliminado = 0", "i.fecha >= %s", "i.fecha < %s"]
    params = [desde, hasta + timedelta(days=1)]

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        if cliente_id is not None:
            _cliente_autorizado(cursor, cliente_id, usuario, lectura=True)
            where.append("i.cliente_id = %s")
            params.append(cliente_id)

        if vendedor:  # la bitácora de todo el equipo es de lectura abierta; ?vendedor= solo filtra
            frag, vals = _en("i.vendedor", vendedor)
            where.append(frag)
            params += vals
        if tipo:
            frag, vals = _en("i.tipo", tipo)
            where.append(frag)
            params += vals
        if resultado:
            frag, vals = _en("i.resultado", resultado)
            where.append(frag)
            params += vals
        busqueda = crm_busqueda.fragmento_busqueda(
            q, ["c.nombre", "c.empresa", "i.notas", "i.proxima_accion", "i.cotizacion_codigo"])
        if busqueda:
            where.append(busqueda[0])
            params += busqueda[1]

        filtro = " AND ".join(where)
        cursor.execute(
            f"SELECT COUNT(*) AS total FROM crm_interacciones i LEFT JOIN clientes c ON c.id = i.cliente_id WHERE {filtro}",
            tuple(params))
        total = (cursor.fetchone() or {}).get("total", 0)
        cursor.execute(
            f"""SELECT i.id, i.cliente_id, c.nombre AS cliente, i.vendedor, i.tipo, i.fecha, i.resultado,
                       i.notas, i.proxima_accion, i.proxima_fecha, i.seguimiento_cerrado,
                       i.cotizacion_codigo,
                       i.version, i.editado_por, i.fecha_editado
                FROM crm_interacciones i LEFT JOIN clientes c ON c.id = i.cliente_id
                WHERE {filtro}
                ORDER BY i.fecha DESC, i.id DESC LIMIT %s OFFSET %s""",
            tuple(params + [limit, offset]),
        )
        return {"total": total, "limit": limit, "offset": offset, "items": cursor.fetchall()}
    except mysql.connector.Error as err:
        _error_db(conn, err, "bitácora")
    finally:
        cursor.close()
        conn.close()


@router.get("/crm/interacciones/exportar")
async def crm_exportar_bitacora(
    vendedor: Optional[List[str]] = Query(None),
    tipo: Optional[List[TipoLectura]] = Query(None),
    usuario: str = Depends(requerir_gerencia),
):
    """
    Excel de la bitácora, solo gerencia. El periodo NO lo elige el cliente: siempre
    es el mes en curso (día 1 a hoy, hora de México). Respeta los filtros de vendedor
    y tipo. Si pasa de CRM_EXPORT_MAX_FILAS responde 422 para que se acote el filtro.
    """
    desde, hasta = crm_exportacion.rango_mes_en_curso(hoy_mx())
    where = ["i.eliminado = 0", "i.fecha >= %s", "i.fecha < %s"]
    params = [desde, hasta + timedelta(days=1)]
    if vendedor:
        frag, vals = _en("i.vendedor", vendedor)
        where.append(frag)
        params += vals
    if tipo:
        frag, vals = _en("i.tipo", tipo)
        where.append(frag)
        params += vals

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""SELECT i.fecha, i.vendedor, c.nombre AS cliente, i.tipo, i.resultado, i.notas,
                       i.proxima_accion, i.proxima_fecha, i.seguimiento_cerrado, cc.etapa,
                       i.cotizacion_codigo
                FROM crm_interacciones i
                LEFT JOIN clientes c ON c.id = i.cliente_id
                LEFT JOIN crm_cartera cc ON cc.cliente_id = i.cliente_id
                WHERE {' AND '.join(where)}
                ORDER BY i.fecha DESC, i.id DESC LIMIT %s""",
            tuple(params + [EXPORT_MAX_FILAS + 1]),
        )
        filas = cursor.fetchall()
    except mysql.connector.Error as err:
        _error_db(conn, err, "exportar bitácora")
    finally:
        cursor.close()
        conn.close()

    if len(filas) > EXPORT_MAX_FILAS:
        raise HTTPException(
            status_code=422,
            detail=f"Hay más de {EXPORT_MAX_FILAS} interacciones en el mes; filtra por vendedor o tipo para descargar.",
        )
    contenido = crm_exportacion.construir_libro(filas, desde, hasta, ahora_mx(), _RESULTADOS_TXT)
    nombre = f"crm-bitacora-{desde.strftime('%Y-%m')}.xlsx"
    return Response(
        content=contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={nombre}"},
    )


def _interaccion_autorizada(cursor, interaccion_id: int, usuario: str, accion: str, solo_autor: bool = False):
    """404 si no existe. Editar (solo_autor=False): cualquier sesión, salvo developer sobre lo ajeno (403); la
    fila trae `ajeno`. Eliminar (solo_autor=True): únicamente el autor o gerencia (403)."""
    cursor.execute(
        """SELECT i.id, i.vendedor, COALESCE(cc.vendedor, i.vendedor) AS dueno, c.nombre AS cliente,
                  i.version, i.editado_por
           FROM crm_interacciones i
           LEFT JOIN crm_cartera cc ON cc.cliente_id = i.cliente_id
           LEFT JOIN clientes c ON c.id = i.cliente_id
           WHERE i.id = %s AND i.eliminado = 0""",
        (interaccion_id,),
    )
    fila = cursor.fetchone()
    if not fila:
        raise HTTPException(status_code=404, detail="Interacción no encontrada")
    if solo_autor:
        if not es_gerencia(usuario) and _yo(usuario) != _yo(fila.get("vendedor")):
            raise HTTPException(status_code=403, detail=f"Solo el autor o gerencia pueden {accion} esta interacción")
        fila["ajeno"] = _yo(usuario) != _yo(fila.get("vendedor"))
    else:
        fila["ajeno"] = clasificar_cambio(usuario, (fila.get("vendedor"), fila.get("dueno")))
    return fila


@router.patch("/crm/interacciones/{interaccion_id}")
async def crm_editar_interaccion(interaccion_id: int, datos: InteraccionEditar, usuario: str = Depends(usuario_autenticado)):
    """Edita notas / resultado / próxima acción o marca el seguimiento como hecho. Cualquier sesión puede aplicar
    cambios (también sobre las de otros: queda en mov_reg, en editado_por y se avisa); developer solo lo suyo.
    Con `version` distinta a la actual → 409 (alguien la cambió antes)."""
    campos = {k: getattr(datos, k) for k in datos.model_fields_set if k != "version"}
    if not campos:
        raise HTTPException(status_code=422, detail="No se envió ningún campo para actualizar")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _interaccion_autorizada(cursor, interaccion_id, usuario, "editar")

        # Orden fijo de columnas: el nombre sale del schema, nunca del cliente.
        columnas = [c for c in ("resultado", "notas", "proxima_accion", "proxima_fecha", "seguimiento_cerrado") if c in campos]
        valores = [int(campos[c]) if c == "seguimiento_cerrado" else campos[c] for c in columnas]
        sql = (f"UPDATE crm_interacciones SET {', '.join(f'{c} = %s' for c in columnas)}, "
               "version = version + 1, editado_por = %s, fecha_editado = %s WHERE id = %s AND eliminado = 0")
        params = valores + [usuario, ahora_mx(), interaccion_id]
        if datos.version is not None:
            sql += " AND version = %s"
            params.append(datos.version)
        cursor.execute(sql, tuple(params))
        if datos.version is not None and cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=409, detail="Alguien modificó este seguimiento antes que tú. Recarga y vuelve a intentar")
        conn.commit()
        sufijo = f" (actividad de {fila.get('dueno')})" if fila["ajeno"] else ""
        mov_reg.registrar_movimiento(
            usuario, f"Editó la interacción CRM {interaccion_id} con {fila.get('cliente')} ({', '.join(columnas)}){sufijo}", "CRM")
        if debe_avisar_cambio_ajeno(usuario, fila["ajeno"], fila.get("editado_por")):
            _alertar(
                "🔀 <b>CRM · Cambio sobre seguimiento ajeno</b>\n\n"
                f"• <b>Interacción:</b> <code>{interaccion_id}</code>\n"
                f"• <b>Cliente:</b> {_esc(fila.get('cliente'))}\n"
                f"• <b>Dueño:</b> {_esc(fila.get('dueno'))}\n"
                f"• <b>Cambió:</b> {_esc(usuario)}"
            )
        return {"id": interaccion_id, "actualizados": columnas, "version": int(fila.get("version") or 1) + 1}
    except mysql.connector.Error as err:
        _error_db(conn, err, "editar")
    finally:
        cursor.close()
        conn.close()


@router.delete("/crm/interacciones/{interaccion_id}")
async def crm_eliminar_interaccion(interaccion_id: int, usuario: str = Depends(usuario_autenticado)):
    """
    Borrado lógico: deja de contar en bitácora, seguimientos y métricas. Solo lo puede
    hacer el autor o gerencia. No revierte la etapa.
    """
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _interaccion_autorizada(cursor, interaccion_id, usuario, "eliminar", solo_autor=True)
        cursor.execute("UPDATE crm_interacciones SET eliminado = 1 WHERE id = %s AND eliminado = 0", (interaccion_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Interacción no encontrada")
        conn.commit()
        mov_reg.registrar_movimiento(
            usuario, f"Eliminó la interacción CRM {interaccion_id} con {fila.get('cliente')}", "CRM")
        if es_gerencia(usuario):  # los vendedores que borran lo suyo solo dejan mov_reg
            _alertar(
                "🗑️ <b>CRM · Interacción eliminada</b>\n\n"
                f"• <b>Interacción:</b> <code>{interaccion_id}</code>\n"
                f"• <b>Usuario:</b> {_esc(usuario)}"
            )
        return {"id": interaccion_id, "eliminado": True}
    except mysql.connector.Error as err:
        _error_db(conn, err, "eliminar")
    finally:
        cursor.close()
        conn.close()


# ---------- Seguimientos ----------

@router.get("/crm/seguimientos")
async def crm_seguimientos(
    vendedor: Optional[str] = None,
    q: Optional[str] = Query(None, max_length=crm_busqueda.Q_MAX),
    tipo: Optional[List[TipoLectura]] = Query(None),
    estado: Optional[List[EstadoSeguimiento]] = Query(None),
    usuario: str = Depends(usuario_autenticado),
):
    """
    Seguimientos abiertos (vencidos, de hoy y de los próximos 7 días). Se asignan
    al dueno actual del cliente, así una reasignación mueve también sus pendientes.
    Lectura abierta: los de todo el equipo; ?vendedor= filtra.
    """
    hoy = hoy_mx()
    dueno = "COALESCE(cc.vendedor, i.vendedor)"
    where = ["i.eliminado = 0", "i.seguimiento_cerrado = 0", "i.proxima_fecha IS NOT NULL", "i.proxima_fecha <= %s"]
    params = [hoy + timedelta(days=DIAS_PROXIMOS)]
    if vendedor:
        where.append(f"{dueno} = %s")
        params.append(vendedor)
    if tipo:
        frag, vals = _en("i.tipo", tipo)
        where.append(frag)
        params += vals
    busqueda = crm_busqueda.fragmento_busqueda(
        q, ["c.nombre", "c.empresa", "i.proxima_accion", "i.notas", "CAST(c.telefono AS CHAR)", "c.email", "i.cotizacion_codigo"])
    if busqueda:
        where.append(busqueda[0])
        params += busqueda[1]

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        # Los prospectos (aún no convertidos) tienen su propio seguimiento pendiente en
        # prospectos_seguimientos. Van en una lista aparte para no confundirlos con clientes;
        # el panel suma ambos en los contadores. Se consulta antes del CRM para que la última
        # consulta ejecutada siga siendo la de crm_interacciones (compatibilidad con pruebas).
        hasta = hoy + timedelta(days=DIAS_PROXIMOS)
        filas_prosp = prospectos_agenda.pendientes(
            cursor, vendedor=vendedor, tipos=list(tipo) if tipo else None, hasta=hasta, q=q)
        cursor.execute(
            f"""SELECT i.id, i.cliente_id, c.nombre AS cliente, c.empresa, c.telefono, c.email,
                       {dueno} AS vendedor, i.vendedor AS autor, i.tipo, i.fecha, i.resultado, i.notas,
                       i.proxima_accion, i.proxima_fecha, cc.etapa, i.cotizacion_codigo,
                       i.version, i.editado_por, i.fecha_editado
                FROM crm_interacciones i
                LEFT JOIN clientes c ON c.id = i.cliente_id
                LEFT JOIN crm_cartera cc ON cc.cliente_id = i.cliente_id
                WHERE {' AND '.join(where)}
                ORDER BY i.proxima_fecha, i.id""",
            tuple(params),
        )
        resultado = crm_metricas.agrupar_seguimientos(cursor.fetchall(), hoy)
        resultado["prospectos"] = crm_metricas.agrupar_seguimientos(filas_prosp, hoy)
        if estado:  # se aplica tras agrupar: mismas fronteras; el grupo descartado queda vacío y cuenta 0
            for bloque in (resultado, resultado["prospectos"]):
                for grupo in ("vencidos", "hoy", "proximos"):
                    if grupo not in estado:
                        bloque[grupo] = []
                        bloque["totales"][grupo] = 0
        resultado["fecha"] = hoy.isoformat()
        return resultado
    except mysql.connector.Error as err:
        _error_db(conn, err, "seguimientos")
    finally:
        cursor.close()
        conn.close()


# ---------- Agenda / Calendario ----------

def _evento_autorizado(cursor, evento_id: int, usuario: str, solo_autor: bool = False):
    """404 si no existe. Editar (solo_autor=False): cualquier sesión, salvo developer sobre lo ajeno (403);
    ya no depende de la cartera del cliente. Eliminar (solo_autor=True): autor o gerencia (403).
    La fila trae `ajeno`."""
    cursor.execute(
        """SELECT e.id, e.cliente_id, e.vendedor, e.tipo, e.titulo, e.descripcion,
                  e.inicio, e.fin, e.todo_dia, e.estado, e.origen_seguimiento_id,
                  c.nombre AS cliente, e.version, e.editado_por
           FROM crm_eventos e LEFT JOIN clientes c ON c.id = e.cliente_id
           WHERE e.id = %s AND e.eliminado = 0""",
        (evento_id,),
    )
    fila = cursor.fetchone()
    if not fila:
        raise HTTPException(status_code=404, detail="Evento no encontrado")
    if solo_autor:
        if not es_gerencia(usuario) and _yo(usuario) != _yo(fila.get("vendedor")):
            raise HTTPException(status_code=403, detail="Solo el autor o gerencia pueden eliminar este evento")
        fila["ajeno"] = _yo(usuario) != _yo(fila.get("vendedor"))
    else:
        fila["ajeno"] = clasificar_cambio(usuario, (fila.get("vendedor"),))
    return fila


def _msg_evento(accion: str, usuario: str, titulo: str, cliente, tipo, inicio) -> str:
    icono = {"creó": "🗓️", "movió": "🔀", "cerró": "✅", "canceló": "🚫", "eliminó": "🗑️"}.get(accion, "🗓️")
    destino = _esc(cliente) if cliente else "Tarea interna"
    return "\n".join([
        f"{icono} <b>CRM · Evento {accion}</b>",
        "",
        f"• <b>Título:</b> {_esc(titulo)}",
        f"• <b>Cliente:</b> {destino}",
        f"• <b>Tipo:</b> {_esc(tipo)}",
        f"• <b>Inicio:</b> {_esc(inicio)}",
        f"• <b>Usuario:</b> {_esc(usuario)}",
    ])


@router.get("/crm/agenda")
async def crm_agenda(
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    vendedor: Optional[str] = None,
    tipo: Optional[List[TipoEvento]] = Query(None),
    incluir_seguimientos: bool = True,
    usuario: str = Depends(usuario_autenticado),
):
    """
    Feed del calendario: eventos con hora en [desde, hasta] + seguimientos
    abiertos (proxima_fecha en el rango) como bloques de todo el día.
    Lectura abierta: la agenda de todo el equipo; ?vendedor= filtra.
    """
    desde, hasta = validar_rango(desde, hasta)
    ini_dt = datetime(desde.year, desde.month, desde.day)
    fin_dt = datetime(hasta.year, hasta.month, hasta.day) + timedelta(days=1)

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        prospectos_pend = []
        if incluir_seguimientos:
            # Se consulta antes de eventos para conservar el orden de consultas previo (eventos y luego CRM).
            prospectos_pend = prospectos_agenda.pendientes(
                cursor, vendedor=vendedor, tipos=list(tipo) if tipo else None, desde=desde, hasta=hasta)
        where = ["e.eliminado = 0", "e.inicio >= %s", "e.inicio < %s"]
        params: list = [ini_dt, fin_dt]
        if vendedor:
            where.append("e.vendedor = %s")
            params.append(vendedor)
        if tipo:
            frag, vals = _en("e.tipo", list(tipo))
            where.append(frag)
            params += vals
        filtro = " AND ".join(where)
        cursor.execute(
            f"""SELECT e.id, e.cliente_id, c.nombre AS cliente, e.vendedor, e.tipo,
                       e.titulo, e.descripcion, e.inicio, e.fin, e.todo_dia, e.estado,
                       e.origen_seguimiento_id, e.version, e.editado_por, e.fecha_editado
                FROM crm_eventos e LEFT JOIN clientes c ON c.id = e.cliente_id
                WHERE {filtro}
                ORDER BY e.inicio, e.id""",
            tuple(params),
        )
        eventos = cursor.fetchall()

        seguimientos = []
        if incluir_seguimientos:
            dueno = "COALESCE(cc.vendedor, i.vendedor)"
            w_seg = ["i.eliminado = 0", "i.seguimiento_cerrado = 0",
                     "i.proxima_fecha IS NOT NULL", "i.proxima_fecha >= %s", "i.proxima_fecha <= %s"]
            p_seg: list = [desde, hasta]
            if vendedor:
                w_seg.append(f"{dueno} = %s")
                p_seg.append(vendedor)
            cursor.execute(
                f"""SELECT i.id AS seguimiento_id, i.cliente_id, c.nombre AS cliente,
                           {dueno} AS vendedor, i.tipo, i.cotizacion_codigo,
                           i.proxima_accion AS titulo, i.notas AS descripcion,
                           i.proxima_fecha, cc.etapa, i.version, i.editado_por, i.fecha_editado
                    FROM crm_interacciones i
                    LEFT JOIN clientes c ON c.id = i.cliente_id
                    LEFT JOIN crm_cartera cc ON cc.cliente_id = i.cliente_id
                    WHERE {' AND '.join(w_seg)}
                    ORDER BY i.proxima_fecha, i.id""",
                tuple(p_seg),
            )
            seguimientos = cursor.fetchall()
        return {"desde": desde.isoformat(), "hasta": hasta.isoformat(),
                "eventos": eventos, "seguimientos": seguimientos, "prospectos": prospectos_pend}
    except mysql.connector.Error as err:
        _error_db(conn, err, "agenda")
    finally:
        cursor.close()
        conn.close()


@router.post("/crm/eventos")
async def crm_crear_evento(datos: EventoNuevo, usuario: str = Depends(usuario_autenticado)):
    """Crea una cita o tarea, con cliente (valida cartera) o interna (cliente_id null)."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        nombre_cliente = None
        if datos.cliente_id is not None:
            fila = _cliente_autorizado(cursor, datos.cliente_id, usuario)
            nombre_cliente = fila.get("nombre")
        cursor.execute(
            """INSERT INTO crm_eventos
               (cliente_id, vendedor, tipo, titulo, descripcion, inicio, fin, todo_dia, origen_seguimiento_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (datos.cliente_id, usuario, datos.tipo, datos.titulo.strip(), datos.descripcion,
             datos.inicio, datos.fin, int(bool(datos.todo_dia)), datos.origen_seguimiento_id),
        )
        nuevo_id = cursor.lastrowid
        conn.commit()
        mov_reg.registrar_movimiento(
            usuario,
            f"Agendó {datos.tipo} '{datos.titulo.strip()}'" + (f" con {nombre_cliente}" if nombre_cliente else " (interna)"),
            "CRM",
        )
        _alertar(_msg_evento("creó", usuario, datos.titulo.strip(), nombre_cliente, datos.tipo, datos.inicio))
        return {"id": nuevo_id, "cliente_id": datos.cliente_id, "inicio": datos.inicio}
    except mysql.connector.Error as err:
        _error_db(conn, err, "crear-evento")
    finally:
        cursor.close()
        conn.close()


@router.patch("/crm/eventos/{evento_id}")
async def crm_editar_evento(evento_id: int, datos: EventoEditar, usuario: str = Depends(usuario_autenticado)):
    """Edita título/descripción/tipo/fechas o cambia estado. Mover = mandar inicio/fin nuevos. Cualquier sesión
    puede aplicar cambios a un evento ajeno (queda en mov_reg y editado_por; developer solo lo suyo). Con
    `version` distinta a la actual → 409."""
    campos = {k: getattr(datos, k) for k in datos.model_fields_set if k != "version"}
    if not campos:
        raise HTTPException(status_code=422, detail="No se envió ningún campo para actualizar")
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _evento_autorizado(cursor, evento_id, usuario)
        nuevo_inicio = campos.get("inicio", fila["inicio"])
        nuevo_fin = campos.get("fin", fila["fin"])
        if nuevo_inicio is not None and nuevo_fin is not None and nuevo_fin < nuevo_inicio:
            raise HTTPException(status_code=422, detail="El fin no puede ser anterior al inicio")
        columnas = [c for c in ("tipo", "titulo", "descripcion", "inicio", "fin", "todo_dia", "estado") if c in campos]
        valores = []
        for c in columnas:
            v = campos[c]
            if c == "todo_dia":
                v = int(bool(v))
            if c == "titulo" and isinstance(v, str):
                v = v.strip()
            valores.append(v)
        sql = (f"UPDATE crm_eventos SET {', '.join(f'{c} = %s' for c in columnas)}, "
               "version = version + 1, editado_por = %s, fecha_editado = %s WHERE id = %s AND eliminado = 0")
        params = valores + [usuario, ahora_mx(), evento_id]
        if datos.version is not None:
            sql += " AND version = %s"
            params.append(datos.version)
        cursor.execute(sql, tuple(params))
        if datos.version is not None and cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=409, detail="Alguien modificó este evento antes que tú. Recarga y vuelve a intentar")
        conn.commit()
        sufijo = f" (evento de {fila['vendedor']})" if fila["ajeno"] else ""
        if "estado" in campos and campos["estado"] in ("hecho", "cancelado"):
            mov_reg.registrar_movimiento(usuario, f"{'Cerró' if campos['estado'] == 'hecho' else 'Canceló'} el evento '{fila['titulo']}'{sufijo}", "CRM")
            _alertar(_msg_evento("cerró" if campos["estado"] == "hecho" else "canceló",
                                 usuario, fila["titulo"], fila.get("cliente"), fila["tipo"], fila["inicio"]))
        elif "inicio" in campos or "fin" in campos:
            mov_reg.registrar_movimiento(usuario, f"Movió el evento '{fila['titulo']}' al {nuevo_inicio}{sufijo}", "CRM")
        elif fila["ajeno"]:
            mov_reg.registrar_movimiento(usuario, f"Editó el evento '{fila['titulo']}' ({', '.join(columnas)}){sufijo}", "CRM")
        if debe_avisar_cambio_ajeno(usuario, fila["ajeno"], fila.get("editado_por")):
            _alertar(
                "🔀 <b>CRM · Cambio sobre evento ajeno</b>\n\n"
                f"• <b>Evento:</b> {_esc(fila['titulo'])}\n"
                f"• <b>Dueño:</b> {_esc(fila['vendedor'])}\n"
                f"• <b>Cambió:</b> {_esc(usuario)}"
            )
        return {"id": evento_id, "actualizados": columnas, "version": int(fila.get("version") or 1) + 1}
    except mysql.connector.Error as err:
        _error_db(conn, err, "editar-evento")
    finally:
        cursor.close()
        conn.close()


@router.delete("/crm/eventos/{evento_id}")
async def crm_eliminar_evento(evento_id: int, usuario: str = Depends(usuario_autenticado)):
    """Borrado lógico: autor o gerencia."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _evento_autorizado(cursor, evento_id, usuario, solo_autor=True)
        cursor.execute("UPDATE crm_eventos SET eliminado = 1 WHERE id = %s AND eliminado = 0", (evento_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Evento no encontrado")
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Eliminó el evento '{fila['titulo']}'", "CRM")
        _alertar(_msg_evento("eliminó", usuario, fila["titulo"], fila.get("cliente"), fila["tipo"], fila["inicio"]))
        return {"id": evento_id, "eliminado": True}
    except mysql.connector.Error as err:
        _error_db(conn, err, "eliminar-evento")
    finally:
        cursor.close()
        conn.close()


# ---------- Métricas (gerencia) ----------

@router.get("/crm/metricas/resumen")
async def crm_metricas_resumen(
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    vendedor: Optional[List[str]] = Query(None),
    tipo: Optional[List[TipoLectura]] = Query(None),
    usuario: str = Depends(usuario_autenticado),
):
    """Totales por tipo, tabla por vendedor, serie diaria y seguimientos vencidos."""
    desde, hasta = validar_rango(desde, hasta)
    where = ["i.eliminado = 0", "i.fecha >= %s", "i.fecha < %s"]
    params = [desde, hasta + timedelta(days=1)]
    if vendedor:
        frag, vals = _en("i.vendedor", vendedor)
        where.append(frag)
        params += vals
    if tipo:
        frag, vals = _en("i.tipo", tipo)
        where.append(frag)
        params += vals
    filtro = " AND ".join(where)

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""SELECT i.vendedor, i.tipo, DATE(i.fecha) AS dia, COUNT(*) AS total
                FROM crm_interacciones i WHERE {filtro}
                GROUP BY i.vendedor, i.tipo, DATE(i.fecha)""",
            tuple(params),
        )
        conteos = cursor.fetchall()

        cursor.execute(
            f"""SELECT i.vendedor, COUNT(DISTINCT i.cliente_id) AS clientes
                FROM crm_interacciones i WHERE {filtro} GROUP BY i.vendedor""",
            tuple(params),
        )
        clientes = cursor.fetchall()

        # Vencidos: foto de hoy, sin importar el periodo; por dueno actual del cliente.
        w_venc = ["i.eliminado = 0", "i.seguimiento_cerrado = 0", "i.proxima_fecha < %s"]
        p_venc = [hoy_mx()]
        if vendedor:
            frag, vals = _en("COALESCE(cc.vendedor, i.vendedor)", vendedor)
            w_venc.append(frag)
            p_venc += vals
        cursor.execute(
            f"""SELECT COALESCE(cc.vendedor, i.vendedor) AS vendedor, COUNT(*) AS vencidos
                FROM crm_interacciones i LEFT JOIN crm_cartera cc ON cc.cliente_id = i.cliente_id
                WHERE {' AND '.join(w_venc)} GROUP BY COALESCE(cc.vendedor, i.vendedor)""",
            tuple(p_venc),
        )
        vencidos = cursor.fetchall()

        movimientos = _movimientos_etapa(cursor, desde, hasta, vendedor, por_vendedor=True)
        return crm_metricas.armar_resumen(conteos, clientes, vencidos, movimientos, desde, hasta)
    except mysql.connector.Error as err:
        _error_db(conn, err, "resumen")
    finally:
        cursor.close()
        conn.close()


def _movimientos_etapa(cursor, desde, hasta, vendedor, por_vendedor: bool):
    where = ["h.fecha >= %s", "h.fecha < %s"]
    params = [desde, hasta + timedelta(days=1)]
    if vendedor:
        frag, vals = _en("cc.vendedor", vendedor)
        where.append(frag)
        params += vals
    columnas = "cc.vendedor, h.etapa_nueva" if por_vendedor else "h.etapa_nueva"
    cursor.execute(
        f"""SELECT {'cc.vendedor AS vendedor, ' if por_vendedor else ''}h.etapa_nueva AS etapa, COUNT(*) AS total
            FROM crm_etapas_historial h LEFT JOIN crm_cartera cc ON cc.cliente_id = h.cliente_id
            WHERE {' AND '.join(where)} GROUP BY {columnas}""",
        tuple(params),
    )
    return cursor.fetchall()


@router.get("/crm/metricas/embudo")
async def crm_metricas_embudo(
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    vendedor: Optional[List[str]] = Query(None),
    usuario: str = Depends(usuario_autenticado),
):
    """Clientes por etapa hoy (por vendedor) y entradas a cada etapa en el periodo."""
    desde, hasta = validar_rango(desde, hasta)
    where, params = ["1=1"], []
    if vendedor:
        frag, vals = _en("cc.vendedor", vendedor)
        where.append(frag)
        params += vals

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""SELECT cc.vendedor, cc.etapa, COUNT(*) AS total FROM crm_cartera cc
                WHERE {' AND '.join(where)} GROUP BY cc.vendedor, cc.etapa""",
            tuple(params),
        )
        actual = cursor.fetchall()
        movimientos = _movimientos_etapa(cursor, desde, hasta, vendedor, por_vendedor=False)
        resultado = crm_metricas.armar_embudo(actual, movimientos)

        # Prospectos capturados en Mis Seguimientos → Prospectos durante el periodo.
        w_pros = ["eliminado = 0", "creado >= %s", "creado < %s"]
        p_pros = [desde, hasta + timedelta(days=1)]
        if vendedor:
            frag, vals = _en("vendedor", vendedor)
            w_pros.append(frag)
            p_pros += vals
        cursor.execute(
            f"""SELECT vendedor, COUNT(*) AS total FROM prospectos
                WHERE {' AND '.join(w_pros)} GROUP BY vendedor""",
            tuple(p_pros),
        )
        resultado["prospectos_nuevos"] = crm_metricas.armar_prospectos_nuevos(cursor.fetchall())
        resultado.update({"desde": desde.isoformat(), "hasta": hasta.isoformat()})
        return resultado
    except mysql.connector.Error as err:
        _error_db(conn, err, "embudo")
    finally:
        cursor.close()
        conn.close()
