"""Lo que tarda se hace aparte: la persona sigue trabajando y se entera al terminar, en la pantalla en la que esté.

La ruta responde al instante con `lanzar(...)`; el pulso de la página (`/api/estado`, ipidet.js) muestra el avance y, al final,
el resultado con su enlace. Esto es solo el avance en pantalla y vive en memoria: lo que se hizo queda en la base, en su
sección. Si el servidor se reinicia a la mitad, se pierde el aviso, nunca el registro.
"""
import logging
import secrets
import threading
import time

log = logging.getLogger(__name__)
_MINUTOS = 15            # cuánto se recuerda lo terminado, para avisar a quien estaba en otra pestaña
_candado = threading.Lock()
_trabajos: dict[str, "Trabajo"] = {}


class Trabajo:
    def __init__(self, titulo: str, usuario: str, clave: str = "", enlace: str = "", total: int = 0):
        self.id, self.titulo, self.usuario, self.clave = secrets.token_hex(6), titulo, usuario, clave
        self.enlace, self.total, self.hecho = enlace, total, 0
        self.estado, self.texto, self.fin = "en_curso", "", 0.0      # en_curso | listo | error

    def avanzar(self, hecho: int) -> None:
        self.hecho = hecho

    def terminar(self, texto: str, error: bool = False, enlace: str = "") -> None:
        self.texto, self.enlace = texto[:400], enlace or self.enlace
        self.fin, self.estado = time.time(), "error" if error else "listo"

    def como_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("id", "titulo", "estado", "texto", "enlace", "hecho", "total")}


def nuevo(titulo: str, usuario: str, clave: str = "", enlace: str = "", total: int = 0) -> tuple[Trabajo, bool]:
    """(trabajo, es_nuevo). Con `clave`, si ya hay uno igual en curso devuelve ese: dos clics no lo hacen dos veces."""
    with _candado:
        for k in [k for k, t in _trabajos.items() if t.fin and time.time() - t.fin > _MINUTOS * 60]:
            del _trabajos[k]
        if clave:
            for t in _trabajos.values():
                if t.clave == clave and t.estado == "en_curso":
                    return t, False
        t = Trabajo(titulo, usuario, clave, enlace, total)
        _trabajos[t.id] = t
        return t, True


def lanzar(titulo: str, usuario: str, funcion, *args, clave: str = "", enlace: str = "") -> bool:
    """Corre `funcion(*args)` en otro hilo. Devuelve su mensaje, o (mensaje, enlace). Un ValueError es un aviso para la
    persona; cualquier otro error va al registro. False si ya estaba en curso."""
    t, es_nuevo = nuevo(titulo, usuario, clave, enlace)
    if not es_nuevo:
        return False

    def correr():
        try:
            r = funcion(*args)
            texto, destino = r if isinstance(r, tuple) else (r, "")
            t.terminar(texto or "Listo.", enlace=destino)
        except ValueError as e:
            t.terminar(str(e), error=True)
        except Exception as e:   # noqa: BLE001 — el hilo no tiene a quién avisar: queda en pantalla y en el registro
            log.exception("trabajo «%s»", titulo)
            t.terminar(f"No se pudo completar: {str(e)[:200]}", error=True)

    threading.Thread(target=correr, name="trabajo", daemon=True).start()
    return True


def de(usuario: str) -> list[dict]:
    with _candado:
        return [t.como_dict() for t in _trabajos.values() if t.usuario == usuario]
