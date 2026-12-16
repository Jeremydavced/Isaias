# Isaías

Isaías es un tutor académico que responde con citas de los apuntes de estudio. El corpus inicial incluye apuntes de PortuData y bases de datos distribuidas. No es un asistente oficial de la ULEAM.

**Aplicación:** [isaias-psi.vercel.app/entrar](https://isaias-psi.vercel.app/entrar). Este README describe el código de este repositorio; no se ha verificado que esa URL ejecute el mismo commit.

## Arquitectura

1. **Interfaz:** FastAPI, plantillas Jinja2 y CSS. El usuario se registra, inicia sesión, crea hilos y reabre conversaciones.
2. **Agente:** `main.py` usa `create_agent` de LangChain y `ChatGroq`. Las herramientas son `buscar_documentos` para los apuntes y Tavily para una búsqueda web explícita. Si los apuntes no respaldan la respuesta, el agente debe indicarlo en vez de completar la respuesta con una búsqueda web no solicitada.
3. **RAG:** `documentos.py` procesa Markdown de `docs/`, genera embeddings de Gemini y los guarda en Neon (PostgreSQL con pgvector). La búsqueda por distancia coseno recupera hasta tres fragmentos y filtra por distancia. Cada resultado indica archivo y sección. La interfaz distingue estas citas de los enlaces web.
4. **Sesiones:** Neon guarda usuarios, sesiones e hilos. El servidor comprueba de quién es el hilo antes de leer o escribir. `PostgresSaver` de LangGraph conserva el estado de cada conversación y su `thread_id` incluye el identificador del usuario y el del hilo.

## Ejecutar en local

Usa Python 3.12 y una base de desarrollo de Neon con pgvector habilitado. En Windows y en macOS/Linux, ejecuta desde la raíz:

```sh
python -m venv .venv
```

Activa el entorno (`.\.venv\Scripts\Activate.ps1` en PowerShell, `source .venv/bin/activate` en macOS/Linux) y ejecuta:

```sh
python -m pip install -r requirements.txt
python -m pip install pgvector
```

`documentos.py` importa el paquete Python `pgvector`, que no figura en el `requirements.txt` revisado; por eso se instala aparte en un entorno nuevo. Es distinto de la extensión instalada en PostgreSQL.

Configura estas variables en el entorno (o en un `.env` local, excluido de Git). No escribas valores en el README, en capturas ni en el repositorio.

| Variable | Para qué se usa |
| --- | --- |
| `DATABASE_URL` | Conexión al PostgreSQL de Neon para usuarios, sesiones, mensajes y vectores. |
| `GROQ_API_KEY` | Modelo de chat. |
| `GOOGLE_API_KEY` | Embeddings Gemini de los apuntes. |
| `TAVILY_API_KEY` | Búsqueda web solicitada. |

Carga los apuntes en la base de desarrollo y arranca la web:

```sh
python cargar.py
python -m uvicorn web:app --host 127.0.0.1 --port 8000
```

Abre `http://127.0.0.1:8000`. El arranque también prepara las tablas y carga los apuntes. No uses datos privados para la demo. En Vercel, usa las variables de entorno del proyecto, no un `.env` subido a Git.

## Decisión de fragmentación

El fragmentador separa Markdown por encabezados y conserva la ruta del archivo y la jerarquía de títulos. Esto mantiene cada explicación corta con su contexto y permite citar su sección. **La unidad actual es una sección completa de tamaño variable; no hay tamaño máximo fijo ni solapamiento (0).** Elige secciones breves para no mezclar conceptos. Los apartados largos pueden reducir la precisión, por lo que conviene validar una división de tamaño acotado con solapamiento dentro de cada sección antes de indexar documentos extensos.

## Comprobar antes de entregar

- **Apuntes:** pregunta «Según mis apuntes, ¿qué pasa con la vista global si Patio deja de responder?». Comprueba que aparece `docs/portudata.md`, sección `PortuData / Vista global`.
- **Sin respaldo:** pide una respuesta sobre un tema ausente de los apuntes. Debe reconocer que no tiene respaldo y no buscar en la web sin permiso.
- **Fuente externa:** solicita explícitamente una búsqueda web y verifica que la respuesta distinga la fuente web de los apuntes e incluya un enlace.
- **Persistencia:** crea un hilo; sal, entra de nuevo con la misma cuenta y reabre el hilo. Comprueba que se conservan el historial y el contexto.
- **Aislamiento:** entra desde otra ventana privada con una segunda cuenta. El hilo anterior no debe aparecer ni abrirse con su URL; hazlo solo con cuentas de prueba autorizadas.
- **Producción:** abre la aplicación desde otra sesión de navegador y repite estas pruebas con datos de prueba. No muestres claves ni credenciales en el informe o el video.

Para la entrega, añade por separado el enlace del video de hasta tres minutos y el informe PDF. Las credenciales de prueba se comparten únicamente por el canal privado de entrega que indique el docente.
