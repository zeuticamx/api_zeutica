# Prospectos: perfiles con los mismos datos que un cliente, con seguimiento propio
# y conversión a cliente en un clic.
#
# Flujo de etapas: nuevo -> contactado -> cotizacion -> convertido.
#   - contactado exige medio_contacto (whatsapp|correo|llamada).
#   - convertido solo lo pone POST /prospectos/{id}/convertir (automático).
# Permisos: cualquier sesión ve todos los prospectos (la ficha también). Escritura abierta al
# equipo SIN quitarle el dueño (vendedor): gerencia siempre y cualquier sesión de nivel ventas;
# developer sigue en solo lectura sobre prospectos ajenos. Reasignar (vendedor) y eliminar el
# prospecto quedan solo para gerencia o el vendedor asignado; eliminar un seguimiento, para su
# autor o gerencia.
import asyncio
import html
import os
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional, Union

import mysql.connector
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from servicios import mov_reg, domicilio_logica
from servicios.permisos import NIVEL_DEVELOPER, es_gerencia, nivel_usuario, usuario_autenticado
from servicios.telegram.notificacion import send_telegram_alert
from servicios.errores_db import detalle_error_db

router = APIRouter(tags=["/prospectos"], responses={404: {"Mensaje": "No encontrado"}})
load_dotenv()

# Fecha de hoy en México (mismo criterio que routers/crm.py para las fechas compromiso).
try:
    from zoneinfo import ZoneInfo
    _TZ_MX = ZoneInfo("America/Mexico_City")
except Exception:
    _TZ_MX = timezone(timedelta(hours=-6))


def hoy_mx() -> date:
    return datetime.now(_TZ_MX).date()

_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql", "prospectos_schema.sql")

Etapa = Literal["nuevo", "contactado", "cotizacion", "convertido"]
Medio = Literal["whatsapp", "correo", "llamada"]
TipoSeg = Literal["llamada", "correo", "whatsapp", "reunion"]
ResultadoSeg = Literal["contesto", "no_contesto", "interesado", "no_interesado", "pidio_cotizacion"]

# Transiciones manuales permitidas (convertido nunca es manual).
TRANSICIONES = {
    "nuevo": ("contactado", "cotizacion"),
    "contactado": ("cotizacion",),
    "cotizacion": (),
    "convertido": (),
}


def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
    )


def crear_tablas_prospectos():
    """Crea las tablas de prospectos si no existen (se llama en el lifespan). Idempotente."""
    with open(_SCHEMA_PATH, encoding="utf-8") as f:
        lineas = [l for l in f if not l.strip().startswith("--")]
    statements = [s.strip() for s in "".join(lineas).split(";") if s.strip()]
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        for stmt in statements:
            cursor.execute(stmt)
        # Tablas anteriores al borrado lógico de seguimientos.
        cursor.execute("SHOW COLUMNS FROM prospectos_seguimientos LIKE 'eliminado'")
        if not cursor.fetchall():
            cursor.execute("ALTER TABLE prospectos_seguimientos ADD COLUMN eliminado TINYINT(1) NOT NULL DEFAULT 0")
        # Tablas anteriores al domicilio estructurado: columnas nuevas y `cp` de INT a texto.
        domicilio_logica.asegurar_columnas_domicilio(cursor, "prospectos")
        conn.commit()
        print("Tablas de prospectos verificadas/creadas.")
    except mysql.connector.Error as err:
        conn.rollback()
        print(f"Error creando tablas de prospectos: {err}")
    finally:
        cursor.close()
        conn.close()


def _error_db(conn, err, contexto: str):
    try:
        conn.rollback()
    except Exception:
        pass
    print(f"Error DB prospectos ({contexto}): {err}")
    raise HTTPException(status_code=500, detail=detalle_error_db(err, "Error en DB"))


def _fila(cursor, prospecto_id: int):
    cursor.execute("SELECT * FROM prospectos WHERE id = %s AND eliminado = 0", (prospecto_id,))
    return cursor.fetchone()


def _yo(usuario) -> str:
    return str(usuario or "").strip().lower()


def es_dueno_prospecto(usuario: str, vendedor) -> bool:
    return _yo(usuario) == _yo(vendedor)


def puede_operar_prospecto(usuario: str, vendedor) -> bool:
    """Cartera abierta de prospectos: cualquier sesión de nivel ventas (y gerencia) puede editar,
    cambiar etapa, registrar seguimiento y convertir prospectos ajenos SIN quitarle el dueño.
    Developer sigue en solo lectura salvo sobre sus propios prospectos."""
    if es_gerencia(usuario) or es_dueno_prospecto(usuario, vendedor):
        return True
    return nivel_usuario(usuario) != NIVEL_DEVELOPER


def _autorizado(cursor, prospecto_id: int, usuario: str, lectura: bool = False, solo_dueno: bool = False):
    """lectura=True (ficha, GET): cualquier sesión. Escritura abierta salvo developer sobre ajenos
    (403, solo lectura). solo_dueno=True (eliminar): solo el vendedor asignado o gerencia."""
    fila = _fila(cursor, prospecto_id)
    if not fila:
        raise HTTPException(status_code=404, detail="Prospecto no encontrado")
    if lectura:
        return fila
    if solo_dueno:
        if not (es_gerencia(usuario) or es_dueno_prospecto(usuario, fila.get("vendedor"))):
            raise HTTPException(status_code=403, detail="Solo el vendedor asignado o gerencia puede eliminar este prospecto")
        return fila
    if not puede_operar_prospecto(usuario, fila.get("vendedor")):
        raise HTTPException(status_code=403, detail="Developer solo puede consultar prospectos de otros vendedores")
    return fila


# ---------- Schemas ----------

class ProspectoNuevo(BaseModel):
    nombre: str
    email: Optional[str] = None
    empresa: Optional[str] = ""
    contacto: Optional[str] = ""
    telefono: Optional[int] = 0
    direccion: Optional[str] = None
    calle: Optional[str] = None
    numero: Optional[str] = None
    interior: Optional[str] = None
    colonia: Optional[str] = None
    municipio: Optional[str] = None
    estado: Optional[str] = None
    rfc: Optional[str] = None
    cp: Optional[Union[int, str]] = None
    regimen: Optional[str] = None
    usocfdi: Optional[str] = None
    uso_cfdi: Optional[str] = None
    frecuencia: Optional[str] = None
    credito: bool = False
    monto_credito: Optional[int] = 0
    dias_credito: Optional[int] = 0
    vendedor: Optional[str] = None  # solo gerencia puede asignar a otro

    @field_validator("nombre")
    @classmethod
    def nombre_obligatorio(cls, v):
        v = (v or "").strip()
        if not v:
            raise ValueError("El nombre del prospecto es obligatorio")
        return v


class ProspectoEditar(BaseModel):
    nombre: Optional[str] = None
    email: Optional[str] = None
    empresa: Optional[str] = None
    contacto: Optional[str] = None
    telefono: Optional[int] = None
    direccion: Optional[str] = None
    calle: Optional[str] = None
    numero: Optional[str] = None
    interior: Optional[str] = None
    colonia: Optional[str] = None
    municipio: Optional[str] = None
    estado: Optional[str] = None
    rfc: Optional[str] = None
    cp: Optional[Union[int, str]] = None
    regimen: Optional[str] = None
    usocfdi: Optional[str] = None
    uso_cfdi: Optional[str] = None
    frecuencia: Optional[str] = None
    credito: Optional[bool] = None
    monto_credito: Optional[int] = None
    dias_credito: Optional[int] = None
    vendedor: Optional[str] = None  # reasignar: solo gerencia


class EtapaCambio(BaseModel):
    etapa: Etapa
    medio_contacto: Optional[Medio] = None


class SeguimientoNuevo(BaseModel):
    tipo: TipoSeg
    resultado: Optional[ResultadoSeg] = None
    notas: Optional[str] = Field(None, max_length=2000)
    proxima_accion: Optional[str] = Field(None, max_length=255)
    proxima_fecha: Optional[date] = None


class SeguimientoEditar(BaseModel):
    # Solo lo que el panel puede cambiar (reprogramar, editar la próxima acción o cerrar).
    resultado: Optional[ResultadoSeg] = None
    notas: Optional[str] = Field(None, max_length=2000)
    proxima_accion: Optional[str] = Field(None, max_length=255)
    proxima_fecha: Optional[date] = None
    seguimiento_cerrado: Optional[bool] = None

    @field_validator("notas", "proxima_accion")
    @classmethod
    def _texto_opcional(cls, v):
        if v is None:
            return None
        v = str(v).strip()
        return v or None

    @field_validator("proxima_fecha")
    @classmethod
    def _no_pasada(cls, v):
        if v is not None and v < hoy_mx():
            raise ValueError("La fecha compromiso no puede estar en el pasado")
        return v


CAMPOS_EDITABLES = (
    "nombre", "email", "empresa", "contacto", "telefono", "direccion", "rfc",
    "calle", "numero", "interior", "colonia", "municipio", "estado",
    "cp", "regimen", "usocfdi", "frecuencia", "credito", "monto_credito", "dias_credito", "vendedor",
)


# ---------- Endpoints ----------

@router.get("/prospectos")
async def listar_prospectos(
    q: Optional[str] = Query(None, max_length=100),
    etapa: Optional[Etapa] = None,
    vendedor: Optional[str] = None,
    ver_convertidos: bool = False,
    limit: int = Query(200, ge=1, le=500),
    usuario: str = Depends(usuario_autenticado),
):
    """Lista los prospectos de todo el equipo. Oculta los convertidos salvo ?ver_convertidos=true.
    Todas las sesiones ven todos; ?vendedor= filtra por dueño."""
    where, params = ["eliminado = 0"], []
    if not ver_convertidos:
        where.append("etapa != 'convertido'")
    if etapa:
        where.append("etapa = %s")
        params.append(etapa)
    if q and q.strip():
        like = f"%{q.strip()}%"
        where.append("(nombre LIKE %s OR empresa LIKE %s OR contacto LIKE %s OR email LIKE %s OR CAST(telefono AS CHAR) LIKE %s)")
        params += [like] * 5
    if vendedor:
        where.append("vendedor = %s")
        params.append(vendedor)

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""SELECT p.*,
                (SELECT MAX(s.fecha) FROM prospectos_seguimientos s WHERE s.prospecto_id = p.id AND s.eliminado = 0) AS ultimo_seguimiento,
                (SELECT COUNT(*) FROM prospectos_seguimientos s WHERE s.prospecto_id = p.id AND s.eliminado = 0) AS total_seguimientos
                FROM prospectos p WHERE {' AND '.join(where)} ORDER BY p.id DESC LIMIT %s""",
            tuple(params + [limit]),
        )
        return cursor.fetchall()
    except mysql.connector.Error as err:
        _error_db(conn, err, "listar")
    finally:
        cursor.close()
        conn.close()


@router.get("/prospectos/{prospecto_id}")
async def ficha_prospecto(prospecto_id: int, usuario: str = Depends(usuario_autenticado)):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario, lectura=True)
        cursor.execute(
            """SELECT id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha,
                      seguimiento_cerrado
               FROM prospectos_seguimientos WHERE prospecto_id = %s AND eliminado = 0
               ORDER BY fecha DESC, id DESC LIMIT 50""",
            (prospecto_id,),
        )
        return {"prospecto": fila, "seguimientos": cursor.fetchall()}
    except mysql.connector.Error as err:
        _error_db(conn, err, "ficha")
    finally:
        cursor.close()
        conn.close()


@router.post("/prospectos")
async def crear_prospecto(datos: ProspectoNuevo, usuario: str = Depends(usuario_autenticado)):
    nombre = datos.nombre.strip()
    # Solo gerencia puede asignar el prospecto a otro vendedor; el resto es dueño de lo que registra.
    vendedor = datos.vendedor.strip() if (datos.vendedor and es_gerencia(usuario)) else usuario
    if datos.vendedor and not es_gerencia(usuario) and datos.vendedor.strip().lower() != usuario.strip().lower():
        raise HTTPException(status_code=403, detail="Solo gerencia puede asignar prospectos a otro vendedor")

    # Domicilio estructurado: vacío es válido; con algo capturado debe estar completo.
    try:
        dom = domicilio_logica.validar_domicilio(datos.model_dump())
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err))

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """INSERT INTO prospectos
               (nombre, email, empresa, contacto, telefono, direccion, calle, numero, interior, colonia,
                municipio, estado, rfc, cp, regimen, usocfdi,
                frecuencia, credito, monto_credito, dias_credito, etapa, vendedor, registrado_por)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'nuevo',%s,%s)""",
            (nombre, datos.email, datos.empresa, datos.contacto, datos.telefono or 0,
             dom["direccion"] or datos.direccion, dom["calle"], dom["numero"], dom["interior"], dom["colonia"],
             dom["municipio"], dom["estado"], datos.rfc, dom["cp"], datos.regimen,
             datos.uso_cfdi or datos.usocfdi, datos.frecuencia, int(bool(datos.credito)),
             datos.monto_credito or 0, datos.dias_credito or 0, vendedor, usuario),
        )
        nuevo_id = cursor.lastrowid
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Registró el prospecto: {nombre}", "Prospectos")
        return {"id": nuevo_id, "nombre": nombre, "etapa": "nuevo", "vendedor": vendedor}
    except mysql.connector.Error as err:
        _error_db(conn, err, "crear")
    finally:
        cursor.close()
        conn.close()


@router.patch("/prospectos/{prospecto_id}")
async def editar_prospecto(prospecto_id: int, datos: ProspectoEditar, usuario: str = Depends(usuario_autenticado)):
    """Edita los datos del prospecto (cualquier sesión salvo developer sobre ajenos; no cambia el dueño).
    Un convertido ya es cliente: 409. `vendedor` (reasignar) es solo de gerencia."""
    campos = {k: getattr(datos, k) for k in datos.model_fields_set}
    # El panel manda uso_cfdi; la columna se llama usocfdi. Se traduce ANTES de filtrar por columnas editables.
    if "uso_cfdi" in campos:
        valor = campos.pop("uso_cfdi")
        campos["usocfdi"] = valor or campos.get("usocfdi")
    campos = {k: v for k, v in campos.items() if k in CAMPOS_EDITABLES}
    if not campos:
        raise HTTPException(status_code=422, detail="No se envió ningún campo para actualizar")
    if "nombre" in campos:
        campos["nombre"] = (campos["nombre"] or "").strip()
        if not campos["nombre"]:
            raise HTTPException(status_code=422, detail="El nombre del prospecto es obligatorio")
    if "credito" in campos:
        campos["credito"] = int(bool(campos["credito"]))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario)
        if fila["etapa"] == "convertido":
            raise HTTPException(status_code=409, detail="Este prospecto ya es cliente; edítalo desde Clientes")
        # Domicilio: se valida el conjunto (lo guardado + lo que cambió), porque el PATCH manda solo lo modificado.
        if set(campos) & set(domicilio_logica.CAMPOS_DOMICILIO):
            mezcla = {k: fila.get(k) for k in domicilio_logica.CAMPOS_DOMICILIO}
            mezcla.update({k: campos[k] for k in domicilio_logica.CAMPOS_DOMICILIO if k in campos})
            try:
                dom = domicilio_logica.validar_domicilio(mezcla)
            except ValueError as err:
                raise HTTPException(status_code=422, detail=str(err))
            for k in domicilio_logica.CAMPOS_DOMICILIO:
                if k in campos:
                    campos[k] = dom[k]
            if dom["direccion"]:
                campos["direccion"] = dom["direccion"]
        reasignado = None
        if "vendedor" in campos:
            nuevo = (campos.pop("vendedor") or "").strip()
            actual = str(fila.get("vendedor") or "").strip()
            if nuevo and nuevo.lower() != actual.lower():
                if not es_gerencia(usuario):
                    raise HTTPException(status_code=403, detail="Solo gerencia puede reasignar prospectos")
                cursor.execute("SELECT nombre_usuario FROM usuarios WHERE nombre_usuario = %s", (nuevo,))
                existe = cursor.fetchone()
                if not existe:
                    raise HTTPException(status_code=422, detail=f"El usuario '{nuevo}' no existe")
                reasignado = existe["nombre_usuario"]
                campos["vendedor"] = reasignado
        if campos:
            cursor.execute(
                f"UPDATE prospectos SET {', '.join(f'{c} = %s' for c in campos)} WHERE id = %s AND eliminado = 0",
                tuple(list(campos.values()) + [prospecto_id]),
            )
            conn.commit()
            detalle = f" (reasignado a {reasignado})" if reasignado else ""
            mov_reg.registrar_movimiento(usuario, f"Editó el prospecto {fila['nombre']}{detalle}: {', '.join(campos)}", "Prospectos")
        return {"id": prospecto_id, "actualizados": list(campos.keys())}
    except mysql.connector.Error as err:
        _error_db(conn, err, "editar")
    finally:
        cursor.close()
        conn.close()


@router.patch("/prospectos/{prospecto_id}/etapa")
async def cambiar_etapa(prospecto_id: int, datos: EtapaCambio, usuario: str = Depends(usuario_autenticado)):
    if datos.etapa == "convertido":
        raise HTTPException(status_code=422, detail="La conversión se hace con el botón 'Convertir a cliente'")
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario)
        anterior = fila["etapa"]
        if datos.etapa == anterior:
            return {"id": prospecto_id, "etapa": anterior, "cambio": False}
        if datos.etapa not in TRANSICIONES.get(anterior, ()):
            raise HTTPException(status_code=422, detail=f"No se puede pasar de '{anterior}' a '{datos.etapa}'")
        if datos.etapa == "contactado" and not datos.medio_contacto:
            raise HTTPException(status_code=422, detail="Indica el medio usado: whatsapp, correo o llamada")
        cursor.execute(
            "UPDATE prospectos SET etapa = %s, medio_contacto = %s, etapa_actualizada = NOW() WHERE id = %s",
            (datos.etapa, datos.medio_contacto if datos.etapa == "contactado" else fila.get("medio_contacto"), prospecto_id),
        )
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Cambió etapa del prospecto {fila['nombre']}: {anterior} → {datos.etapa}", "Prospectos")
        return {"id": prospecto_id, "etapa": datos.etapa, "etapa_anterior": anterior, "cambio": True}
    except mysql.connector.Error as err:
        _error_db(conn, err, "etapa")
    finally:
        cursor.close()
        conn.close()


@router.post("/prospectos/{prospecto_id}/seguimientos")
async def registrar_seguimiento(prospecto_id: int, datos: SeguimientoNuevo, usuario: str = Depends(usuario_autenticado)):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario)
        cursor.execute(
            """INSERT INTO prospectos_seguimientos
               (prospecto_id, vendedor, tipo, resultado, notas, proxima_accion, proxima_fecha)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (prospecto_id, usuario, datos.tipo, datos.resultado,
             (datos.notas or "").strip() or None, (datos.proxima_accion or "").strip() or None, datos.proxima_fecha),
        )
        nuevo_id = cursor.lastrowid
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Registró {datos.tipo} con el prospecto {fila['nombre']}", "Prospectos")
        return {"id": nuevo_id, "prospecto_id": prospecto_id}
    except mysql.connector.Error as err:
        _error_db(conn, err, "seguimiento")
    finally:
        cursor.close()
        conn.close()


@router.patch("/prospectos/{prospecto_id}/seguimientos/{seguimiento_id}")
async def editar_seguimiento(prospecto_id: int, seguimiento_id: int, datos: SeguimientoEditar, usuario: str = Depends(usuario_autenticado)):
    """Reprograma, edita la próxima acción/notas o cierra un seguimiento de prospecto.
    Cualquier sesión (developer solo lo suyo). No se toca uno de un prospecto ya convertido (vive en el CRM)."""
    campos = {k: getattr(datos, k) for k in datos.model_fields_set}
    if not campos:
        raise HTTPException(status_code=422, detail="No se envió ningún campo para actualizar")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario)
        if fila["etapa"] == "convertido":
            raise HTTPException(status_code=409, detail="Este prospecto ya es cliente; su historial vive en el CRM")
        cursor.execute(
            "SELECT id, vendedor, tipo FROM prospectos_seguimientos WHERE id = %s AND prospecto_id = %s AND eliminado = 0",
            (seguimiento_id, prospecto_id),
        )
        seg = cursor.fetchone()
        if not seg:
            raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
        columnas = [c for c in ("resultado", "notas", "proxima_accion", "proxima_fecha", "seguimiento_cerrado") if c in campos]
        valores = [int(campos[c]) if c == "seguimiento_cerrado" else campos[c] for c in columnas]
        cursor.execute(
            f"UPDATE prospectos_seguimientos SET {', '.join(f'{c} = %s' for c in columnas)} "
            "WHERE id = %s AND prospecto_id = %s AND eliminado = 0",
            tuple(valores + [seguimiento_id, prospecto_id]),
        )
        conn.commit()
        mov_reg.registrar_movimiento(
            usuario, f"Editó un seguimiento ({seg['tipo']}) del prospecto {fila['nombre']} ({', '.join(columnas)})", "Prospectos")
        return {"id": seguimiento_id, "prospecto_id": prospecto_id, "actualizados": columnas}
    except mysql.connector.Error as err:
        _error_db(conn, err, "editar seguimiento")
    finally:
        cursor.close()
        conn.close()


@router.post("/prospectos/{prospecto_id}/convertir")
async def convertir_a_cliente(prospecto_id: int, usuario: str = Depends(usuario_autenticado)):
    """Crea el cliente con los datos del prospecto, lo da de alta en el CRM y
    migra TODO el historial de seguimientos. Marca el prospecto como convertido (automático)."""
    # El avance comercial se preserva: cotización -> cotizado, lo demás entra como contacto inicial.
    ETAPA_CRM = {"cotizacion": "cotizado"}.get
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario)
        if fila["etapa"] == "convertido":
            raise HTTPException(status_code=409, detail="Este prospecto ya fue convertido a cliente")
        nombre = (fila["nombre"] or "").strip()
        cursor.execute("SELECT id FROM clientes WHERE LOWER(TRIM(nombre)) = LOWER(%s) LIMIT 1", (nombre,))
        if cursor.fetchone():
            raise HTTPException(status_code=409, detail=f"Ya existe un cliente llamado '{nombre}'")
        cursor.execute(
            """INSERT INTO clientes
               (nombre, email, empresa, contacto, telefono, direccion, calle, numero, interior, colonia,
                municipio, estado, rfc, cp, regimen, usocfdi,
                frecuencia, usuario, credito, monto_credito, dias_credito)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (nombre, fila.get("email"), fila.get("empresa"), fila.get("contacto"), fila.get("telefono") or 0,
             fila.get("direccion"), fila.get("calle"), fila.get("numero"), fila.get("interior"), fila.get("colonia"),
             fila.get("municipio"), fila.get("estado"), fila.get("rfc"),
             domicilio_logica.cp_a_texto(fila.get("cp")), fila.get("regimen"),
             fila.get("usocfdi"), fila.get("frecuencia"), usuario,
             int(bool(fila.get("credito"))), fila.get("monto_credito") or 0, fila.get("dias_credito") or 0),
        )
        cliente_id = cursor.lastrowid

        # Alta en el CRM con el dueño del prospecto (así cae en su cartera / Mis Seguimientos).
        dueno = (fila.get("vendedor") or usuario).strip() or usuario
        etapa_crm = ETAPA_CRM(fila.get("etapa"), "contacto_inicial")
        cursor.execute(
            "INSERT INTO crm_cartera (cliente_id, vendedor, etapa) VALUES (%s, %s, %s)",
            (cliente_id, dueno, etapa_crm),
        )
        cursor.execute(
            "INSERT INTO crm_etapas_historial (cliente_id, etapa_anterior, etapa_nueva, usuario) VALUES (%s, NULL, %s, %s)",
            (cliente_id, etapa_crm, usuario),
        )

        # Migración completa del historial: el más reciente conserva su próxima acción
        # abierta (si trae proxima_fecha); el resto queda cerrado para no duplicar pendientes.
        cursor.execute(
            """SELECT vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha
               FROM prospectos_seguimientos WHERE prospecto_id = %s AND eliminado = 0 ORDER BY fecha DESC, id DESC""",
            (prospecto_id,),
        )
        historial = cursor.fetchall()
        for i, s in enumerate(historial):
            # Regla: solo el más reciente con proxima_fecha queda abierto (0); todo lo demás cerrado (1).
            abierto = 0 if (i == 0 and s.get("proxima_fecha")) else 1
            cursor.execute(
                """INSERT INTO crm_interacciones
                   (cliente_id, vendedor, tipo, fecha, resultado, notas, proxima_accion, proxima_fecha, seguimiento_cerrado)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (cliente_id, s.get("vendedor") or dueno, s.get("tipo"), s.get("fecha"),
                 s.get("resultado"), s.get("notas"), s.get("proxima_accion"), s.get("proxima_fecha"), abierto),
            )

        cursor.execute(
            "UPDATE prospectos SET etapa = 'convertido', cliente_id = %s, etapa_actualizada = NOW() WHERE id = %s",
            (cliente_id, prospecto_id),
        )
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Convirtió el prospecto {nombre} al cliente #{cliente_id} ({len(historial)} seguimientos migrados)", "Prospectos")
        asyncio.create_task(send_telegram_alert(
            f"🎉 <b>Prospecto convertido</b>\n\n"
            f"• <b>Prospecto:</b> {html.escape(nombre)}\n"
            f"• <b>Cliente:</b> <code>{cliente_id}</code>\n"
            f"• <b>Usuario:</b> {html.escape(str(usuario))}"
        ))
        return {"id": prospecto_id, "cliente_id": cliente_id, "etapa": "convertido",
                "etapa_crm": etapa_crm, "seguimientos_migrados": len(historial), "nombre": nombre}
    except mysql.connector.Error as err:
        _error_db(conn, err, "convertir")
    finally:
        cursor.close()
        conn.close()


@router.delete("/prospectos/{prospecto_id}")
async def eliminar_prospecto(prospecto_id: int, usuario: str = Depends(usuario_autenticado)):
    """Borrado lógico. Solo el vendedor asignado o gerencia."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario, solo_dueno=True)
        if fila["etapa"] == "convertido":
            raise HTTPException(status_code=409, detail="Este prospecto ya es cliente; no se puede eliminar desde Prospectos")
        cursor.execute("UPDATE prospectos SET eliminado = 1 WHERE id = %s AND eliminado = 0", (prospecto_id,))
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Eliminó el prospecto {fila['nombre']}", "Prospectos")
        return {"id": prospecto_id, "eliminado": True}
    except mysql.connector.Error as err:
        _error_db(conn, err, "eliminar")
    finally:
        cursor.close()
        conn.close()


@router.delete("/prospectos/{prospecto_id}/seguimientos/{seguimiento_id}")
async def eliminar_seguimiento(prospecto_id: int, seguimiento_id: int, usuario: str = Depends(usuario_autenticado)):
    """Borrado lógico de un seguimiento (recuperable en BD). Lo elimina su autor o gerencia."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        fila = _autorizado(cursor, prospecto_id, usuario)
        if fila["etapa"] == "convertido":
            raise HTTPException(status_code=409, detail="Este prospecto ya es cliente; su historial vive en el CRM")
        cursor.execute(
            "SELECT id, vendedor, tipo FROM prospectos_seguimientos WHERE id = %s AND prospecto_id = %s AND eliminado = 0",
            (seguimiento_id, prospecto_id),
        )
        seg = cursor.fetchone()
        if not seg:
            raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
        if not es_gerencia(usuario) and str(seg.get("vendedor") or "").strip().lower() != str(usuario).strip().lower():
            raise HTTPException(status_code=403, detail="Solo su autor o gerencia puede eliminar este seguimiento")
        cursor.execute("UPDATE prospectos_seguimientos SET eliminado = 1 WHERE id = %s AND eliminado = 0", (seguimiento_id,))
        conn.commit()
        mov_reg.registrar_movimiento(usuario, f"Eliminó un seguimiento ({seg['tipo']}) del prospecto {fila['nombre']}", "Prospectos")
        return {"id": seguimiento_id, "prospecto_id": prospecto_id, "eliminado": True}
    except mysql.connector.Error as err:
        _error_db(conn, err, "eliminar seguimiento")
    finally:
        cursor.close()
        conn.close()
