"""
Lote 4: exportar la lista a Excel (GET /preboletas/exportar) y la llegada real de cada preboleta.

El .xlsx se lee con zipfile y ElementTree (es XML comprimido): no hace falta otra dependencia.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from app.servicios import preboletas
from tests.conftest import LIMON, YUC, Escenario

_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_TOTALES = {"Total estimado", "Total recibido"}


@dataclass(frozen=True)
class Celda:
    valor: str | float
    formato: str


@dataclass(frozen=True)
class Hoja:
    titulos: list[str]
    filas: list[dict[str, Celda]]
    xml: str

    @property
    def folios(self) -> list[str]:
        return [str(f["Folio"].valor) for f in self.filas]

    def de(self, folio: str) -> dict[str, Celda]:
        return next(f for f in self.filas if f["Folio"].valor == folio)


def _columna(referencia: str) -> int:
    n = 0
    for letra in referencia.rstrip("0123456789"):
        n = n * 26 + ord(letra) - 64
    return n - 1


def _leer(contenido: bytes) -> Hoja:
    with zipfile.ZipFile(io.BytesIO(contenido)) as z:
        textos = [
            "".join(t.text or "" for t in si.iterfind(".//x:t", _NS))
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iterfind("x:si", _NS)
        ]
        estilos = ET.fromstring(z.read("xl/styles.xml"))
        xml = z.read("xl/worksheets/sheet1.xml").decode()
    codigos = {n.attrib["numFmtId"]: n.attrib["formatCode"] for n in estilos.iterfind("x:numFmts/x:numFmt", _NS)}
    formatos = [codigos.get(x.attrib["numFmtId"], "") for x in estilos.iterfind("x:cellXfs/x:xf", _NS)]
    renglones: list[dict[int, Celda]] = []
    for fila in ET.fromstring(xml).iterfind("x:sheetData/x:row", _NS):
        celdas = {}
        for c in fila.iterfind("x:c", _NS):
            assert c.find("x:f", _NS) is None, "Ninguna celda debe ser fórmula"
            v = c.findtext("x:v", namespaces=_NS)
            assert v is not None
            valor: str | float = textos[int(v)] if c.attrib.get("t") == "s" else float(v)
            celdas[_columna(c.attrib["r"])] = Celda(valor, formatos[int(c.attrib.get("s", "0"))])
        renglones.append(celdas)
    titulos = [str(renglones[0][i].valor) for i in range(len(renglones[0]))]
    return Hoja(titulos, [{titulos[i]: c for i, c in r.items()} for r in renglones[1:]], xml)


def _exportar(esc: Escenario, quien: dict[str, Any], **params: Any) -> Hoja:
    r = esc.e.cliente.get("/preboletas/exportar", params=params, headers=quien["h"])
    assert r.status_code == 200, r.text
    return _leer(r.content)


def _folios_lista(esc: Escenario, quien: dict[str, Any], **params: Any) -> list[str]:
    r = esc.e.cliente.get("/preboletas", params=params, headers=quien["h"])
    assert r.status_code == 200, r.text
    return [p["folio"] for p in r.json()["elementos"]]


def _serie(momento: datetime) -> float:
    """Número con el que Excel guarda una fecha y hora."""
    return (momento - datetime(1899, 12, 30)) / timedelta(days=1)


def test_exporta_todas_las_que_cumplen_no_solo_el_limite(esc: Escenario) -> None:
    for _ in range(4):
        esc.crear_preboleta()
    esc.crear_preboleta(fecha_llegada="2099-01-01")
    r = esc.e.cliente.get("/preboletas/exportar", params={"limite": 1}, headers=esc.admin["h"])
    dia = esc.e.uno("SELECT core.hoy() AS d")["d"]
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml")
    assert r.headers["content-disposition"] == f'attachment; filename="Preboletas_{dia}.xlsx"'
    hoja = _leer(r.content)
    # Sin filtros: lo mismo que se ve (hoy más atrasadas), en el mismo orden.
    assert hoja.folios == _folios_lista(esc, esc.admin) and len(hoja.folios) == 4
    assert _exportar(esc, esc.admin, desde="2099-01-01").folios == ["PB-0005"]
    assert "<autoFilter" in hoja.xml and 'state="frozen"' in hoja.xml


def test_formatos_textos_y_hora_de_mexico(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "18.5", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta(fecha_llegada=None)
    esc.e.con.execute(
        "UPDATE preboletas.preboletas SET proveedor_nombre = '=1+1', proveedor_cuenta = '01', "
        "producto_nombre = 'LIMÓN', creado_at = '2026-01-15 23:30:00-06' WHERE id = %s",
        (pb["id"],),
    )
    f = _exportar(esc, esc.admin).de(pb["folio"])
    assert (f["Proveedor"].valor, f["Cuenta"].valor, f["Fruta"].valor) == ("=1+1", "01", "LIMÓN")
    assert f["Estado"].valor == "Pendiente" and f["Atrasada"].valor == "No"
    assert f["Creada"].formato == "dd/mm/yyyy hh:mm"
    assert f["Creada"].valor == pytest.approx(_serie(datetime(2026, 1, 15, 23, 30)))
    hoy = esc.e.uno("SELECT core.hoy() AS d")["d"]
    assert f["Fecha programada"].formato == "dd/mm/yyyy"
    assert f["Fecha programada"].valor == _serie(datetime(hoy.year, hoy.month, hoy.day))
    assert f["Precio por kg"].valor == 18.5
    # 100 cajas de 18 kg a $18.50.
    assert f["Kg negociados"].valor == 1800
    assert f["Total estimado"].valor == 33300 and "$" in f["Total estimado"].formato
    # Sin dato = celda vacía.
    assert "Llegada real" not in f and "Cerrada" not in f


def test_cada_rol_exporta_lo_que_ve_en_su_lista(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "18", "rendimiento", esc.admin["id"])
    esc.crear_preboleta()
    esc.crear_preboleta(esc.admin)
    cuantas = {"admin": 2, "comprador": 1, "comprador2": 0, "basculista": 2, "basculista_tec": 0}
    for nombre, n in cuantas.items():
        quien = getattr(esc, nombre)
        hoja = _exportar(esc, quien)
        assert hoja.folios == _folios_lista(esc, quien) and len(hoja.folios) == n, nombre
        assert "Precio por kg" in hoja.titulos
        assert _TOTALES.isdisjoint(hoja.titulos) == nombre.startswith("basculista"), nombre
    assert all(f["Precio por kg"].valor == 18 for f in _exportar(esc, esc.basculista).filas)


def test_comprador_y_basculista_ve_totales_solo_en_las_suyas(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "18", "rendimiento", esc.admin["id"])
    ambos = esc.e.colaborador("Ana Ambos", ["Comprador", "Basculista"])
    ajena, propia = esc.crear_preboleta(), esc.crear_preboleta(ambos)
    hoja = _exportar(esc, ambos)
    assert hoja.folios == [propia["folio"], ajena["folio"]]
    assert set(hoja.de(propia["folio"])) >= _TOTALES
    assert _TOTALES.isdisjoint(hoja.de(ajena["folio"]))


def test_estado_marca_y_filtro_con_incidencia(esc: Escenario) -> None:
    corta, limpia, cancelada = (esc.crear_preboleta() for _ in range(3))
    esc.carga_completa(corta["id"], 50)
    esc.carga_completa(limpia["id"], 100)
    assert esc.cancelar(cancelada["id"]).status_code == 200
    hoja = _exportar(esc, esc.admin)
    assert hoja.titulos[1:3] == ["Estado", "Incidencia"]
    vistas = {p["folio"]: (hoja.de(p["folio"])["Estado"].valor, hoja.de(p["folio"])["Incidencia"].valor)
              for p in (corta, limpia, cancelada)}  # fmt: skip
    assert vistas == {
        corta["folio"]: ("Terminado", "Sí"),
        limpia["folio"]: ("Terminado", "No"),
        cancelada["folio"]: ("Cancelada", "No"),
    }
    assert _exportar(esc, esc.admin, con_incidencia="true").folios == [corta["folio"]]


def test_propuestas_pendientes_solo_las_visibles(esc: Escenario) -> None:
    esc.e.precio_dia(YUC, LIMON, "18", "rendimiento", esc.admin["id"])
    pb = esc.crear_preboleta(precio_kg="20", motivo="Fruta grande")
    assert pb["propuesta_id"]
    assert _exportar(esc, esc.comprador).de(pb["folio"])["Propuestas pendientes"].valor == 1
    assert _exportar(esc, esc.basculista).de(pb["folio"])["Propuestas pendientes"].valor == 0


def test_tope_de_filas(esc: Escenario, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preboletas, "MAX_FILAS_EXPORTAR", 1)
    esc.crear_preboleta()
    assert len(_exportar(esc, esc.admin).filas) == 1
    esc.crear_preboleta()
    r = esc.e.cliente.get("/preboletas/exportar", headers=esc.admin["h"])
    assert r.status_code == 400 and r.json()["codigo"] == "demasiadas_filas"
    assert "da 2 preboletas" in r.json()["mensaje"]


def test_filtro_invalido_y_lista_vacia(esc: Escenario) -> None:
    r = esc.e.cliente.get("/preboletas/exportar", params={"folio": "ABC"}, headers=esc.admin["h"])
    assert r.status_code == 400 and r.json()["codigo"] == "validacion"
    assert _exportar(esc, esc.admin).filas == []


def test_llegada_real_es_la_primera_entrada_no_cancelada(esc: Escenario) -> None:
    pb = esc.crear_preboleta()

    def en_lista() -> Any:
        r = esc.e.cliente.get("/preboletas", headers=esc.comprador["h"])
        return r.json()["elementos"][0]["primera_carga_at"]

    assert en_lista() is None
    recepcion = esc.entrada(pb["id"], 100)
    assert en_lista() is not None and en_lista() == esc.detalle(pb["id"])["preboleta"]["primera_carga_at"]
    assert "Llegada real" in _exportar(esc, esc.comprador).de(pb["folio"])
    r = esc.e.cliente.post(f"/recepciones/{recepcion}/cancelar", json={"motivo": "Se fue"}, headers=esc.basculista["h"])
    assert r.status_code == 200, r.text
    assert en_lista() is None
