"""Visibilidad de los pendientes entre compañeros (puro, sin SQL).

Cualquier sesión puede LEER los pendientes de otra cuenta, salvo los de las cuentas de nivel gerencia
(usuarios de USUARIOS_GERENCIA) y developer. Es decir, solo son visibles las cuentas de nivel `ventas`.
Falla cerrado: un nivel desconocido, vacío o una cuenta inexistente (`None`) NO es visible, a diferencia de
`permisos.nivel_usuario`, que ante la duda devuelve `ventas` (eso es correcto para permisos, pero aquí
expondría datos). Escribir sigue siendo solo del dueño; esto no cambia ningún permiso de escritura.
"""
from typing import Iterable, Optional

NIVEL_VISIBLE = "ventas"


def visible_para_equipo(nivel: Optional[str], es_gerencia: bool) -> bool:
    """True si las tareas de la cuenta se pueden ver entre compañeros. `nivel` es `usuarios.nivel`
    (None = la cuenta no existe)."""
    if es_gerencia:
        return False
    return str(nivel or "").strip().lower() == NIVEL_VISIBLE


def cuentas_visibles(cuentas: Iterable[tuple], actual: str, es_gerencia) -> list:
    """Nombres visibles para `actual`: de `cuentas` (nombre, nivel) quita a quien no es visible y a la
    propia sesión, ordenados sin distinguir mayúsculas. `es_gerencia` es una función nombre -> bool."""
    propio = str(actual or "").strip().lower()
    nombres = []
    for nombre, nivel in cuentas:
        n = str(nombre or "").strip()
        if not n or n.lower() == propio:
            continue
        if visible_para_equipo(nivel, es_gerencia(n)):
            nombres.append(n)
    return sorted(nombres, key=str.lower)
