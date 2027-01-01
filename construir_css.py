"""Genera webapp/static/tailwind.css con las clases que usan las plantillas (ver webapp/tailwind.py).

    python construir_css.py

Correrlo después de usar en una plantilla una clase de Tailwind que no se usaba. Abre un navegador sin ventana (Brave o
Chrome, con Playwright, como sync_redes.py) y usa el mismo compilador que antes corría en cada página. No toca la base."""
import asyncio
import re
from pathlib import Path

from webapp import tailwind
from webapp.vendor import _obtener

BRAVE = next((p for p in (Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
                          Path(r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe")) if p.exists()), None)


async def compilar(clases: list[str]) -> str:
    from playwright.async_api import async_playwright
    codigo = _obtener("tailwind.js")[0].decode("utf-8")
    async with async_playwright() as p:
        nav = await p.chromium.launch(**({"executable_path": str(BRAVE)} if BRAVE else {"channel": "chrome"}))
        try:
            pag = await nav.new_page()
            await pag.set_content("<!DOCTYPE html><html><head></head><body><div id='x'></div></body></html>")
            await pag.evaluate("c => document.getElementById('x').setAttribute('class', c)", " ".join(clases))
            await pag.add_script_tag(content=codigo)
            await pag.evaluate(f"() => {{ tailwind.config = {tailwind.configuracion()}; }}")
            css, antes = "", None
            for _ in range(60):                       # termina cuando el resultado deja de cambiar
                await pag.wait_for_timeout(250)
                css = await pag.evaluate("() => [...document.querySelectorAll('head style')].map(s => s.textContent).join('\\n')")
                if css and css == antes and ".bg-brand-700" in css:
                    return css
                antes = css
        finally:
            await nav.close()
    raise SystemExit("El compilador no terminó: no se cambió nada.")


def main():
    css = asyncio.run(compilar(tailwind.candidatas()))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"\s*\n\s*", "", css)
    css = re.sub(r"(?<!:)\s+([{};,])", r"\1", css)      # «--tw-pan-x: ;» necesita su espacio
    css = re.sub(r"([{};,])\s+", r"\1", css).replace(";}", "}")
    tailwind.CSS.write_text(f"/* huella {tailwind.huella()} · generado por construir_css.py: no editar a mano */\n{css}\n", encoding="utf-8", newline="\n")
    print(f"Listo: {tailwind.CSS.stat().st_size / 1024:.0f} KB, {css.count('{')} reglas")


if __name__ == "__main__":
    main()
