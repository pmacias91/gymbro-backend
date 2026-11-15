from django.urls import path

from .views import (
    GymChainListView,
    GymImportView,
    GymListView,
    UserGymDetailView,
    UserGymListView,
)

urlpatterns = [
    path("gym-chains/", GymChainListView.as_view(), name="gym-chain-list"),
    path("gyms/", GymListView.as_view(), name="gym-list"),
    path("gyms/import/", GymImportView.as_view(), name="gym-import"),
    path("users/me/gyms/", UserGymListView.as_view(), name="my-gym-list"),
    path(
        "users/me/gyms/<uuid:membership_id>/",
        UserGymDetailView.as_view(),
        name="my-gym-detail",
    ),
]
