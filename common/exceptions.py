import logging
import traceback

from django.conf import settings
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)


def exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    if response is None:
        if settings.DEBUG:
            logger.exception("Unhandled API error in %s", type(context["view"]).__name__)
        else:
            # No request bodies, URLs, SQL parameters, exception strings or local variables.
            logger.error(
                "Unhandled API error type=%s view=%s frames=%s",
                type(exc).__name__,
                type(context["view"]).__name__,
                [
                    (frame.filename, frame.lineno, frame.name)
                    for frame in traceback.extract_tb(exc.__traceback__)
                ],
            )
        return Response({"errors": {"detail": "Internal server error."}}, status=500)
    response.data = {"errors": response.data}
    return response
