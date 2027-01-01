"""El CSS preparado corresponde a las plantillas de hoy (si no, el navegador vuelve a fabricar los estilos en cada pantalla)."""
import re
import unittest

from webapp import tailwind


class Estilos(unittest.TestCase):
    def test_al_dia(self):
        self.assertIn(f"huella {tailwind.huella()} ", tailwind.CSS.read_text(encoding="utf-8").split("\n")[0],
                      "Una plantilla usa clases nuevas. Corre: python construir_css.py")

    def test_trae_las_dificiles(self):
        css = tailwind.CSS.read_text(encoding="utf-8")
        for clase in ("bg-brand-700", "bg-rose-100", r"hover\:border-cyan-300", r"text-\[22px\]", r"sm\:grid-cols-2"):
            self.assertIn("." + clase, css)

    def test_las_clases_armadas_son_solo_las_previstas(self):
        """Un color armado con {{ }} dentro de una clase solo se reconoce con esta forma: bg-{{ color }}-100."""
        raras = [m for t in tailwind.fuentes() for m in re.findall(r"(?:bg|text|border)-(?:\$\{|'\s*\+|'\s*~)[^\"]{0,30}", t)]
        self.assertEqual(raras, [])


if __name__ == "__main__":
    unittest.main()
