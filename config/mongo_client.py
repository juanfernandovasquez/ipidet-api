import atexit
import certifi
from pymongo import MongoClient
from config.coleccion import Base
from config.settings import MONGODB_URI, DB_NAME

_client = MongoClient(
    MONGODB_URI,
    tlsCAFile=certifi.where(),
    # Abrir una conexión segura a Atlas cuesta varias idas y vueltas (~0,5 s). Cerrarlas a los 30 s hacía pagar eso casi en
    # cada clic; ahora quedan listas entre una pantalla y la siguiente (Atlas gratuito admite 500).
    maxPoolSize=30,            # las pantallas leen en paralelo (webapp/paralelo.py)
    minPoolSize=3,
    maxIdleTimeMS=15 * 60_000,
    serverSelectionTimeoutMS=5_000,
    connectTimeoutMS=5_000,
    socketTimeoutMS=30_000,
)
db = Base(_client, DB_NAME)

# Cerrar el pool limpiamente cuando el proceso termina,
# para no dejar conexiones "colgadas" en Atlas durante redeploys.
atexit.register(_client.close)
