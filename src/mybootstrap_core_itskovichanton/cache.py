"""Простой Redis-кэш приложения: hash ``{app}:cache``, значения — dict (или другой класс через vc)."""
from src.mybootstrap_core_itskovichanton.redis_service import RedisService
from src.mybootstrap_ioc_itskovichanton.ioc import bean


@bean
class Persistence:
    """Ключ-значение в Redis через make_map. Используется для произвольного кэша сервиса."""

    rds: RedisService

    def init(self, **kwargs):
        self._cache = self.rds.make_map(hname="cache", value_class=dict)

    def save(self, k, v):
        """Записать значение по ключу."""
        self._cache.set(k, v)

    def get(self, k, value_class=dict):
        """Прочитать значение; ``value_class`` передаётся в deserializer map'а."""
        return self._cache.get(k, vc=value_class)

    def delete(self, k):
        """Удалить ключ."""
        self._cache.delete(k)
