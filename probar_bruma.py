"""Pregunta de chat sobre un PDF sintético. La memoria es local: no abre Neon."""

import json
import os
import unittest
from unittest.mock import patch

os.environ["ISAIAS_PRUEBAS"] = "1"

from dotenv import load_dotenv
from fastapi.testclient import TestClient
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

import adjuntos
import web
from probar_documentos import pdf_con_paginas

USUARIO = "cccccccc-cccc-cccc-cccc-cccccccccccc"
HILO = "9a3c9602-1d3a-4cda-82c5-8e63e180eb99"
OTRO = "22222222-2222-2222-2222-222222222222"
FRASE = "El proyecto de ejemplo se llama Bruma Cedro."
PREGUNTA = "Según el PDF adjunto, ¿cómo se llama el proyecto de ejemplo?"


def _prohibido(*_args, **_kwargs):
    raise AssertionError("la prueba no abre la base")


@tool
def buscar_documentos(consulta: str) -> str:
    """Busca en los apuntes. Esta prueba no abre ese índice."""
    return "SIN_EVIDENCIA"


@tool
def tavily_search(query: str) -> str:
    """Busca en la web. El PDF del hilo no debe llegar aquí."""
    return "TAVILY_NO_DEBE_USARSE"


class _Caja:
    def __init__(self, saver):
        self.saver = saver

    def __enter__(self):
        return self.saver

    def __exit__(self, *_args):
        return False


SAVER = InMemorySaver()
SAVER.setup = lambda: None


def _saver(_url):
    return _Caja(SAVER)


def _usuario(_request):
    return USUARIO, "revision-local@example.com"


def _hilo_propio(usuario_id, hilo_id):
    titulos = {HILO: "Bruma", OTRO: "Otro hilo"}
    if usuario_id != USUARIO:
        return None
    return titulos.get(hilo_id)


def _listar(_usuario_id):
    return [(HILO, "Bruma"), (OTRO, "Otro hilo")]


def _eventos(texto: str) -> list[tuple[str, dict]]:
    eventos = []
    for bloque in texto.split("\n\n"):
        nombre = "message"
        datos = []
        for linea in bloque.splitlines():
            if linea.startswith("event:"):
                nombre = linea[6:].strip()
            elif linea.startswith("data:"):
                datos.append(linea[5:].strip())
        if datos:
            eventos.append((nombre, json.loads("\n".join(datos))))
    return eventos


class BrumaEnElChat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_dotenv()
        if not os.environ.get("GROQ_API_KEY"):
            raise unittest.SkipTest("Falta GROQ_API_KEY")
        cls._parches = [
            patch.object(adjuntos.psycopg, "connect", _prohibido),
            patch.object(web.psycopg, "connect", _prohibido),
            patch("main.PostgresSaver.from_conn_string", _saver),
            patch("main.buscar_documentos", buscar_documentos),
            patch("main.TavilySearch", lambda **_kwargs: tavily_search),
            patch.object(web, "usuario_de", _usuario),
            patch.object(web, "hilo_propio", _hilo_propio),
            patch.object(web, "listar_hilos", _listar),
            patch.object(web, "cargar_apuntes", lambda: None),
        ]
        for parche in cls._parches:
            parche.start()
        cls._ctx = TestClient(web.app)
        cls.cliente = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)
        for parche in reversed(cls._parches):
            parche.stop()

    def _preguntar(self, hilo: str, pregunta: str) -> list[tuple[str, dict]]:
        respuesta = self.cliente.post(
            f"/hilos/{hilo}",
            data={"pregunta": pregunta},
            headers={"Accept": "text/event-stream"},
        )
        self.assertEqual(respuesta.status_code, 200, respuesta.text[:300])
        return _eventos(respuesta.text)

    def _texto(self, eventos: list[tuple[str, dict]]) -> str:
        return "".join(
            carga.get("texto", "") for nombre, carga in eventos if nombre == "delta"
        )

    def test_el_chat_cita_bruma_y_otro_hilo_no_la_ve(self):
        subida = self.cliente.post(
            f"/hilos/{HILO}/documento",
            files={"archivo": ("bruma.pdf", pdf_con_paginas([FRASE]), "application/pdf")},
        )
        self.assertEqual(subida.status_code, 200)
        self.assertEqual(subida.json()["estado"], "listo")

        eventos = self._preguntar(HILO, PREGUNTA)
        self.assertNotIn("error", [nombre for nombre, _carga in eventos])
        self.assertNotIn("web", [carga.get("estado") for nombre, carga in eventos if nombre == "status"])
        texto = self._texto(eventos)
        self.assertIn("Bruma Cedro", texto)
        self.assertNotIn("TAVILY_NO_DEBE_USARSE", texto)
        fuentes = [
            fuente
            for nombre, carga in eventos
            if nombre == "sources"
            for fuente in carga.get("fuentes", [])
        ]
        self.assertTrue(fuentes)
        self.assertIn("bruma.pdf", fuentes[-1]["titulo"])
        self.assertIn("pág. 1", fuentes[-1]["titulo"])
        self.assertIn("Bruma Cedro", fuentes[-1]["extracto"])

        reabierto = self.cliente.get(f"/hilos/{HILO}")
        self.assertEqual(reabierto.status_code, 200)
        self.assertIn("bruma.pdf", reabierto.text)
        self.assertIn("<details class=\"fuente\">", reabierto.text)
        self.assertIn("bruma.pdf · pág. 1", reabierto.text)
        self.assertIn("Bruma Cedro", reabierto.text)

        repetida = self._preguntar(HILO, "¿Cuál es el nombre del proyecto de ejemplo?")
        self.assertIn("Bruma Cedro", self._texto(repetida))
        self.assertNotIn("web", [carga.get("estado") for nombre, carga in repetida if nombre == "status"])

        ajena = self._preguntar(OTRO, PREGUNTA)
        self.assertNotIn("Bruma Cedro", self._texto(ajena))
        self.assertNotIn(
            "bruma.pdf",
            "".join(
                fuente.get("titulo", "")
                for nombre, carga in ajena
                if nombre == "sources"
                for fuente in carga.get("fuentes", [])
            ),
        )
        self.assertNotIn("bruma.pdf", self.cliente.get(f"/hilos/{OTRO}").text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
