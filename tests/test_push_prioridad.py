"""
Los push de incidencias de cantidad salen con prioridad alta y al canal de Android "avisos" (importancia alta
en la app). De punta a punta: los flujos reales crean los avisos, el trabajo de envío los toma y `ExpoPush`
arma el mensaje que viaja a Expo (solo se simula la llamada HTTP).

Hoy TODOS los push salen así (expo_push.py); esta prueba cuida que los de cantidad nunca pierdan la prioridad:
  * nueva incidencia (sobre-entrega y faltante) → comprador dueño y Admin;
  * incidencia autorizada → comprador dueño;
  * incidencia rechazada → comprador dueño y basculista de la unidad.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import httpx
import pytest

from app.integraciones.expo_push import CANAL_ANDROID, ExpoPush
from app.trabajos.envio_notificaciones import enviar_pendientes
from tests.conftest import YUC, Escenario

TOKEN = {
    "comprador": "ExponentPushToken[comprador]",
    "admin": "ExponentPushToken[admin]",
    "basculista": "ExponentPushToken[basculista]",
}


def _activar_push(esc: Escenario, persona: dict[str, Any], token: str) -> None:
    r = esc.e.cliente.put(
        f"/colaboradores/{persona['id']}/canales", json={"correo": False, "push": True}, headers=esc.admin["h"]
    )
    assert r.status_code == 200, r.text
    r = esc.e.cliente.post("/dispositivos", json={"token": token, "plataforma": "android"}, headers=persona["h"])
    assert r.status_code == 200, r.text


def _incidencia(esc: Escenario, preboleta_id: int, tipo: str) -> int:
    return int(
        esc.e.uno(
            "SELECT id FROM preboletas.incidencias WHERE preboleta_id = %s AND tipo = %s AND estado = 'pendiente'",
            preboleta_id,
            tipo,
        )["id"]
    )


def _entra_y_libera(esc: Escenario, preboleta_id: int, cajas: int) -> None:
    """Entra el camión y la 1ra pesada lo liga y libera la báscula para el siguiente."""
    esc.entrada(preboleta_id, cajas)
    esc.e.procesar(esc.e.boleta(YUC, "MP2520"))


def _resolver(esc: Escenario, incidencia_id: int, decision: str) -> None:
    r = esc.e.cliente.post(f"/incidencias/{incidencia_id}/{decision}", json={}, headers=esc.comprador2["h"])
    assert r.status_code == 200, r.text


def test_push_de_incidencias_de_cantidad_salen_con_prioridad_alta(
    esc: Escenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    enviados: list[dict[str, Any]] = []

    def post_falso(url: str, *, json: list[dict[str, Any]], timeout: float) -> httpx.Response:
        enviados.extend(json)
        return httpx.Response(200, json={"data": [{"status": "ok"} for _ in json]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post_falso)
    _activar_push(esc, esc.comprador, TOKEN["comprador"])
    _activar_push(esc, esc.admin, TOKEN["admin"])
    _activar_push(esc, esc.basculista, TOKEN["basculista"])

    sobre = esc.crear_preboleta()  # máximo 110
    _entra_y_libera(esc, sobre["id"], 120)
    corta = esc.crear_preboleta()  # mínimo 90, una sola carga
    _entra_y_libera(esc, corta["id"], 50)
    _resolver(esc, _incidencia(esc, corta["id"], "faltante"), "autorizar")
    _resolver(esc, _incidencia(esc, sobre["id"], "sobre_entrega"), "rechazar")

    expo = ExpoPush()
    while enviar_pendientes(esc.e.servicios.bd, expo):
        pass

    recibidos = Counter((m["to"], m["title"], m["body"]) for m in enviados)
    assert recibidos == Counter(
        {
            (TOKEN["comprador"], "Incidencia de cantidad", sobre["folio"]): 1,
            (TOKEN["admin"], "Incidencia de cantidad", sobre["folio"]): 1,
            (TOKEN["comprador"], "Incidencia de cantidad", corta["folio"]): 1,
            (TOKEN["admin"], "Incidencia de cantidad", corta["folio"]): 1,
            (TOKEN["comprador"], "Incidencia de cantidad autorizada", corta["folio"]): 1,
            (TOKEN["comprador"], "Incidencia de cantidad rechazada", sobre["folio"]): 1,
            (TOKEN["basculista"], "Incidencia de cantidad rechazada", sobre["folio"]): 1,
        }
    )
    for m in enviados:
        assert m["priority"] == "high", m
        assert m["channelId"] == CANAL_ANDROID == "avisos", m
        assert m["sound"] == "default", m
        assert "incidencia_id" in m["data"], m
    assert esc.e.todos("SELECT 1 FROM preboletas.notificaciones WHERE canal = 'push' AND estado <> 'enviada'") == []
