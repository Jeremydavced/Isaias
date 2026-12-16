"""Primera versión del agente: una pregunta por terminal y una respuesta en español."""

import json
import os
import sys

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_core.messages import RemoveMessage
from langchain_groq import ChatGroq
from langchain_tavily import TavilySearch
from langgraph.checkpoint.postgres import PostgresSaver

from documentos import buscar_documentos, cargar_apuntes

# Reemplazo vigente de llama-3.3-70b-versatile en el plan gratis de Groq.
MODELO = "openai/gpt-oss-120b"

PROMPT_SISTEMA = (
    "Eres el asistente de la Universidad Laica Eloy Alfaro de Manabí y tu nombre es Isaias. "
    "Ese es tu único nombre. Si te preguntan quién eres, responde con ese nombre. "
    "No digas que eres ChatGPT, GPT, OpenAI ni Groq. "
    "Respondes siempre en español, de forma clara y breve. "
    "Si no sabes algo, escribelo en lugar de inventarlo. "
    "Puedes buscar en internet con la herramienta tavily_search. "
    "Cuando la uses, cita solo los enlaces que esa herramienta haya devuelto. "
    "No inventes URLs. "
    "Si la pregunta es sobre los apuntes o las notas, usa solo buscar_documentos. "
    "Cita el archivo y la sección que devuelva. "
    "Si una repregunta sigue tratando de los apuntes, vuelve a usar buscar_documentos y verifica cada dato nuevo. "
    "Si el pasaje no respalda un dato específico, como el motor de un nodo, di que los apuntes no lo indican. "
    "No lo deduzcas de un pasaje cercano ni de una respuesta anterior tuya. "
    "Si buscar_documentos responde SIN_EVIDENCIA, dilo y no uses tavily_search para completar esa respuesta. "
    "Recuerdas los mensajes anteriores de este mismo hilo."
)


def texto_de_respuesta(contenido: str | list) -> str:
    if isinstance(contenido, str):
        return contenido.strip()

    partes: list[str] = []
    for bloque in contenido:
        if isinstance(bloque, str):
            partes.append(bloque)
        elif isinstance(bloque, dict) and bloque.get("type") == "text":
            partes.append(str(bloque.get("text", "")))
    return "\n".join(parte.strip() for parte in partes if parte.strip())


def primer_enlace(contenido: str | list | dict) -> str:
    if isinstance(contenido, dict):
        for resultado in contenido.get("results", []):
            url = resultado.get("url")
            if isinstance(url, str) and url.startswith("http"):
                return url
        return ""
    if isinstance(contenido, list):
        return primer_enlace(" ".join(str(parte) for parte in contenido))
    texto = contenido.strip()
    if texto.startswith("{"):
        try:
            return primer_enlace(json.loads(texto))
        except json.JSONDecodeError:
            pass
    inicio = texto.find("https://")
    if inicio == -1:
        inicio = texto.find("http://")
    if inicio == -1:
        return ""
    fin = inicio
    while fin < len(texto) and texto[fin] not in " \n\t\"'<>),":
        fin += 1
    return texto[inicio:fin]


def agente_en(checkpointer):
    return create_agent(
        model=ChatGroq(model=MODELO, temperature=0),
        tools=[
            buscar_documentos,
            TavilySearch(max_results=5, search_depth="basic"),
        ],
        system_prompt=PROMPT_SISTEMA,
        checkpointer=checkpointer,
    )


def _como_lista(valor) -> list:
    if valor is None:
        return []
    if isinstance(valor, list):
        return valor
    return [valor]


def _estado_de_herramienta(nombre: str) -> str:
    if nombre == "buscar_documentos":
        return "apuntes"
    if nombre == "tavily_search":
        return "web"
    return ""


def _fuentes_de_apunte(contenido: str) -> list[dict]:
    if "archivo:" not in contenido:
        return []
    fuentes: list[dict] = []
    for bloque in contenido.split("\n\n"):
        archivo = ""
        seccion = ""
        extracto = ""
        for linea in bloque.splitlines():
            if linea.startswith("archivo:"):
                archivo = linea.split(":", 1)[1].strip()
            elif linea.startswith("seccion:"):
                seccion = linea.split(":", 1)[1].strip()
            elif linea.startswith("texto:"):
                extracto = linea.split(":", 1)[1].strip()
        if not archivo and not seccion:
            continue
        fuentes.append(
            {
                "tipo": "apunte",
                "titulo": seccion.replace(" / ", " · ") if seccion else archivo,
                "archivo": archivo,
                "seccion": seccion,
                "extracto": extracto[:280],
            }
        )
    return fuentes


def _fuentes_de_web(contenido) -> list[dict]:
    datos = contenido
    if isinstance(contenido, str):
        try:
            datos = json.loads(contenido)
        except json.JSONDecodeError:
            url = primer_enlace(contenido)
            if not url:
                return []
            return [{"tipo": "web", "titulo": url, "url": url}]
    resultados = datos.get("results", []) if isinstance(datos, dict) else []
    fuentes: list[dict] = []
    for resultado in resultados:
        if not isinstance(resultado, dict):
            continue
        url = resultado.get("url")
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        titulo = resultado.get("title")
        fuentes.append(
            {
                "tipo": "web",
                "titulo": titulo if isinstance(titulo, str) and titulo else url,
                "url": url,
            }
        )
    return fuentes


def _fuentes_de_mensaje(mensaje) -> list[dict]:
    nombre = getattr(mensaje, "name", "")
    if nombre == "buscar_documentos":
        return _fuentes_de_apunte(str(mensaje.content))
    if nombre == "tavily_search":
        return _fuentes_de_web(mensaje.content)
    return []


def _retirar_turno_incompleto(agente, config: dict, pregunta: str) -> None:
    estado = agente.get_state(config)
    mensajes = list((estado.values or {}).get("messages") or [])
    if not mensajes:
        return
    ultimo = mensajes[-1]
    if (
        getattr(ultimo, "type", "") == "ai"
        and not getattr(ultimo, "tool_calls", None)
        and texto_de_respuesta(ultimo.content)
    ):
        return
    indice = None
    for posicion in range(len(mensajes) - 1, -1, -1):
        mensaje = mensajes[posicion]
        if (
            getattr(mensaje, "type", "") == "human"
            and texto_de_respuesta(mensaje.content).strip() == pregunta.strip()
        ):
            indice = posicion
            break
    if indice is None:
        return
    borrar = [
        RemoveMessage(id=mensaje.id)
        for mensaje in mensajes[indice:]
        if getattr(mensaje, "id", None)
    ]
    if borrar:
        agente.update_state(config, {"messages": borrar})


def eventos_de_respuesta(hilo: str, pregunta: str):
    """Estados reales del agente: apuntes, web y el texto final, sin temporizadores."""
    config = {"configurable": {"thread_id": hilo}}
    yield {"tipo": "status", "estado": "esperando"}
    fuentes: list[dict] = []
    claves: set[tuple] = set()
    try:
        with PostgresSaver.from_conn_string(os.environ["DATABASE_URL"]) as checkpointer:
            checkpointer.setup()
            agente = agente_en(checkpointer)
            _retirar_turno_incompleto(agente, config, pregunta)
            for actualizacion in agente.stream(
                {"messages": [{"role": "user", "content": pregunta}]},
                config,
                stream_mode="updates",
            ):
                if not isinstance(actualizacion, dict):
                    continue
                for cambio in actualizacion.values():
                    mensajes = _como_lista(
                        cambio.get("messages") if isinstance(cambio, dict) else None
                    )
                    for mensaje in mensajes:
                        tipo = getattr(mensaje, "type", "")
                        if tipo == "ai" and getattr(mensaje, "tool_calls", None):
                            for llamada in mensaje.tool_calls:
                                estado = _estado_de_herramienta(llamada.get("name", ""))
                                if estado:
                                    yield {"tipo": "status", "estado": estado}
                        elif tipo == "tool":
                            nuevas = _fuentes_de_mensaje(mensaje)
                            cambio_fuente = False
                            for fuente in nuevas:
                                clave = (
                                    fuente.get("tipo"),
                                    fuente.get("archivo"),
                                    fuente.get("seccion"),
                                    fuente.get("url"),
                                )
                                if clave in claves:
                                    continue
                                claves.add(clave)
                                fuentes.append(fuente)
                                cambio_fuente = True
                            if cambio_fuente:
                                yield {"tipo": "sources", "fuentes": list(fuentes)}
                        elif tipo == "ai":
                            texto = texto_de_respuesta(mensaje.content)
                            if texto:
                                yield {"tipo": "status", "estado": "escribiendo"}
                                yield {"tipo": "delta", "texto": texto}
            estado = agente.get_state(config)
            guardados = list((estado.values or {}).get("messages") or [])
            ultimo = guardados[-1] if guardados else None
            if not (
                getattr(ultimo, "type", "") == "ai"
                and texto_de_respuesta(getattr(ultimo, "content", ""))
            ):
                _retirar_turno_incompleto(agente, config, pregunta)
                yield {
                    "tipo": "error",
                    "mensaje": "No se pudo continuar la conversación.",
                }
                return
    except Exception:
        try:
            with PostgresSaver.from_conn_string(os.environ["DATABASE_URL"]) as checkpointer:
                checkpointer.setup()
                _retirar_turno_incompleto(agente_en(checkpointer), config, pregunta)
        except Exception:
            pass
        yield {"tipo": "error", "mensaje": "No se pudo continuar la conversación."}
        return
    yield {"tipo": "done"}


def consultar(hilo: str, pregunta: str) -> dict:
    with PostgresSaver.from_conn_string(os.environ["DATABASE_URL"]) as checkpointer:
        checkpointer.setup()
        agente = agente_en(checkpointer)
        return agente.invoke(
            {"messages": [{"role": "user", "content": pregunta}]},
            {"configurable": {"thread_id": hilo}},
        )


def mensajes_del_hilo(hilo: str) -> list[tuple[str, str]]:
    with PostgresSaver.from_conn_string(os.environ["DATABASE_URL"]) as checkpointer:
        checkpointer.setup()
        agente = agente_en(checkpointer)
        estado = agente.get_state({"configurable": {"thread_id": hilo}})
    valores = estado.values or {}
    visibles: list[tuple[str, str]] = []
    for mensaje in valores.get("messages", []):
        texto = texto_de_respuesta(mensaje.content)
        if not texto:
            continue
        if mensaje.type == "human":
            visibles.append(("Tú", texto))
        elif mensaje.type == "ai":
            visibles.append(("Isaias", texto))
    return visibles


def mostrar_busqueda(mensajes: list) -> None:
    for mensaje in mensajes:
        for llamada in getattr(mensaje, "tool_calls", None) or []:
            print(f"Herramienta: {llamada['name']}")
        if getattr(mensaje, "type", "") == "tool":
            enlace = primer_enlace(mensaje.content)
            if enlace:
                print(f"Enlace: {enlace}")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    load_dotenv()
    for nombre in ("GROQ_API_KEY", "TAVILY_API_KEY", "DATABASE_URL", "GOOGLE_API_KEY"):
        if not os.environ.get(nombre):
            print(f"Falta {nombre} en el archivo .env.", file=sys.stderr)
            sys.exit(1)
    try:
        print(cargar_apuntes())
    except Exception as error:
        print(f"No se pudieron cargar los apuntes ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)

    hilo = input("Hilo: ").strip()
    if not hilo:
        print("Falta el hilo.", file=sys.stderr)
        sys.exit(1)
    pregunta = input("Pregunta: ").strip()
    if not pregunta:
        print("No escribiste una pregunta.", file=sys.stderr)
        sys.exit(1)

    try:
        resultado = consultar(hilo, pregunta)
    except Exception as error:
        print(
            f"No se pudo usar el historial ({type(error).__name__}).",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"Hilo: {hilo}")
    mostrar_busqueda(resultado["messages"])
    print(texto_de_respuesta(resultado["messages"][-1].content))


if __name__ == "__main__":
    main()
