"""Console logging filters for local development."""

import logging


class HideSuccessfulAdminStatic(logging.Filter):
    def filter(self, record):
        status = getattr(record, "status_code", None)
        if record.name != "django.server" or status is None or status >= 400:
            return True
        if not isinstance(record.args, tuple) or not record.args:
            return True
        request_line = str(record.args[0]).split(" ", 2)
        if len(request_line) < 2:
            return True
        path = request_line[1].partition("?")[0]
        return not path.startswith("/static/admin/")


class HideSuccessfulReadiness(logging.Filter):
    def filter(self, record):
        if record.name != "django.server" or getattr(record, "status_code", None) != 200:
            return True
        if not isinstance(record.args, tuple) or not record.args:
            return True
        request_line = str(record.args[0]).split(" ", 2)
        return not (
            len(request_line) == 3
            and request_line[0] == "GET"
            and request_line[1].partition("?")[0] == "/health/ready/"
        )
