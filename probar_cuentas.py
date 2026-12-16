"""Comprueba que una cuenta no puede leer ni continuar el hilo de otra."""

import os
import uuid

import psycopg
from dotenv import load_dotenv
from fastapi.testclient import TestClient

from web import app

PREGUNTA = "Según mis apuntes, ¿qué pasa con la vista global si Patio deja de responder?"
CLAVE = "clave-prueba-98"


def borrar_cuentas(correos: list[str]) -> None:
    load_dotenv()
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as base:
        base.execute("DELETE FROM usuarios WHERE correo = ANY(%s)", (correos,))


def main() -> None:
    sufijo = uuid.uuid4().hex[:8]
    correos = [
        f"prueba-a-{sufijo}@example.com",
        f"prueba-b-{sufijo}@example.com",
    ]
    try:
        with TestClient(app) as cuenta_a, TestClient(app) as cuenta_b:
            alta_a = cuenta_a.post(
                "/registro",
                data={"correo": correos[0], "clave": CLAVE},
                follow_redirects=True,
            )
            alta_b = cuenta_b.post(
                "/registro",
                data={"correo": correos[1], "clave": CLAVE},
                follow_redirects=True,
            )
            if alta_a.status_code != 200 or "Todavía no tienes hilos" not in alta_a.text:
                raise RuntimeError(f"registro A {alta_a.status_code}")
            if alta_b.status_code != 200 or "Todavía no tienes hilos" not in alta_b.text:
                raise RuntimeError(f"registro B {alta_b.status_code}")

            creado = cuenta_a.post(
                "/hilos",
                data={"titulo": "Privado de A"},
                follow_redirects=False,
            )
            destino = creado.headers.get("location", "")
            if creado.status_code != 303 or "/hilos/" not in destino:
                raise RuntimeError(f"crear hilo {creado.status_code}")
            hilo_id = destino.rsplit("/", 1)[-1]
            abierto = cuenta_a.get(f"/hilos/{hilo_id}")
            if abierto.status_code != 200 or "Privado de A" not in abierto.text:
                raise RuntimeError(f"abrir propio {abierto.status_code}")
            if "No se pudo leer" in abierto.text:
                raise RuntimeError("el hilo nuevo no se pudo leer")

            ajeno = cuenta_b.get(f"/hilos/{hilo_id}")
            escribir = cuenta_b.post(
                f"/hilos/{hilo_id}",
                data={"pregunta": "intento ajeno"},
            )
            if ajeno.status_code != 404 or escribir.status_code != 404:
                raise RuntimeError(
                    f"acceso ajeno GET {ajeno.status_code} POST {escribir.status_code}"
                )
            if "Privado de A" in ajeno.text or "intento ajeno" in escribir.text:
                raise RuntimeError("la otra cuenta vio el hilo")
            lista_b = cuenta_b.get("/hilos")
            if "Privado de A" in lista_b.text:
                raise RuntimeError("el hilo apareció en la lista de la otra cuenta")

            respuesta = cuenta_a.post(
                f"/hilos/{hilo_id}",
                data={"pregunta": PREGUNTA},
                follow_redirects=True,
            )
            texto = respuesta.text
            if respuesta.status_code != 200:
                raise RuntimeError(f"continuar {respuesta.status_code}")
            if "docs/portudata.md" not in texto or "Vista global" not in texto:
                raise RuntimeError("la respuesta no citó el archivo y la sección")

            print("Cuenta B: GET 404, POST 404, el hilo no está en su lista.")
            print("Cuenta A: citó docs/portudata.md, sección Vista global.")
    finally:
        borrar_cuentas(correos)


if __name__ == "__main__":
    main()
