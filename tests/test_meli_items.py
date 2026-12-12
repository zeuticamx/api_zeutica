# Lectura de publicaciones MeLi una por una (detalles_items), que reemplaza al
# multiget /items?ids= retirado por MeLi (403 ResourceDeprecated). Sin red:
# httpx.MockTransport.
import asyncio

import httpx
import pytest

from jobs import meli_ventas
from jobs import meli_stock
from jobs import meli_full_stock


def _cliente(respuestas: dict, vistos: list | None = None, en_vuelo: dict | None = None):
    """respuestas: id -> (status, json|texto). Registra las URLs pedidas."""
    async def handler(request: httpx.Request) -> httpx.Response:
        item_id = request.url.path.rsplit("/", 1)[-1]
        if vistos is not None:
            vistos.append(request)
        if en_vuelo is not None:
            en_vuelo["actual"] += 1
            en_vuelo["max"] = max(en_vuelo["max"], en_vuelo["actual"])
            await asyncio.sleep(0.01)
            en_vuelo["actual"] -= 1
        status, cuerpo = respuestas.get(item_id, (200, {"id": item_id}))
        if isinstance(cuerpo, (dict, list)):
            return httpx.Response(status, json=cuerpo)
        return httpx.Response(status, text=cuerpo)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_pide_cada_publicacion_por_separado_con_attributes_y_token():
    vistos = []
    async with _cliente({}, vistos) as client:
        out = await meli_ventas.detalles_items(client, "TK", ["MLM1", "MLM2"], "id,title")
    assert sorted(b["id"] for b in out) == ["MLM1", "MLM2"]
    assert sorted(r.url.path for r in vistos) == ["/items/MLM1", "/items/MLM2"]
    for r in vistos:
        assert r.url.params["attributes"] == "id,title"
        assert "ids" not in r.url.params
        assert r.headers["Authorization"] == "Bearer TK"


@pytest.mark.asyncio
async def test_omite_403_y_404_como_el_multiget():
    resp = {"MLM2": (403, {"error": "forbidden"}), "MLM3": (404, {"error": "not_found"})}
    async with _cliente(resp) as client:
        out = await meli_ventas.detalles_items(client, "TK", ["MLM1", "MLM2", "MLM3"], "id")
    assert [b["id"] for b in out] == ["MLM1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 429, 500, 503])
async def test_otros_errores_se_propagan_para_reintentar(status):
    async with _cliente({"MLM2": (status, "x")}) as client:
        with pytest.raises(meli_ventas.MeliError):
            await meli_ventas.detalles_items(client, "TK", ["MLM1", "MLM2"], "id")


@pytest.mark.asyncio
async def test_ninguna_responde_es_error_no_lista_vacia():
    resp = {"MLM1": (403, {"error": "ResourceDeprecated"}), "MLM2": (404, {})}
    async with _cliente(resp) as client:
        with pytest.raises(meli_ventas.MeliError, match="Ninguna de 2"):
            await meli_ventas.detalles_items(client, "TK", ["MLM1", "MLM2"], "id")


@pytest.mark.asyncio
async def test_sin_ids_no_llama_a_meli():
    vistos = []
    async with _cliente({}, vistos) as client:
        assert await meli_ventas.detalles_items(client, "TK", [], "id") == []
    assert vistos == []


@pytest.mark.asyncio
async def test_respeta_el_tope_de_concurrencia():
    en_vuelo = {"actual": 0, "max": 0}
    ids = [f"MLM{i}" for i in range(30)]
    async with _cliente({}, en_vuelo=en_vuelo) as client:
        out = await meli_ventas.detalles_items(client, "TK", ids, "id", concurrencia=3)
    assert len(out) == 30
    assert en_vuelo["max"] <= 3


@pytest.mark.asyncio
async def test_error_de_red_se_propaga():
    async def handler(request):
        raise httpx.ConnectError("sin red")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(meli_ventas.MeliError):
            await meli_ventas.detalles_items(client, "TK", ["MLM1"], "id")


@pytest.mark.asyncio
async def test_job_stock_usa_lectura_individual():
    vistos = []
    async with _cliente({}, vistos) as client:
        out = await meli_stock._detalles(client, "TK", ["MLM1"])
    assert out == [{"id": "MLM1"}]
    assert vistos[0].url.path == "/items/MLM1"
    assert "seller_custom_field" in vistos[0].url.params["attributes"]


@pytest.mark.asyncio
async def test_job_full_usa_lectura_individual():
    vistos = []
    async with _cliente({}, vistos) as client:
        out = await meli_full_stock._detalles(client, "TK", ["MLM1"])
    assert out == [{"id": "MLM1"}]
    assert vistos[0].url.path == "/items/MLM1"
    assert "seller_sku" in vistos[0].url.params["attributes"]
