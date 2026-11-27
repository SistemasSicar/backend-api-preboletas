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
