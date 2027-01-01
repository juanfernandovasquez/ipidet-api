"""Cómo lee la plataforma sus colecciones (lo usan config/mongo_client.py y las pruebas)."""
from pymongo.collection import Collection
from pymongo.database import Database

LOTE = 5_000   # documentos por viaje


class Coleccion(Collection):
    """La base entrega solo 101 documentos en el primer viaje y el resto en otros: casi toda lista pagaba dos o tres viajes
    (0,1–0,2 s cada uno). Pidiendo más de una vez, es uno. El límite sigue siendo 16 MB por viaje."""
    def find(self, *args, **kwargs):
        kwargs.setdefault("batch_size", LOTE)
        return super().find(*args, **kwargs)

    def aggregate(self, pipeline, *args, **kwargs):
        if not any("$out" in p or "$merge" in p for p in pipeline):
            kwargs.setdefault("batchSize", LOTE)
        return super().aggregate(pipeline, *args, **kwargs)


class Base(Database):
    def __getitem__(self, nombre):
        return Coleccion(self, nombre)
