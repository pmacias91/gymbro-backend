from django.contrib import admin
from django.urls import include, path

from apps.accounts.views import MeView
from common.health import health, ready
from common.openapi import docs_urlpatterns

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/auth/", include("apps.accounts.urls")),
    path("api/v1/users/me/", MeView.as_view(), name="me"),
    path("api/v1/", include("apps.location.urls")),
    path("api/v1/", include("apps.gyms.urls")),
    path("health/", health),
    path("health/ready/", ready),
    *docs_urlpatterns(),
]
