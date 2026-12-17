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
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from adjuntos import LIMITE_BYTES, extraer_pdf, pasajes_de, repositorio
from documentos import cargar_apuntes
from main import (
    MENSAJE_ERROR_PDF,
    consultar,
    ejecutar_con_espera,
    eventos_de_respuesta,
    eventos_del_adjunto,
    mensajes_del_hilo,
    olvidar_adjunto,
    texto_de_respuesta,
)

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "plantillas"))
COOKIE = "sesion"
ITERACIONES = 200_000
_hilos_ocupados: set[str] = set()
_hilos_guardia = threading.Lock()
ESPERA_LECTURA = 20
_PISTA_ADJUNTO = re.compile(
    r"\b(pdf|documento|archivo|adjunto|resume|resumen|resumir)\b",
    re.IGNORECASE,
)
_PISTA_WEB = re.compile(r"en la web|en internet|en l[ií]nea", re.IGNORECASE)


def ocupar_hilo(clave: str) -> bool:
    with _hilos_guardia:
        if clave in _hilos_ocupados:
            return False
        _hilos_ocupados.add(clave)
        return True


def _pide_adjunto(pregunta: str) -> bool:
    return _PISTA_ADJUNTO.search(pregunta) is not None


def _pide_web(pregunta: str) -> bool:
    return _PISTA_WEB.search(pregunta) is not None


def _usa_el_adjunto(pregunta: str, estado: str) -> bool:
    if _pide_web(pregunta) and not _pide_adjunto(pregunta):
        return False
    if _pide_adjunto(pregunta):
        return True
    return estado == "ok"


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
        base.execute(
            """
            CREATE TABLE IF NOT EXISTS documentos_hilo (
                id TEXT PRIMARY KEY,
                usuario_id TEXT NOT NULL REFERENCES usuarios (id) ON DELETE CASCADE,
                hilo_id TEXT NOT NULL REFERENCES hilos (id) ON DELETE CASCADE,
                nombre TEXT NOT NULL,
                pagina INTEGER NOT NULL,
                texto TEXT NOT NULL,
                creado TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        base.execute(
            """
            CREATE INDEX IF NOT EXISTS documentos_hilo_dueno
            ON documentos_hilo (usuario_id, hilo_id)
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


def _fuente_visible(fuente: dict) -> dict[str, str] | None:
    titulo = str(fuente.get("titulo") or "").strip()
    extracto = str(fuente.get("extracto") or "").strip()
    archivo = str(fuente.get("archivo") or "").strip()
    url = fuente.get("url")
    if not isinstance(url, str) or not url.startswith("http"):
        url = ""
    if not titulo and not extracto and not url:
        return None
    return {
        "titulo": titulo or "Fuente",
        "archivo": archivo,
        "extracto": extracto,
        "url": url,
    }


def presentar(mensajes) -> list[dict]:
    salida: list[dict] = []
    for item in mensajes:
        fuentes_reales = None
        if len(item) >= 3:
            autor, texto, fuentes_reales = item[0], item[1], item[2]
        else:
            autor, texto = item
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
        fuentes: list[dict[str, str]] = []
        if fuentes_reales is not None:
            for fuente in fuentes_reales:
                if not isinstance(fuente, dict):
                    continue
                visible = _fuente_visible(fuente)
                if visible is not None:
                    fuentes.append(visible)
        elif cita:
            fuentes.append({"titulo": cita, "archivo": archivo, "extracto": "", "url": ""})
        if fuentes and not cita:
            cita = fuentes[0]["titulo"]
            archivo = archivo or fuentes[0]["archivo"]
        salida.append(
            {
                "autor": autor,
                "texto": limpio.replace("*", "").strip(),
                "cita": cita,
                "archivo": archivo,
                "fuentes": fuentes,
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


def vista_hilo(
    request: Request,
    correo: str,
    usuario_id: str,
    hilo_id: str,
    titulo: str,
    mensajes: list[dict[str, str]],
    aviso: str,
    status_code: int = 200,
):
    return TEMPLATES.TemplateResponse(
        request,
        "hilo.html",
        {
            "correo": correo,
            "hilos": listar_hilos(usuario_id),
            "hilo_id": hilo_id,
            "titulo": titulo,
            "mensajes": mensajes,
            "aviso": aviso,
            "documento": repositorio().activo(usuario_id, hilo_id),
        },
        status_code=status_code,
    )


@asynccontextmanager
async def vida(_app: FastAPI):
    if os.environ.get("ISAIAS_PRUEBAS") == "1":
        yield
        return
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
    return vista_hilo(
        request,
        correo,
        usuario_id,
        str(uuid.UUID(hilo_id)),
        titulo,
        mensajes,
        aviso,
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
        return vista_hilo(
            request,
            correo,
            usuario_id,
            identificador,
            titulo,
            presentar(mensajes_del_hilo(f"{usuario_id}:{identificador}")),
            "Escribe una pregunta.",
            status_code=400,
        )
    clave = f"{usuario_id}:{identificador}"
    sse = "text/event-stream" in request.headers.get("accept", "")
    if not ocupar_hilo(clave):
        if sse:
            return _respuesta_sse(
                iter(
                    [
                        evento_sse(
                            "error",
                            {
                                "mensaje": "Isaias todavía está respondiendo este hilo.",
                            },
                        )
                    ]
                )
            )
        return vista_hilo(
            request,
            correo,
            usuario_id,
            identificador,
            titulo,
            presentar(mensajes_del_hilo(clave)),
            "Isaias todavía está respondiendo este hilo.",
            status_code=409,
        )
    try:
        consulta_pdf = ejecutar_con_espera(
            pasajes_de,
            (usuario_id, identificador, pregunta),
            ESPERA_LECTURA,
        )
    except Exception as error:
        print(f"No se pudo leer el PDF ({type(error).__name__}).")
        if sse:
            return _respuesta_sse(_flujo_error(clave))
        try:
            return vista_hilo(
                request,
                correo,
                usuario_id,
                identificador,
                titulo,
                presentar(mensajes_del_hilo(clave)),
                MENSAJE_ERROR_PDF,
                status_code=502,
            )
        finally:
            liberar_hilo(clave)
    if _usa_el_adjunto(pregunta, consulta_pdf.estado):
        if sse:
            return _respuesta_sse(
                _flujo_adjunto(clave, pregunta, consulta_pdf.estado, consulta_pdf.fragmentos)
            )
        try:
            list(
                eventos_del_adjunto(
                    clave,
                    pregunta,
                    consulta_pdf.estado,
                    consulta_pdf.fragmentos,
                )
            )
        except Exception as error:
            print(f"No se pudo consultar el PDF ({type(error).__name__}).")
            return vista_hilo(
                request,
                correo,
                usuario_id,
                identificador,
                titulo,
                presentar(mensajes_del_hilo(clave)),
                MENSAJE_ERROR_PDF,
                status_code=502,
            )
        finally:
            liberar_hilo(clave)
        return RedirectResponse(f"/hilos/{identificador}", status_code=303)
    if sse:
        return _respuesta_sse(_flujo_sse(clave, pregunta))
    try:
        resultado = consultar(clave, pregunta)
        texto_de_respuesta(resultado["messages"][-1].content)
    except Exception as error:
        print(f"No se pudo guardar el hilo ({type(error).__name__}).")
        return vista_hilo(
            request,
            correo,
            usuario_id,
            identificador,
            titulo,
            presentar(mensajes_del_hilo(clave)),
            "No se pudo continuar la conversación.",
            status_code=502,
        )
    finally:
        liberar_hilo(clave)
    return RedirectResponse(f"/hilos/{identificador}", status_code=303)


def _dueno_del_hilo(request: Request, hilo_id: str):
    usuario = usuario_de(request)
    if usuario is None:
        return JSONResponse({"error": "Inicia sesión."}, status_code=401)
    usuario_id, _correo = usuario
    if hilo_propio(usuario_id, hilo_id) is None:
        return JSONResponse({"error": "No se encontró ese hilo."}, status_code=404)
    return usuario_id, str(uuid.UUID(hilo_id))


@app.get("/hilos/{hilo_id}/documento")
def ver_documento(request: Request, hilo_id: str):
    dueno = _dueno_del_hilo(request, hilo_id)
    if isinstance(dueno, JSONResponse):
        return dueno
    usuario_id, identificador = dueno
    return {"nombre": repositorio().activo(usuario_id, identificador)}


@app.post("/hilos/{hilo_id}/documento")
async def subir_documento(
    request: Request,
    hilo_id: str,
    archivo: UploadFile = File(...),
):
    dueno = _dueno_del_hilo(request, hilo_id)
    if isinstance(dueno, JSONResponse):
        return dueno
    usuario_id, identificador = dueno
    contenido = await archivo.read(LIMITE_BYTES + 1)
    await archivo.close()
    resultado = extraer_pdf(archivo.filename or "", contenido)
    if resultado.error:
        codigo = 413 if len(contenido) > LIMITE_BYTES and contenido.startswith(b"%PDF-") else 400
        return JSONResponse({"error": resultado.error}, status_code=codigo)
    repositorio().reemplazar(usuario_id, identificador, resultado)
    return {"nombre": resultado.nombre, "estado": "listo"}


@app.delete("/hilos/{hilo_id}/documento")
def quitar_documento(request: Request, hilo_id: str):
    dueno = _dueno_del_hilo(request, hilo_id)
    if isinstance(dueno, JSONResponse):
        return dueno
    usuario_id, identificador = dueno
    repositorio().quitar(usuario_id, identificador)
    try:
        olvidar_adjunto(f"{usuario_id}:{identificador}")
    except Exception as error:
        print(f"No se pudo retirar la respuesta del PDF ({type(error).__name__}).")
    return {"ok": True}


def _respuesta_sse(contenido):
    return StreamingResponse(
        contenido,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _emitir(eventos):
    for evento in eventos:
        nombre = evento.get("tipo", "message")
        yield evento_sse(nombre, {k: v for k, v in evento.items() if k != "tipo"})


def _flujo_error(clave: str):
    try:
        yield from _emitir([{"tipo": "error", "mensaje": MENSAJE_ERROR_PDF}])
    finally:
        liberar_hilo(clave)


def _flujo_adjunto(clave: str, pregunta: str, estado: str, fragmentos):
    try:
        yield from _emitir(eventos_del_adjunto(clave, pregunta, estado, fragmentos))
    finally:
        liberar_hilo(clave)


def _flujo_sse(clave: str, pregunta: str):
    try:
        yield from _emitir(eventos_de_respuesta(clave, pregunta))
    finally:
        liberar_hilo(clave)
