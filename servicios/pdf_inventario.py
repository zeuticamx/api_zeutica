"""PDF de la hoja de inventario físico: casillas para palomear con pluma (fpdf2)."""
from fpdf import FPDF
from fpdf.enums import XPos, YPos

ALTO_FILA = 7
ALTO_TITULO = 6.5
MARGEN = 10
ANCHO_CASILLA = 10
ANCHO_SISTEMA = 45
ANCHO_CONTADO = 34
GRIS = (230, 230, 230)


def _txt(valor) -> str:
    """Texto seguro para las fuentes base de fpdf (latin-1)."""
    return str(valor if valor is not None else "").encode("latin-1", "replace").decode("latin-1")


class _HojaPDF(FPDF):
    def __init__(self, meta):
        super().__init__(orientation="P", unit="mm", format="Letter")
        self.meta = meta
        self.set_margins(MARGEN, MARGEN, MARGEN)
        self.set_auto_page_break(False)
        self.alias_nb_pages()

    @property
    def ancho(self):
        return self.w - 2 * MARGEN

    @property
    def limite(self):
        return self.h - 22  # espacio del pie

    def ajustar(self, texto, ancho):
        """Recorta con «...» lo que no cabe en una línea."""
        texto = _txt(texto)
        if self.get_string_width(texto) <= ancho - 2:
            return texto
        while texto and self.get_string_width(texto + "...") > ancho - 2:
            texto = texto[:-1]
        return texto + "..."

    def linea(self, alto, texto):
        self.set_x(MARGEN)
        self.cell(self.ancho, alto, self.ajustar(texto, self.ancho), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def header(self):
        m = self.meta
        self.set_text_color(0, 0, 0)
        self.set_font("Helvetica", "B", 13)
        self.linea(6, "Zeutica - Hoja de inventario físico"
                   + (" (conteo ciego)" if m["ciego"] else ""))
        self.set_font("Helvetica", "", 8)
        self.linea(4, f"Generado: {m['fecha']} (hora de México) por {m['usuario']}  -  "
                   + ("Agrupado por ubicación" if m["agrupar"] == "ubicacion" else "Agrupado por SKU"))
        self.linea(4, f"Filtros: {m['filtros'] or 'ninguno (todo el inventario)'}")
        self.ln(1)
        primera = "SKU / Producto" if m["agrupar"] == "ubicacion" else "Ubicación"
        ancho_nombre = self.ancho - ANCHO_CASILLA - ANCHO_SISTEMA - ANCHO_CONTADO
        self.set_font("Helvetica", "B", 8)
        self.set_fill_color(*GRIS)
        self.set_x(MARGEN)
        for texto, ancho in (("OK", ANCHO_CASILLA), (primera, ancho_nombre),
                             ("Cajas" if m["ciego"] else "Sistema", ANCHO_SISTEMA),
                             ("Contado", ANCHO_CONTADO)):
            self.cell(ancho, 6, texto, border=1, align="C", fill=True)
        self.ln(7)

    def footer(self):
        self.set_y(-18)
        self.set_text_color(0, 0, 0)
        self.set_font("Helvetica", "", 9)
        self.linea(6, "Contó: ______________________________     Revisó: ______________________________")
        self.set_font("Helvetica", "", 7)
        self.set_x(MARGEN)
        self.cell(self.ancho, 5, f"Página {self.page_no()} de {{nb}}", align="R")

    def titulo_bloque(self, bloque, continuacion=False):
        texto = bloque["titulo"]
        if bloque["detalle"]:
            texto += f"  -  {bloque['detalle']}"
        derecha = ""
        if bloque["sistema"] is not None and not self.meta["ciego"]:
            derecha = f"Sistema bodega: {bloque['sistema']} pzs"
        if continuacion:
            derecha = "(continuación)"
        self.set_font("Helvetica", "B", 9)
        y = self.get_y()
        self.set_xy(MARGEN, y)
        self.cell(self.ancho - 48, ALTO_TITULO, self.ajustar(texto, self.ancho - 48))
        self.set_font("Helvetica", "", 8)
        self.cell(48, ALTO_TITULO, _txt(derecha), align="R")
        self.line(MARGEN, y + ALTO_TITULO, MARGEN + self.ancho, y + ALTO_TITULO)
        self.set_y(y + ALTO_TITULO)

    def fila(self, f):
        y = self.get_y()
        x = MARGEN
        ancho_nombre = self.ancho - ANCHO_CASILLA - ANCHO_SISTEMA - ANCHO_CONTADO
        self.rect(x + 3, y + 1.5, 4, 4)  # la casilla
        x += ANCHO_CASILLA

        self.set_font("Helvetica", "", 9)
        if self.meta["agrupar"] == "ubicacion":
            texto = f"{f['sku']}  {f['nombre']}"
        else:
            texto = f["ubicacion"]
        self.set_xy(x, y)
        self.cell(ancho_nombre, ALTO_FILA, self.ajustar(texto, ancho_nombre))
        x += ancho_nombre

        if f["cantidad"] is None:
            sistema = ""
        elif self.meta["ciego"]:
            sistema = f"caja de {f['multiplo']}" if f["multiplo"] > 1 else "piezas"
        elif f["multiplo"] > 1:
            sistema = f"{f['cantidad']} x{f['multiplo']} = {f['piezas']} pzs"
        else:
            sistema = f"{f['piezas']} pzs"
        self.set_xy(x, y)
        self.cell(ANCHO_SISTEMA, ALTO_FILA, sistema, align="C")
        x += ANCHO_SISTEMA

        self.line(x + 3, y + 5.5, x + ANCHO_CONTADO - 2, y + 5.5)
        if f["cantidad"] is None and self.meta["agrupar"] == "sku":
            # Para anotar dónde está el producto que no tiene ubicación.
            inicio = MARGEN + ANCHO_CASILLA + 30
            self.line(inicio, y + 5.5, inicio + 60, y + 5.5)
        self.set_draw_color(200, 200, 200)
        self.line(MARGEN, y + ALTO_FILA, MARGEN + self.ancho, y + ALTO_FILA)
        self.set_draw_color(0, 0, 0)
        self.set_y(y + ALTO_FILA)


def generar_pdf_inventario(bloques, *, fecha, usuario, agrupar="sku", ciego=False, filtros="") -> bytes:
    pdf = _HojaPDF({"fecha": fecha, "usuario": usuario, "agrupar": agrupar,
                    "ciego": ciego, "filtros": filtros})
    pdf.add_page()
    inicio_pagina = pdf.get_y()
    for bloque in bloques:
        alto = ALTO_TITULO + ALTO_FILA * len(bloque["filas"])
        # Un bloque que cabe entero en una hoja no se parte; si no, al menos título + 1 fila.
        necesario = alto if alto <= pdf.limite - inicio_pagina else ALTO_TITULO + ALTO_FILA
        if pdf.get_y() + necesario > pdf.limite:
            pdf.add_page()
        pdf.titulo_bloque(bloque)
        for f in bloque["filas"]:
            if pdf.get_y() + ALTO_FILA > pdf.limite:
                pdf.add_page()
                pdf.titulo_bloque(bloque, continuacion=True)
            pdf.fila(f)
        pdf.ln(2)
    return bytes(pdf.output())
