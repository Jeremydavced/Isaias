"""Chat local: cada hilo se lee y se guarda solo si es del usuario autenticado."""

import hashlib
import json
import os
import re
import secrets
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from documentos import cargar_apuntes
from main import consultar, eventos_de_respuesta, mensajes_del_hilo, texto_de_respuesta

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "plantillas"))
COOKIE = "sesion"
ITERACIONES = 200_000
_hilos_ocupados: set[str] = set()
_hilos_guardia = threading.Lock()


def ocupar_hilo(clave: str) -> bool:
    with _hilos_guardia:
        if clave in _hilos_ocupados:
            return False
        _hilos_ocupados.add(clave)
        return True


def liberar_hilo(clave: str) -> None:
    with _hilos_guardia:
        _hilos_ocupados.discard(clave)


def evento_sse(nombre: str, datos: dict) -> str:
    return f"event: {nombre}\ndata: {json.dumps(datos, ensure_ascii=False)}\n\n"


def conexion():
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)


def preparar_tablas() -> None:
    with conexion() as base:
        base.execute(
            """
            CREATE TABLE IF NOT EXISTS usuarios (
                id TEXT PRIMARY KEY,
                correo TEXT UNIQUE NOT NULL,
                clave TEXT NOT NULL
            )
            """
        )
        base.execute(
            """
            CREATE TABLE IF NOT EXISTS sesiones (
                token_hash TEXT PRIMARY KEY,
                usuario_id TEXT NOT NULL REFERENCES usuarios (id) ON DELETE CASCADE
            )
            """
        )
        base.execute(
            """
            CREATE TABLE IF NOT EXISTS hilos (
                id TEXT PRIMARY KEY,
                usuario_id TEXT NOT NULL REFERENCES usuarios (id) ON DELETE CASCADE,
                titulo TEXT NOT NULL,
                creado TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )


def hash_clave(clave: str, sal: bytes | None = None) -> str:
    if sal is None:
        sal = secrets.token_bytes(16)
    resumen = hashlib.pbkdf2_hmac("sha256", clave.encode(), sal, ITERACIONES)
    return f"{sal.hex()}:{resumen.hex()}"


def clave_correcta(clave: str, guardada: str) -> bool:
    sal_hex, _resumen = guardada.split(":", 1)
    return secrets.compare_digest(hash_clave(clave, bytes.fromhex(sal_hex)), guardada)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def usuario_de(request: Request) -> tuple[str, str] | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    with conexion() as base:
        fila = base.execute(
            """
            SELECT usuarios.id, usuarios.correo
            FROM sesiones
            JOIN usuarios ON usuarios.id = sesiones.usuario_id
            WHERE sesiones.token_hash = %s
            """,
            (hash_token(token),),
        ).fetchone()
    if fila is None:
        return None
    return str(fila[0]), str(fila[1])


def iniciar_sesion(usuario_id: str) -> RedirectResponse:
    token = secrets.token_urlsafe(32)
    with conexion() as base:
        base.execute(
            "INSERT INTO sesiones (token_hash, usuario_id) VALUES (%s, %s)",
            (hash_token(token), usuario_id),
        )
    respuesta = RedirectResponse("/hilos", status_code=303)
    respuesta.set_cookie(COOKIE, token, httponly=True, samesite="lax", path="/")
    return respuesta


def exigir_usuario(request: Request) -> tuple[str, str] | RedirectResponse:
    usuario = usuario_de(request)
    if usuario is None:
        return RedirectResponse("/entrar", status_code=303)
    return usuario


def hilo_propio(usuario_id: str, hilo_id: str) -> str | None:
    try:
        identificador = str(uuid.UUID(hilo_id))
    except ValueError:
        return None
    with conexion() as base:
        fila = base.execute(
            "SELECT titulo FROM hilos WHERE id = %s AND usuario_id = %s",
            (identificador, usuario_id),
        ).fetchone()
    if fila is None:
        return None
    return str(fila[0])


def presentar(mensajes: list[tuple[str, str]]) -> list[dict[str, str]]:
    salida: list[dict[str, str]] = []
    for autor, texto in mensajes:
        limpio = texto.replace("**", "")
        cita = ""
        archivo = ""
        coincidencia = re.search(r"Fuente:\s*(.+)", limpio, re.IGNORECASE)
        if coincidencia:
            bruto = coincidencia.group(1).strip(" .*")
            limpio = limpio[: coincidencia.start()].strip()
            archivo_hallado = re.search(r"(docs/\S+\.md)", bruto)
            seccion = re.search(r"secci[oó]n\s+(.+)", bruto, re.IGNORECASE)
            if archivo_hallado:
                archivo = archivo_hallado.group(1).rstrip(".,)")
            if seccion:
                partes = [
                    parte.strip(" .*")
                    for parte in seccion.group(1).split("/")
                    if parte.strip(" .*")
                ]
                cita = " · ".join(partes)
            elif bruto:
                cita = bruto
        salida.append(
            {
                "autor": autor,
                "texto": limpio.replace("*", "").strip(),
                "cita": cita,
                "archivo": archivo,
            }
        )
    return salida


def no_encontrado(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request,
        "ausente.html",
        {"aviso": ""},
        status_code=404,
    )


def listar_hilos(usuario_id: str) -> list[tuple[str, str]]:
    with conexion() as base:
        filas = base.execute(
            """
            SELECT id, titulo FROM hilos
            WHERE usuario_id = %s
            ORDER BY creado DESC
            """,
            (usuario_id,),
        ).fetchall()
    return [(str(fila[0]), str(fila[1])) for fila in filas]


@asynccontextmanager
async def vida(_app: FastAPI):
    load_dotenv()
    for nombre in ("GROQ_API_KEY", "TAVILY_API_KEY", "DATABASE_URL", "GOOGLE_API_KEY"):
        if not os.environ.get(nombre):
            raise RuntimeError(f"Falta {nombre}")
    preparar_tablas()
    cargar_apuntes()
    yield


app = FastAPI(lifespan=vida)
app.mount(
    "/estatico",
    StaticFiles(directory=str(Path(__file__).parent / "estatico")),
    name="estatico",
)


@app.get("/", response_class=HTMLResponse)
def inicio(request: Request):
    if usuario_de(request) is None:
        return RedirectResponse("/entrar", status_code=303)
    return RedirectResponse("/hilos", status_code=303)


@app.get("/entrar", response_class=HTMLResponse)
def formulario_entrar(request: Request):
    return TEMPLATES.TemplateResponse(
        request,
        "entrar.html",
        {"aviso": ""},
    )


@app.post("/entrar", response_class=HTMLResponse)
def entrar(request: Request, correo: str = Form(""), clave: str = Form("")):
    correo = correo.strip().lower()
    with conexion() as base:
        fila = base.execute(
            "SELECT id, clave FROM usuarios WHERE correo = %s",
            (correo,),
        ).fetchone()
    if fila is None or not clave_correcta(clave, fila[1]):
        return TEMPLATES.TemplateResponse(
            request,
            "entrar.html",
            {"aviso": "Correo o clave incorrectos."},
            status_code=400,
        )
    return iniciar_sesion(str(fila[0]))


@app.get("/registro", response_class=HTMLResponse)
def formulario_registro(request: Request):
    return TEMPLATES.TemplateResponse(request, "registro.html", {"aviso": ""})


@app.post("/registro", response_class=HTMLResponse)
def registro(request: Request, correo: str = Form(""), clave: str = Form("")):
    correo = correo.strip().lower()
    if "@" not in correo or " " in correo or len(clave) < 8:
        return TEMPLATES.TemplateResponse(
            request,
            "registro.html",
            {"aviso": "Usa un correo válido y una clave de al menos 8 caracteres."},
            status_code=400,
        )
    usuario_id = str(uuid.uuid4())
    try:
        with conexion() as base:
            base.execute(
                "INSERT INTO usuarios (id, correo, clave) VALUES (%s, %s, %s)",
                (usuario_id, correo, hash_clave(clave)),
            )
    except psycopg.errors.UniqueViolation:
        return TEMPLATES.TemplateResponse(
            request,
            "registro.html",
            {"aviso": "Ese correo ya está registrado."},
            status_code=400,
        )
    return iniciar_sesion(usuario_id)


@app.post("/salir")
def salir(request: Request):
    token = request.cookies.get(COOKIE)
    if token:
        with conexion() as base:
            base.execute(
                "DELETE FROM sesiones WHERE token_hash = %s",
                (hash_token(token),),
            )
    respuesta = RedirectResponse("/entrar", status_code=303)
    respuesta.delete_cookie(COOKIE, path="/")
    return respuesta


@app.get("/hilos", response_class=HTMLResponse)
def hilos(request: Request):
    usuario = exigir_usuario(request)
    if isinstance(usuario, RedirectResponse):
        return usuario
    usuario_id, correo = usuario
    return TEMPLATES.TemplateResponse(
        request,
        "hilos.html",
        {"correo": correo, "hilos": listar_hilos(usuario_id), "aviso": ""},
    )


@app.post("/hilos")
def crear_hilo(request: Request, titulo: str = Form("")):
    usuario = exigir_usuario(request)
    if isinstance(usuario, RedirectResponse):
        return usuario
    usuario_id, _correo = usuario
    titulo = " ".join(titulo.split())[:80] or "Nuevo hilo"
    hilo_id = str(uuid.uuid4())
    with conexion() as base:
        base.execute(
            "INSERT INTO hilos (id, usuario_id, titulo) VALUES (%s, %s, %s)",
            (hilo_id, usuario_id, titulo),
        )
    return RedirectResponse(f"/hilos/{hilo_id}", status_code=303)


@app.get("/hilos/{hilo_id}", response_class=HTMLResponse)
def abrir_hilo(request: Request, hilo_id: str):
    usuario = exigir_usuario(request)
    if isinstance(usuario, RedirectResponse):
        return usuario
    usuario_id, correo = usuario
    titulo = hilo_propio(usuario_id, hilo_id)
    if titulo is None:
        return no_encontrado(request)
    try:
        mensajes = presentar(mensajes_del_hilo(f"{usuario_id}:{hilo_id}"))
    except Exception as error:
        print(f"No se pudo leer el hilo ({type(error).__name__}).")
        mensajes = []
        aviso = "No se pudo leer la conversación."
    else:
        aviso = ""
    return TEMPLATES.TemplateResponse(
        request,
        "hilo.html",
        {
            "correo": correo,
            "hilos": listar_hilos(usuario_id),
            "hilo_id": str(uuid.UUID(hilo_id)),
            "titulo": titulo,
            "mensajes": mensajes,
            "aviso": aviso,
        },
    )


@app.post("/hilos/{hilo_id}")
def continuar_hilo(request: Request, hilo_id: str, pregunta: str = Form("")):
    usuario = exigir_usuario(request)
    if isinstance(usuario, RedirectResponse):
        return usuario
    usuario_id, correo = usuario
    titulo = hilo_propio(usuario_id, hilo_id)
    if titulo is None:
        return no_encontrado(request)
    pregunta = pregunta.strip()
    identificador = str(uuid.UUID(hilo_id))
    if not pregunta:
        return TEMPLATES.TemplateResponse(
            request,
            "hilo.html",
            {
                "correo": correo,
                "hilos": listar_hilos(usuario_id),
                "hilo_id": identificador,
                "titulo": titulo,
                "mensajes": presentar(mensajes_del_hilo(f"{usuario_id}:{identificador}")),
                "aviso": "Escribe una pregunta.",
            },
            status_code=400,
        )
    clave = f"{usuario_id}:{identificador}"
    if not ocupar_hilo(clave):
        if "text/event-stream" in request.headers.get("accept", ""):
            return StreamingResponse(
                iter(
                    [
                        evento_sse(
                            "error",
                            {
                                "mensaje": "Isaias todavía está respondiendo este hilo.",
                            },
                        )
                    ]
                ),
                media_type="text/event-stream",
            )
        return TEMPLATES.TemplateResponse(
            request,
            "hilo.html",
            {
                "correo": correo,
                "hilos": listar_hilos(usuario_id),
                "hilo_id": identificador,
                "titulo": titulo,
                "mensajes": presentar(mensajes_del_hilo(clave)),
                "aviso": "Isaias todavía está respondiendo este hilo.",
            },
            status_code=409,
        )
    if "text/event-stream" in request.headers.get("accept", ""):
        return StreamingResponse(
            _flujo_sse(clave, pregunta),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    try:
        resultado = consultar(clave, pregunta)
        texto_de_respuesta(resultado["messages"][-1].content)
    except Exception as error:
        print(f"No se pudo guardar el hilo ({type(error).__name__}).")
        return TEMPLATES.TemplateResponse(
            request,
            "hilo.html",
            {
                "correo": correo,
                "hilos": listar_hilos(usuario_id),
                "hilo_id": identificador,
                "titulo": titulo,
                "mensajes": presentar(mensajes_del_hilo(clave)),
                "aviso": "No se pudo continuar la conversación.",
            },
            status_code=502,
        )
    finally:
        liberar_hilo(clave)
    return RedirectResponse(f"/hilos/{identificador}", status_code=303)


def _flujo_sse(clave: str, pregunta: str):
    try:
        for evento in eventos_de_respuesta(clave, pregunta):
            nombre = evento.get("tipo", "message")
            yield evento_sse(nombre, {k: v for k, v in evento.items() if k != "tipo"})
    finally:
        liberar_hilo(clave)
