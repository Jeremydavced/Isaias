"""Fragmenta los Markdown de docs/ y los guarda en Neon con pgvector."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg
from langchain_core.tools import tool
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from pgvector.psycopg import register_vector
from pgvector.utils import Vector

CARPETA_DOCS = Path("docs")
MODELO_EMBEDDINGS = "gemini-embedding-001"
TABLA = "apuntes"
LIMITE_DISTANCIA = 0.30
ENCABEZADO = re.compile(r"^(#{1,6})\s+(\S.*)$")


@dataclass(frozen=True)
class Fragmento:
    archivo: str
    encabezado: str
    texto: str

    @property
    def id(self) -> str:
        origen = f"{self.archivo}\n{self.encabezado}\n{self.texto}"
        return hashlib.sha256(origen.encode("utf-8")).hexdigest()


def fragmentar_markdown(archivo: str, contenido: str) -> list[Fragmento]:
    niveles: list[tuple[int, str]] = []
    lineas: list[str] = []
    fragmentos: list[Fragmento] = []

    def titulo() -> str:
        if not niveles:
            return "Sin encabezado"
        return " / ".join(nombre for _, nombre in niveles)

    def cerrar() -> None:
        texto = "\n".join(lineas).strip()
        lineas.clear()
        if texto:
            fragmentos.append(Fragmento(archivo, titulo(), texto))

    for linea in contenido.splitlines():
        coincidencia = ENCABEZADO.match(linea.strip())
        if coincidencia is None:
            lineas.append(linea)
            continue
        cerrar()
        nivel = len(coincidencia.group(1))
        while niveles and niveles[-1][0] >= nivel:
            niveles.pop()
        niveles.append((nivel, coincidencia.group(2).strip()))
    cerrar()
    return fragmentos


def fragmentos_de_docs() -> list[Fragmento]:
    if not CARPETA_DOCS.is_dir():
        return []
    fragmentos: list[Fragmento] = []
    for ruta in sorted(CARPETA_DOCS.rglob("*.md")):
        archivo = ruta.as_posix()
        fragmentos.extend(fragmentar_markdown(archivo, ruta.read_text(encoding="utf-8")))
    return fragmentos


def _embeddings() -> GoogleGenerativeAIEmbeddings:
    return GoogleGenerativeAIEmbeddings(model=MODELO_EMBEDDINGS)


def _dimension_real(embeddings: GoogleGenerativeAIEmbeddings) -> int:
    texto = "control de dimension"
    vector_documento = embeddings.embed_documents([texto])[0]
    vector_consulta = embeddings.embed_query(texto)
    if len(vector_documento) != len(vector_consulta) or not vector_documento:
        raise RuntimeError("La dimensión de documentos y consultas no coincide.")
    return len(vector_documento)


def _dimension_tabla(conexion: psycopg.Connection) -> int | None:
    fila = conexion.execute(
        """
        SELECT format_type(a.atttypid, a.atttypmod) AS tipo
        FROM pg_attribute AS a
        JOIN pg_class AS c ON c.oid = a.attrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname = %s
          AND a.attname = 'vector'
          AND NOT a.attisdropped
        """,
        (TABLA,),
    ).fetchone()
    if fila is None:
        return None
    coincidencia = re.fullmatch(r"vector\((\d+)\)", fila[0])
    if coincidencia is None:
        raise RuntimeError("La columna vector no tiene una dimensión fija.")
    return int(coincidencia.group(1))


def _asegurar_tabla(conexion: psycopg.Connection, dimension: int) -> None:
    conexion.execute("CREATE EXTENSION IF NOT EXISTS vector")
    existente = _dimension_tabla(conexion)
    if existente is None:
        conexion.execute(
            f"""
            CREATE TABLE {TABLA} (
                id TEXT PRIMARY KEY,
                texto TEXT NOT NULL,
                vector vector({dimension}) NOT NULL,
                archivo TEXT NOT NULL,
                encabezado TEXT NOT NULL
            )
            """
        )
        return
    if existente != dimension:
        raise RuntimeError(
            f"La tabla {TABLA} guarda vectores de {existente} y Gemini devolvió {dimension}."
        )


def cargar_apuntes() -> str:
    if not os.environ.get("GOOGLE_API_KEY"):
        raise RuntimeError("Falta GOOGLE_API_KEY")
    if not os.environ.get("DATABASE_URL"):
        raise RuntimeError("Falta DATABASE_URL")

    fragmentos = fragmentos_de_docs()
    embeddings = _embeddings()
    dimension = _dimension_real(embeddings)
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conexion:
        register_vector(conexion)
        _asegurar_tabla(conexion, dimension)
        if not fragmentos:
            conexion.execute(f"DELETE FROM {TABLA}")
            return f"Apuntes: 0 archivos, 0 fragmentos, dimensión {dimension}"

        archivos = sorted({fragmento.archivo for fragmento in fragmentos})
        ids = [fragmento.id for fragmento in fragmentos]
        # Un archivo borrado de docs/ seguiría apareciendo en la búsqueda.
        conexion.execute(
            f"DELETE FROM {TABLA} WHERE NOT (archivo = ANY(%s))",
            (archivos,),
        )
        conexion.execute(
            f"DELETE FROM {TABLA} WHERE archivo = ANY(%s) AND NOT (id = ANY(%s))",
            (archivos, ids),
        )
        ya_guardados = {
            fila[0]
            for fila in conexion.execute(
                f"SELECT id FROM {TABLA} WHERE id = ANY(%s)",
                (ids,),
            ).fetchall()
        }
        pendientes = [fragmento for fragmento in fragmentos if fragmento.id not in ya_guardados]
        if pendientes:
            vectores = embeddings.embed_documents(
                [fragmento.texto for fragmento in pendientes],
                output_dimensionality=dimension,
            )
            if any(len(vector) != dimension for vector in vectores):
                raise RuntimeError("Un fragmento no tiene la dimensión comprobada.")
            with conexion.cursor() as cursor:
                cursor.executemany(
                    f"""
                    INSERT INTO {TABLA} (id, texto, vector, archivo, encabezado)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    [
                        (
                            fragmento.id,
                            fragmento.texto,
                            Vector(vector),
                            fragmento.archivo,
                            fragmento.encabezado,
                        )
                        for fragmento, vector in zip(pendientes, vectores, strict=True)
                    ],
                )
        total = conexion.execute(f"SELECT count(*) FROM {TABLA}").fetchone()[0]
    return (
        f"Apuntes: {len(archivos)} archivos, {total} fragmentos, "
        f"nuevos {len(pendientes)}, dimensión {dimension}"
    )


def _buscar(consulta: str) -> str:
    embeddings = _embeddings()
    with psycopg.connect(os.environ["DATABASE_URL"]) as conexion:
        register_vector(conexion)
        dimension = _dimension_tabla(conexion)
        if dimension is None:
            return "SIN_EVIDENCIA"
        vector = embeddings.embed_query(consulta, output_dimensionality=dimension)
        if len(vector) != dimension:
            raise RuntimeError("La consulta no tiene la dimensión de la tabla.")
        filas = conexion.execute(
            f"""
            SELECT texto, archivo, encabezado, vector <=> %s AS distancia
            FROM {TABLA}
            ORDER BY distancia
            LIMIT 3
            """,
            (Vector(vector),),
        ).fetchall()
    cercanos = [fila for fila in filas if fila[3] <= LIMITE_DISTANCIA]
    if not cercanos:
        return "SIN_EVIDENCIA"
    partes = []
    for texto, archivo, encabezado, _distancia in cercanos:
        partes.append(f"archivo: {archivo}\nseccion: {encabezado}\ntexto: {texto.strip()}")
    return "\n\n".join(partes)


@tool
def buscar_documentos(consulta: str) -> str:
    """Busca en los apuntes de docs/.

    Úsala cuando la pregunta sea sobre los apuntes, las notas o el material de estudio.
    Devuelve el archivo, la sección y el texto, o SIN_EVIDENCIA si ningún pasaje responde.
    Si no hay respaldo, no completes la respuesta con una búsqueda web.
    """
    return _buscar(consulta)
