"""Carga los Markdown de docs/ en Neon. Se puede ejecutar varias veces."""

import sys

from dotenv import load_dotenv

from documentos import cargar_apuntes


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    try:
        print(cargar_apuntes())
    except Exception as error:
        print(f"No se pudieron cargar los apuntes ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
