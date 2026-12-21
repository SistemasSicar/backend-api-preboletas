"""
Cliente de CoreAPI. Preboletas no puede escribir en `core`, por eso se lo pide a CoreAPI:

- `POST /internas/acceso/verificar`: en `GET /yo` (inicio de sesión del panel o de la app). CoreAPI
  vincula la cuenta de Microsoft con su colaborador (la primera vez, por correo), actualiza su nombre
  y correo y reemplaza su copia de roles de Preboletas en core.colaborador_acceso.
  Además de la llave (X-Api-Key) se reenvía el access token del usuario (Authorization: Bearer), el
  mismo que esta API acaba de validar: CoreAPI toma a la persona del token, no del cuerpo (H1). El token
  NUNCA se escribe en el log ni se guarda.
- `POST /internas/boletas/{folio}/actualizar`: botón "Actualizar boleta". CoreAPI lee la boleta en vivo
  de Dataverse y la guarda en core.boletas con las mismas reglas que Power Automate.
"""

from __future__ import annotations

import logging
from typing import Protocol
from urllib.parse import quote

import httpx

from app.config import CLAVE_APP, Configuracion
from app.errores import (
    AccesoDenegado,
    Conflicto,
    ErrorServicioExterno,
    NoAutenticado,
    NoEncontrado,
    ServicioNoDisponible,
)
from app.seguridad.token import IdentidadToken

log = logging.getLogger(__name__)

# Leer la boleta en Dataverse puede tardar varios segundos (tabla virtual de F&O + token).
TIMEOUT_ACTUALIZAR_BOLETA = 30.0
# "Actualizar boleta" con CoreAPI mal configurado (llave, CORE_URL): el detalle técnico va solo al log.
MENSAJE_CONFIGURACION = "No se pudo actualizar la boleta por un problema de configuración. Avisa a Sistemas."


class VerificadorAcceso(Protocol):
    """Contrato (las pruebas lo sustituyen)."""

    def verificar(self, identidad: IdentidadToken, token: str) -> int:
        """Vincula la cuenta (con el token crudo del usuario) y devuelve el id del colaborador."""
        ...


class ClienteCore(VerificadorAcceso, Protocol):
    """Todo lo que la API pide a CoreAPI (las pruebas lo sustituyen)."""

    def actualizar_boleta(self, folio: str) -> str:
        """Pide a CoreAPI releer la boleta en Dataverse. Devuelve su `resultado` (ej. `sin_cambios`)."""
        ...


class ClienteCoreApi:
    def __init__(self, cfg: Configuracion) -> None:
        self._cfg = cfg

    def verificar(self, identidad: IdentidadToken, token: str) -> int:
        # CoreAPI toma a la persona del token. Los demás campos solo los usa un CoreAPI que aún no valida
        # el token (transición, docs/propuesta-verificar-con-token.md §7); uno actualizado los ignora.
        cuerpo = {
            "app": CLAVE_APP,
            "entra_oid": identidad.entra_oid,
            "correo": identidad.correo,
            "nombre": identidad.nombre,
            "roles": list(identidad.roles),
        }
        try:
            r = httpx.post(
                f"{self._cfg.core_url}/internas/acceso/verificar",
                json=cuerpo,
                headers={
                    "X-Api-Key": self._cfg.core_api_key.get_secret_value(),
                    "Authorization": f"Bearer {token}",
                },
                timeout=self._cfg.core_timeout_segundos,
            )
        except httpx.HTTPError as exc:
            log.error("CoreAPI no responde: %s", exc)
            raise ServicioNoDisponible(
                "No se pudo verificar tu cuenta: CoreAPI no responde.", codigo="core_no_disponible", reintentar_en=5
            ) from exc

        if r.status_code == 200:
            return int(r.json()["colaborador_id"])
        codigo = _codigo(r)
        if r.status_code == 404:
            raise AccesoDenegado(
                "Tu cuenta no está dada de alta como colaborador de SICAR. Pide tu alta al administrador.",
                codigo="sin_vinculacion",
            )
        if r.status_code == 409:
            raise Conflicto(
                "Tu correo de Microsoft ya pertenece a otro colaborador. Lo resuelve un administrador.",
                codigo="correo_duplicado",
            )
        if r.status_code == 401 and codigo == "token_expirado":
            # Normal si la sincronización se atrasó: se reintenta en el siguiente login con un token nuevo.
            raise NoAutenticado("El token del usuario venció antes de sincronizar con CoreAPI.", codigo=codigo)
        if r.status_code >= 500:
            # CoreAPI sin base o sin las llaves de Microsoft: transitorio, no es de configuración.
            log.warning("CoreAPI no pudo verificar la cuenta: HTTP %s %s", r.status_code, codigo)
            raise ServicioNoDisponible(
                "No se pudo verificar tu cuenta: CoreAPI no está disponible.",
                codigo="core_no_disponible",
                reintentar_en=5,
            )
        # 400 app_desconocida, 401 llave_invalida / token_audiencia / token_invalido / token_sin_permiso,
        # 403 llave_otra_app / sin_correo: configuración del servidor o del registro en Entra ID.
        log.error("CoreAPI rechazó la verificación: HTTP %s %s", r.status_code, codigo)
        raise ErrorServicioExterno(
            f"CoreAPI rechazó la verificación ({codigo}). Revisa CORE_API_KEY, la app en core.apps y "
            "CLIENTES_ENTRA__PREBOLETAS de CoreAPI (= ENTRA_CLIENT_ID de esta API).",
            codigo="core_configuracion",
        )

    def actualizar_boleta(self, folio: str) -> str:
        """
        Lo que ve el usuario no es técnico; el detalle (HTTP, código, mensaje de CoreAPI y su X-Request-ID)
        va solo al log. Los 502/503 `dataverse_*` conservan el mensaje que ya redacta CoreAPI (D6).
        """
        ruta = f"/internas/boletas/{quote(folio, safe='')}/actualizar"
        try:
            r = httpx.post(
                f"{self._cfg.core_url}{ruta}",
                headers={"X-Api-Key": self._cfg.core_api_key.get_secret_value()},
                timeout=max(self._cfg.core_timeout_segundos, TIMEOUT_ACTUALIZAR_BOLETA),
            )
        except httpx.HTTPError as exc:
            log.error("CoreAPI no responde al actualizar la boleta %s: %s", folio, exc)
            raise ServicioNoDisponible(
                "No se pudo actualizar la boleta: CoreAPI no responde. Inténtalo en un momento.",
                codigo="core_no_disponible",
                reintentar_en=5,
            ) from exc

        if r.status_code == 200:
            return str(r.json().get("resultado", ""))
        codigo, mensaje = _codigo_o_vacio(r), _mensaje(r)
        rid = r.headers.get("X-Request-ID") or "-"
        detalle = f"HTTP {r.status_code}, código {codigo or '(ninguno)'}, X-Request-ID {rid}"

        if r.status_code == 404 and codigo == "boleta_no_encontrada":
            raise NoEncontrado(f"La boleta {folio} no existe en D365.", codigo="boleta_no_encontrada")
        if r.status_code == 404:
            # Un 404 sin código no es de CoreAPI: la ruta no existe ahí (CORE_URL apunta a otro lado o a uno viejo).
            log.error(
                "CoreAPI respondió 404 sin código al actualizar la boleta %s (POST %s): revisa CORE_URL (%s).",
                folio,
                ruta,
                detalle,
            )
            raise ErrorServicioExterno(MENSAJE_CONFIGURACION, codigo="core_configuracion")
        if r.status_code in (401, 403):
            log.error("CoreAPI rechazó la llave al actualizar la boleta %s: revisa CORE_API_KEY (%s).", folio, detalle)
            raise ErrorServicioExterno(MENSAJE_CONFIGURACION, codigo="core_configuracion")
        if r.status_code in (400, 409) and codigo:
            # boleta_inconsistente, recid_duplicado (409) o sitio_desconocido, proveedor_incompleto... (400):
            # la boleta de D365 trae datos que CoreAPI no puede guardar. No lo resuelve el usuario.
            log.error("CoreAPI no pudo guardar la boleta %s: %s (%s).", folio, mensaje or "(sin mensaje)", detalle)
            raise Conflicto(
                f"D365 trae la boleta {folio} con datos que no se pueden guardar. Avisa a Sistemas.", codigo=codigo
            )
        if r.status_code in (502, 503) and codigo.startswith("dataverse_"):
            log.warning("Dataverse falló al actualizar la boleta %s: %s (%s).", folio, mensaje, detalle)
            texto = mensaje or "Dynamics 365 (Dataverse) no responde. Inténtalo en un momento."
            if r.status_code == 503:
                raise ServicioNoDisponible(texto, codigo=codigo, reintentar_en=5)
            raise ErrorServicioExterno(texto, codigo=codigo)
        # 500, otro 5xx sin código dataverse_* (incluido el HTML de un proxy) o cualquier otro estado.
        log.error(
            "CoreAPI no pudo actualizar la boleta %s: %s, mensaje %s.", folio, detalle, mensaje or _inicio_texto(r)
        )
        raise ErrorServicioExterno(f"No se pudo actualizar la boleta {folio}. Avisa a Sistemas.", codigo="core_error")


def _codigo(r: httpx.Response) -> str:
    try:
        return str(r.json().get("codigo", r.status_code))
    except ValueError:
        return str(r.status_code)


def _codigo_o_vacio(r: httpx.Response) -> str:
    """El `codigo` de CoreAPI, o "" si no lo trae (un 404 de ruta inexistente, el HTML de un proxy...)."""
    try:
        datos = r.json()
    except ValueError:
        return ""
    return str(datos.get("codigo") or "") if isinstance(datos, dict) else ""


def _mensaje(r: httpx.Response) -> str:
    try:
        datos = r.json()
    except ValueError:
        return ""
    return str(datos.get("mensaje") or "") if isinstance(datos, dict) else ""


def _inicio_texto(r: httpx.Response) -> str:
    """Los primeros 300 caracteres del cuerpo, para el log (un proxy suele mandar HTML)."""
    texto = r.text.strip().replace("\n", " ")
    return texto[:300] or "(vacío)"
