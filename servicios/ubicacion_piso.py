# Acceso a datos de las tarjetas «Piso FULL» / «Piso FBA» para los traspasos y su reversión.
# Todo corre DENTRO de la transacción del llamador (que ya tiene bloqueada la fila de `productos`,
# mismo orden de bloqueo que las ventas) y, al contrario que Oficina, un fallo SÍ tira el traspaso.
from servicios.piso_logica import NOMBRES_PISO, planear_descuento, tipo_piso

# Qué se sacó de cada tarjeta, para poder regresarlo al revertir. Los traspasos anteriores a
# esta función no tienen filas aquí, así que revertirlos no toca ninguna tarjeta.
SQL_TABLA_TRASPASOS_PISO = """
    CREATE TABLE IF NOT EXISTS traspasos_piso (
        id INT AUTO_INCREMENT PRIMARY KEY,
        stock_actual_id INT NOT NULL,
        ubicacion_id INT NOT NULL,
        warehouse_id VARCHAR(100) NOT NULL,
        sku VARCHAR(100) NOT NULL,
        piezas INT NOT NULL,
        INDEX idx_tpiso_stock_actual (stock_actual_id)
    )
"""


def _texto(valor):
    return valor.decode("utf-8", "replace") if isinstance(valor, (bytes, bytearray)) else valor


def _tarjetas(cursor, sku) -> list:
    cursor.execute(
        "SELECT id, warehouse_id, cantidad FROM stock_ubicacion WHERE sku = %s ORDER BY id FOR UPDATE", (sku,))
    return [{"id": r["id"], "warehouse_id": _texto(r["warehouse_id"]), "cantidad": r["cantidad"]}
            for r in cursor.fetchall()]


def planear(cursor, sku, tipo: str, piezas: int) -> dict:
    """Bloquea las tarjetas del SKU y devuelve el plan (ver `piso_logica.planear_descuento`)."""
    return planear_descuento(_tarjetas(cursor, sku), tipo, piezas)


def aplicar(cursor, sku, plan: dict, stock_actual_id: int) -> None:
    """Descuenta las tarjetas del plan y deja el rastro ligado al movimiento."""
    for corte in plan["cortes"]:
        cursor.execute("UPDATE stock_ubicacion SET cantidad = %s WHERE id = %s", (corte["nueva"], corte["id"]))
        cursor.execute(
            "INSERT INTO traspasos_piso (stock_actual_id, ubicacion_id, warehouse_id, sku, piezas) "
            "VALUES (%s, %s, %s, %s, %s)",
            (stock_actual_id, corte["id"], corte["warehouse_id"], sku, corte["piezas"]))


def reponer(cursor, stock_actual_id: int) -> list:
    """Reversión: regresa a las tarjetas lo que sacó ese movimiento. Devuelve [{warehouse_id, piezas}].

    Si la tarjeta original ya no existe o dejó de ser de piso, va a otra del mismo tipo y, si no
    hay ninguna, se crea."""
    cursor.execute(
        "SELECT ubicacion_id, warehouse_id, sku, piezas FROM traspasos_piso "
        "WHERE stock_actual_id = %s ORDER BY id", (stock_actual_id,))
    regresados = []
    for r in cursor.fetchall():
        sku, piezas, tipo = r["sku"], int(r["piezas"]), tipo_piso(_texto(r["warehouse_id"]))
        if tipo is None:
            continue
        propias = [t for t in _tarjetas(cursor, sku) if tipo_piso(t["warehouse_id"]) == tipo]
        destino = next((t for t in propias if t["id"] == r["ubicacion_id"]), propias[0] if propias else None)
        if destino:
            cursor.execute("UPDATE stock_ubicacion SET cantidad = %s WHERE id = %s",
                           (int(destino["cantidad"] or 0) + piezas, destino["id"]))
            nombre = destino["warehouse_id"]
        else:
            nombre = NOMBRES_PISO[tipo]
            cursor.execute(
                "INSERT INTO stock_ubicacion (sku, warehouse_id, cama, cantidad) VALUES (%s, %s, 0, %s)",
                (sku, nombre, piezas))
        regresados.append({"warehouse_id": nombre, "piezas": piezas})
    return regresados
