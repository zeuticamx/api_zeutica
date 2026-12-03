# Job recordatorio de tarjetas «Oficina» con stock negativo (ubicaciones).
# El aviso inmediato sale al cruzar a negativo (servicios/ubicacion_oficina.py); este job
# diario recuerda las que SIGUEN negativas hasta que alguien las corrija. Sin negativas no
# manda nada. Solo lectura. Campana + WebSocket a todos y Telegram.
from datetime import datetime
from zoneinfo import ZoneInfo

CDMX = ZoneInfo("America/Mexico_City")

LAST_RUN: dict = {"estado": "nunca", "detalle": None}


def crear_trigger(hora: str = "09:30"):
    """Diario a la hora dada, en CDMX (el contenedor corre en UTC)."""
    from apscheduler.triggers.cron import CronTrigger
    hh, mm = (hora.split(":") + ["0"])[:2]
    return CronTrigger(hour=int(hh), minute=int(mm), timezone=CDMX)


async def run_job(dry_run: bool | None = None, motivo: str = "manual", telegram: bool = True) -> dict:
    from servicios import ubicacion_oficina
    resumen = {"motivo": motivo, "inicio": datetime.now(CDMX).isoformat()}
    try:
        negativas = ubicacion_oficina.negativos_actuales()
        stats = {"negativas": len(negativas)}
        if negativas:
            await ubicacion_oficina.avisar_negativos(
                [{"sku": n["sku"], "cantidad": n["cantidad"]} for n in negativas],
                titulo="Recordatorio: stock negativo en Oficina")
        else:
            stats["sin_negativas"] = True
        resumen.update({"estado": "ok", "stats": stats})
    except Exception as err:
        resumen.update({"estado": "error", "error": str(err)})
        print(f"Job oficina-negativos error: {err}")
    resumen["fin"] = datetime.now(CDMX).isoformat()
    LAST_RUN.clear()
    LAST_RUN.update(resumen)
    return resumen
