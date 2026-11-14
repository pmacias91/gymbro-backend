from django.apps import AppConfig
from django.db.backends.signals import connection_created

from .sqlite import configure_sqlite_connection


class CommonConfig(AppConfig):
    name = "common"

    def ready(self):
        connection_created.connect(
            configure_sqlite_connection,
            dispatch_uid="common.configure_sqlite_connection",
        )
