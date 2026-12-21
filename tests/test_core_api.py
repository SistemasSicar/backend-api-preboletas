"""
Cliente de CoreAPI (sin base de datos): /internas/acceso/verificar reenvía el token del usuario (H1).

httpx.post se sustituye: ninguna prueba sale a la red.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from app.errores import ErrorApi, ErrorServicioExterno, NoAutenticado, ServicioNoDisponible
from app.integraciones.core_api import ClienteCoreApi
from app.integraciones.sincronizador_core import SincronizadorCore
from app.seguridad.token import IdentidadToken
from tests.conftest import configuracion

OID = "6f1c2b1e-0000-4000-8000-000000000001"
TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.token-secreto-del-usuario.firma"
IDENTIDAD = IdentidadToken(OID, "Persona Ejemplo", "persona.ejemplo@example.com", ("Comprador",))


class CoreFalso:
    """Lo que recibe CoreAPI y lo que responde (o la excepción que lanza httpx)."""

    def __init__(self, estado: int = 200, cuerpo: dict[str, Any] | None = None, error: Exception | None = None):
        self.estado, self.cuerpo, self.error = estado, cuerpo or {"colaborador_id": 12, "nombre": "X"}, error
        self.peticiones: list[dict[str, Any]] = []

    def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> httpx.Response:
        self.peticiones.append({"url": url, "json": json, "headers": headers})
        if self.error is not None:
            raise self.error
        return httpx.Response(self.estado, json=self.cuerpo, request=httpx.Request("POST", url))


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> CoreFalso:
    falso = CoreFalso()
    monkeypatch.setattr(httpx, "post", falso.post)
    return falso


def _cliente() -> ClienteCoreApi:
    return ClienteCoreApi(configuracion("postgresql://sin-uso"))


def test_manda_la_llave_y_el_token_del_usuario(core: CoreFalso) -> None:
    assert _cliente().verificar(IDENTIDAD, TOKEN) == 12
    (peticion,) = core.peticiones
    assert peticion["url"].endswith("/internas/acceso/verificar")
    assert peticion["headers"]["X-Api-Key"] == "llave-de-prueba"
    assert peticion["headers"]["Authorization"] == f"Bearer {TOKEN}"
    # CoreAPI actualizado solo usa `app`; el resto es para uno que aún no valida el token (transición).
    assert peticion["json"]["app"] == "preboletas"
    assert peticion["json"]["entra_oid"] == OID


def test_token_expirado_es_transitorio_no_de_configuracion(core: CoreFalso, caplog: pytest.LogCaptureFixture) -> None:
    core.estado, core.cuerpo = 401, {"codigo": "token_expirado", "mensaje": "El token expiró."}
    with caplog.at_level(logging.WARNING), pytest.raises(NoAutenticado) as exc:
        _cliente().verificar(IDENTIDAD, TOKEN)
    assert exc.value.codigo == "token_expirado"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("codigo", ["llave_invalida", "token_audiencia", "token_invalido", "token_sin_permiso"])
def test_rechazo_de_llave_o_token_es_de_configuracion(core: CoreFalso, codigo: str) -> None:
    core.estado, core.cuerpo = 401, {"codigo": codigo, "mensaje": "x"}
    with pytest.raises(ErrorServicioExterno) as exc:
        _cliente().verificar(IDENTIDAD, TOKEN)
    assert exc.value.codigo == "core_configuracion"


@pytest.mark.parametrize("estado", [500, 502, 503])
def test_core_sin_base_o_sin_llaves_de_microsoft_es_transitorio(core: CoreFalso, estado: int) -> None:
    core.estado, core.cuerpo = estado, {"codigo": "bd_no_disponible", "mensaje": "x"}
    with pytest.raises(ServicioNoDisponible) as exc:
        _cliente().verificar(IDENTIDAD, TOKEN)
    assert exc.value.codigo == "core_no_disponible"
    assert exc.value.reintentar_en == 5  # B4: la respuesta lleva Retry-After, como los otros 503.


@pytest.mark.parametrize(
    "respuesta",
    [
        {"estado": 401, "cuerpo": {"codigo": "token_invalido", "mensaje": "x"}},
        {"estado": 401, "cuerpo": {"codigo": "token_expirado", "mensaje": "x"}},
        {"estado": 503, "cuerpo": {"codigo": "bd_no_disponible", "mensaje": "x"}},
        {"error": httpx.ConnectError("conexión rechazada")},
    ],
)
def test_el_token_nunca_aparece_en_el_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, respuesta: dict[str, Any]
) -> None:
    falso = CoreFalso(**respuesta)
    monkeypatch.setattr(httpx, "post", falso.post)
    sincronizador = SincronizadorCore(_cliente(), en_segundo_plano=False)
    with caplog.at_level(logging.DEBUG):
        sincronizador.programar(IDENTIDAD, TOKEN)  # nunca lanza
    assert falso.peticiones, "sí se intentó"
    assert caplog.records, "queda un aviso en el log"
    assert "token-secreto-del-usuario" not in caplog.text
    assert TOKEN not in caplog.text


def test_un_error_de_core_no_lanza_desde_el_sincronizador(core: CoreFalso, caplog: pytest.LogCaptureFixture) -> None:
    core.error = httpx.ConnectError("caído")
    sincronizador = SincronizadorCore(_cliente(), en_segundo_plano=False)
    with caplog.at_level(logging.WARNING, logger="app.integraciones.sincronizador_core"):
        sincronizador.programar(IDENTIDAD, TOKEN)  # no lanza
    # B5: el sincronizador SÍ llamó a CoreAPI y dejó el aviso de que se reintenta en el siguiente login.
    (peticion,) = core.peticiones
    assert peticion["url"].endswith("/internas/acceso/verificar")
    (aviso,) = [r for r in caplog.records if r.name == "app.integraciones.sincronizador_core"]
    assert aviso.levelno == logging.WARNING
    assert OID in aviso.getMessage() and "core_no_disponible" in aviso.getMessage()
    # La misma falla, llamada directo, sí lanza: lo que la absorbe es el sincronizador.
    with pytest.raises(ErrorApi):
        _cliente().verificar(IDENTIDAD, TOKEN)


# ----------------------------------------------------------------------
# "Actualizar boleta": mensajes claros para el usuario, detalle técnico solo en el log (B4)
# ----------------------------------------------------------------------
FOLIO = "BMP-000040660"
RID = "rid-core-0001"
# Nada de esto debe llegar al usuario: es para Sistemas y queda en el log.
TECNICO = ("CORE_API_KEY", "CORE_URL", "HTTP", "X-Request-ID", RID, "llave", "Revisa", "<html")


class CoreBoletaFalso:
    """CoreAPI ante POST /internas/boletas/{folio}/actualizar: un JSON, un texto (HTML de un proxy) o una excepción."""

    def __init__(
        self,
        estado: int = 200,
        cuerpo: dict[str, Any] | None = None,
        texto: str | None = None,
        error: Exception | None = None,
    ):
        self.estado, self.cuerpo, self.texto, self.error = estado, cuerpo, texto, error
        self.urls: list[str] = []

    def post(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        peticion = httpx.Request("POST", url)
        encabezados = {"X-Request-ID": RID}
        if self.texto is not None:
            return httpx.Response(self.estado, text=self.texto, headers=encabezados, request=peticion)
        return httpx.Response(self.estado, json=self.cuerpo or {}, headers=encabezados, request=peticion)


def _actualizar(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, falso: CoreBoletaFalso) -> ErrorApi:
    monkeypatch.setattr(httpx, "post", falso.post)
    with caplog.at_level(logging.WARNING, logger="app.integraciones.core_api"), pytest.raises(ErrorApi) as exc:
        _cliente().actualizar_boleta(FOLIO)
    for palabra in TECNICO:
        assert palabra not in exc.value.mensaje, (palabra, exc.value.mensaje)
    return exc.value


def _log(caplog: pytest.LogCaptureFixture) -> str:
    return " ".join(r.getMessage() for r in caplog.records if r.name == "app.integraciones.core_api")


def test_actualizar_200_devuelve_el_resultado(monkeypatch: pytest.MonkeyPatch) -> None:
    falso = CoreBoletaFalso(200, {"resultado": "actualizada", "folio": FOLIO})
    monkeypatch.setattr(httpx, "post", falso.post)
    assert _cliente().actualizar_boleta(FOLIO) == "actualizada"
    (url,) = falso.urls
    assert url.endswith(f"/internas/boletas/{FOLIO}/actualizar")


def test_actualizar_404_boleta_no_encontrada(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    cuerpo = {"codigo": "boleta_no_encontrada", "mensaje": "x"}
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(404, cuerpo))
    assert (e.estado, e.codigo, e.mensaje) == (404, "boleta_no_encontrada", f"La boleta {FOLIO} no existe en D365.")


@pytest.mark.parametrize("respuesta", [{"cuerpo": {"detail": "Not Found"}}, {"texto": "<html>404 Not Found</html>"}])
def test_actualizar_404_sin_codigo_es_de_configuracion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, respuesta: dict[str, Any]
) -> None:
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(404, **respuesta))
    assert (e.estado, e.codigo) == (502, "core_configuracion")
    assert e.mensaje == "No se pudo actualizar la boleta por un problema de configuración. Avisa a Sistemas."
    log = _log(caplog)
    assert "404 sin código" in log and f"/internas/boletas/{FOLIO}/actualizar" in log and "CORE_URL" in log
    assert RID in log


@pytest.mark.parametrize("estado", [401, 403])
def test_actualizar_llave_rechazada_es_de_configuracion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, estado: int
) -> None:
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(estado, {"codigo": "llave_invalida", "mensaje": "x"}))
    assert (e.estado, e.codigo) == (502, "core_configuracion")
    assert "configuración" in e.mensaje
    log = _log(caplog)
    assert "CORE_API_KEY" in log and f"HTTP {estado}" in log and "llave_invalida" in log


@pytest.mark.parametrize(
    ("estado", "codigo"),
    [
        (409, "boleta_inconsistente"),
        (409, "recid_duplicado"),
        (400, "sitio_desconocido"),
        (400, "proveedor_incompleto"),
    ],
)
def test_actualizar_datos_que_no_se_pueden_guardar(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, estado: int, codigo: str
) -> None:
    detalle_core = "La 2da pesada es anterior a la 1ra."
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(estado, {"codigo": codigo, "mensaje": detalle_core}))
    assert (e.estado, e.codigo) == (409, codigo)
    assert e.mensaje == f"D365 trae la boleta {FOLIO} con datos que no se pueden guardar. Avisa a Sistemas."
    log = _log(caplog)
    assert detalle_core in log and RID in log and codigo in log


@pytest.mark.parametrize(
    "respuesta",
    [
        {"estado": 500, "cuerpo": {"codigo": "error_interno", "mensaje": "Ocurrió un error inesperado."}},
        {"estado": 502, "texto": "<html><body>502 Bad Gateway</body></html>"},
        {"estado": 503, "cuerpo": {"codigo": "bd_no_disponible", "mensaje": "La base no responde."}},
    ],
)
def test_actualizar_falla_de_core_o_del_proxy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, respuesta: dict[str, Any]
) -> None:
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(**respuesta))
    assert (e.estado, e.codigo) == (502, "core_error")
    assert e.mensaje == f"No se pudo actualizar la boleta {FOLIO}. Avisa a Sistemas."
    log = _log(caplog)
    assert f"HTTP {respuesta['estado']}" in log and RID in log


def test_actualizar_502_de_dataverse_conserva_su_mensaje(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    mensaje = "CoreAPI no tiene permiso de leer las boletas en Dynamics 365 (Dataverse). Avisa a Sistemas."
    cuerpo = {"codigo": "dataverse_sin_permiso", "mensaje": mensaje}
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(502, cuerpo))
    assert (e.estado, e.codigo, e.mensaje) == (502, "dataverse_sin_permiso", mensaje)


def test_actualizar_503_de_dataverse_conserva_su_mensaje(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    mensaje = "Dynamics 365 (Dataverse) no responde. Inténtalo en un momento."
    cuerpo = {"codigo": "dataverse_no_disponible", "mensaje": mensaje}
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(503, cuerpo))
    assert (e.estado, e.codigo, e.mensaje, e.reintentar_en) == (503, "dataverse_no_disponible", mensaje, 5)


@pytest.mark.parametrize("error", [httpx.ReadTimeout("tardó"), httpx.ConnectError("conexión rechazada")])
def test_actualizar_core_no_responde(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    e = _actualizar(monkeypatch, caplog, CoreBoletaFalso(error=error))
    assert (e.estado, e.codigo, e.reintentar_en) == (503, "core_no_disponible", 5)
    assert e.mensaje == "No se pudo actualizar la boleta: CoreAPI no responde. Inténtalo en un momento."
