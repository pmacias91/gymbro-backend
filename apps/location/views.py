from drf_spectacular.utils import extend_schema

from common.openapi import error_responses
from common.views import CatalogueListView

from .models import City, Country
from .serializers import CityFilterSerializer, CitySerializer, CountrySerializer


class CountryListView(CatalogueListView):
    queryset = Country.objects.filter(is_active=True)
    serializer_class = CountrySerializer


@extend_schema(
    parameters=[CityFilterSerializer],
    responses={200: CitySerializer(many=True), **error_responses(400)},
)
class CityListView(CatalogueListView):
    queryset = City.objects.filter(country__is_active=True)
    serializer_class = CitySerializer

    def get_queryset(self):
        params = CityFilterSerializer(data=self.request.query_params)
        params.is_valid(raise_exception=True)
        queryset = super().get_queryset()
        if "country_id" in params.validated_data:
            queryset = queryset.filter(country_id=params.validated_data["country_id"])
        return queryset
