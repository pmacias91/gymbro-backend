from django.urls import path

from .views import CityListView, CountryListView

urlpatterns = [
    path("countries/", CountryListView.as_view(), name="country-list"),
    path("cities/", CityListView.as_view(), name="city-list"),
]
