"""Comprueba el rediseño sin abrir Neon ni enviar claves."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["ISAIAS_PRUEBAS"] = "1"

from fastapi.testclient import TestClient

import web
from main import visibles_del_historial

HILO = "9a3c9602-1d3a-4cda-82c5-8e63e180eb99"
USUARIO = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
RAIZ = Path(__file__).parent
MENSAJES: list = []


def _prohibido(*_args, **_kwargs):
    raise AssertionError("la prueba no abre la base")


class _Mensaje:
    def __init__(self, tipo, content, name="", tool_calls=None):
        self.type = tipo
        self.content = content
        self.name = name
        self.tool_calls = tool_calls


class Rediseno(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["ISAIAS_PRUEBAS"] = "1"
        cls._ctx = TestClient(web.app)
        cls.cliente = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def setUp(self):
        MENSAJES.clear()
        self._parches = [
            patch.object(web.psycopg, "connect", _prohibido),
            patch.object(web, "usuario_de", lambda _request: (USUARIO, "prueba@example.com")),
            patch.object(
                web,
                "hilo_propio",
                lambda usuario_id, hilo_id: "Evaporación"
                if usuario_id == USUARIO and hilo_id == HILO
                else None,
            ),
            patch.object(web, "listar_hilos", lambda _usuario: [(HILO, "Evaporación")]),
            patch.object(web, "mensajes_del_hilo", lambda _hilo: list(MENSAJES)),
            patch.object(web, "cargar_apuntes", _prohibido),
        ]
        for parche in self._parches:
            parche.start()

    def tearDown(self):
        for parche in reversed(self._parches):
            parche.stop()

    def test_el_acceso_conserva_el_formulario_y_cambia_el_ejemplo(self):
        pagina = self.cliente.get("/entrar")
        self.assertEqual(pagina.status_code, 200)
        self.assertIn("Lee la respuesta.", pagina.text)
        self.assertIn("Revisa la fuente.", pagina.text)
        self.assertIn("¿Por qué el viento ayuda a secar la ropa?", pagina.text)
        self.assertIn("El viento retira el aire húmedo que rodea una superficie,", pagina.text)
        self.assertIn("Fuente: Ciencias · pág. 4", pagina.text)
        self.assertIn('method="post" action="/entrar"', pagina.text)
        self.assertIn('name="correo"', pagina.text)
        self.assertIn('name="clave"', pagina.text)
        self.assertIn('type="password"', pagina.text)
        self.assertNotIn("PortuData", pagina.text)
        registro = self.cliente.get("/registro")
        self.assertIn('method="post" action="/registro"', registro.text)
        self.assertIn('name="clave"', registro.text)

    def test_la_conversacion_guardada_abre_el_fragmento_real(self):
        MENSAJES.extend(
            [
                ("Tú", "¿Por qué el viento ayuda a secar la ropa?", []),
                (
                    "Isaias",
                    "El viento se lleva el aire húmedo.\nFuente: Ciencias · pág. 4",
                    [
                        {
                            "titulo": "Ciencias · pág. 4",
                            "extracto": "El viento retira el aire húmedo que rodea una superficie.",
                            "archivo": "ciencias.pdf",
                        }
                    ],
                ),
            ]
        )
        pagina = self.cliente.get(f"/hilos/{HILO}")
        self.assertEqual(pagina.status_code, 200)
        self.assertIn("Documentos del hilo", pagina.text)
        self.assertIn("<details", pagina.text)
        self.assertIn("Fuente: Ciencias · pág. 4", pagina.text)
        self.assertIn("El viento retira el aire húmedo que rodea una superficie.", pagina.text)
        self.assertIn("mensaje-usuario", pagina.text)
        self.assertIn("mensaje-isaias", pagina.text)
        self.assertLess(
            pagina.text.index("mensaje-isaias"),
            pagina.text.index("<details"),
        )

    def test_sin_fuente_no_aparece_una_cita(self):
        MENSAJES.append(("Isaias", "El documento no contiene esa información.", []))
        pagina = self.cliente.get(f"/hilos/{HILO}")
        self.assertIn("El documento no contiene esa información.", pagina.text)
        conversacion = pagina.text.split('<div class="mensajes">', 1)[1].split("</section>", 1)[0]
        self.assertNotIn("<details", conversacion)
        self.assertNotIn("Fuente:", conversacion)

    def test_el_historial_solo_usa_fragmentos_de_la_herramienta(self):
        tool = (
            "archivo: ciencias.pdf\n"
            "pagina: 4\n"
            "cita: ciencias.pdf · pág. 4\n"
            "texto: El viento retira el aire húmedo que rodea una superficie."
        )
        visibles = visibles_del_historial(
            [
                _Mensaje("human", "¿Por qué el viento ayuda a secar la ropa?"),
                _Mensaje("tool", "SIN_EVIDENCIA", name="buscar_documentos"),
                _Mensaje("ai", "Los apuntes no cubren esa pregunta."),
                _Mensaje("human", "¿Y en el PDF?"),
                _Mensaje("tool", tool, name="buscar_documento_hilo"),
                _Mensaje("ai", "El viento se lleva el aire húmedo."),
            ]
        )
        self.assertEqual(visibles[1][2], [])
        presentado = web.presentar(visibles)
        self.assertEqual(presentado[1]["fuentes"], [])
        self.assertEqual(
            presentado[3]["fuentes"][0]["extracto"],
            "El viento retira el aire húmedo que rodea una superficie.",
        )
        self.assertNotIn("inventado", presentado[3]["fuentes"][0]["extracto"])

    def test_colores_foco_y_movimiento(self):
        css = (RAIZ / "estatico" / "estilo.css").read_text(encoding="utf-8")
        for color in ("#EEF0F3", "#223449", "#526477", "#315A84", "#F4F8FD", "#FFEBDD", "#E4EFFA"):
            self.assertIn(color, css)
        self.assertIn(":focus-visible", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertIn("menu-historial", css)
        html = (RAIZ / "plantillas" / "entrar.html").read_text(encoding="utf-8")
        self.assertIn('name="correo"', html)
        self.assertIn('name="clave"', html)
        self.assertIn('action="/entrar"', html)


if __name__ == "__main__":
    unittest.main(verbosity=1)
