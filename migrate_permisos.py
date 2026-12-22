"""Pasa los permisos de los usuarios a las secciones separadas (idempotente; nadie pierde acceso).

El 2026-12-07 algunas casillas se separaron: Socios → también Público; Cobranzas → también Empresas, Productos,
IPIDET y consejo, Sitio web y Configuración; Finanzas → también Egresos; Comunicaciones → también Cola de emails
(auth.SEPARADAS_DE). Quien tenía la casilla original recibe las nuevas con el mismo nivel. Los administradores
no se tocan (entran a todo).

    python migrate_permisos.py --probar
    python migrate_permisos.py
"""
import sys

from webapp import auth


def main(probar: bool) -> None:
    cambios = 0
    for u in auth.users_col.find({"role": {"$ne": "admin"}}, {"email": 1, "permisos": 1}):
        niveles = auth.leer_permisos(u.get("permisos"))
        nuevos = dict(niveles)
        for origen, destinos in auth.SEPARADAS_DE.items():
            if origen in niveles:
                for d in destinos:
                    if d not in nuevos:
                        nuevos[d] = niveles[origen]
        if nuevos != niveles:
            cambios += 1
            print(f"{u.get('email')}: + {', '.join(sorted(set(nuevos) - set(niveles)))}")
            if not probar:
                auth.update_user_permisos(str(u["_id"]), auth.escribir_permisos(
                    nuevos, auth.leer_acciones(u.get("permisos"))))
    print(f"Usuarios actualizados: {cambios}" + (" (prueba: no se escribió nada)" if probar else ""))


if __name__ == "__main__":
    main("--probar" in sys.argv)
