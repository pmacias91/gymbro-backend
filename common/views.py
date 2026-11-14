from rest_framework import filters, generics
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import SAFE_METHODS, AllowAny

from .permissions import AdminModelPermissions


class CataloguePagination(PageNumberPagination):
    page_size = 50


class CatalogueListView(generics.ListAPIView):
    permission_classes = [AllowAny]
    pagination_class = CataloguePagination
    filter_backends = [filters.SearchFilter]
    search_fields = ["name"]


class CatalogueListCreateView(CatalogueListView, generics.CreateAPIView):
    """Public catalogue that accounts allowed to add the model in the Django admin can extend."""

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            return super().get_permissions()
        return [AdminModelPermissions()]
