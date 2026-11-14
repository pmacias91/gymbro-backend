from django.contrib import admin
from django.db.models import Count

from common.admin import RecordAdmin, list_link

from .models import City, Country


@admin.register(Country)
class CountryAdmin(RecordAdmin):
    list_display = ("name", "iso_code", "is_active", "cities_count")
    list_filter = ("is_active",)
    search_fields = ("name", "iso_code")
    ordering = ("name", "id")
    export_fields = (("id", "Country ID"), ("name", "Name"), ("iso_code", "ISO code"))
    fieldsets = (
        (None, {"fields": ("name", "iso_code", "is_active")}),
        ("Record details", {"fields": ("id", "created_at", "updated_at")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_cities_count=Count("cities"))

    @admin.display(description="Cities", ordering="_cities_count")
    def cities_count(self, obj):
        return list_link(City, obj._cities_count, country__id__exact=obj.pk)


@admin.register(City)
class CityAdmin(RecordAdmin):
    list_display = ("name", "country", "region", "province", "external_code")
    list_filter = (("country", admin.RelatedOnlyFieldListFilter),)
    search_fields = ("name", "province", "region", "external_code", "country__name")
    ordering = ("name", "country__name", "province", "id")
    list_select_related = ("country",)
    autocomplete_fields = ("country",)
    export_fields = (
        ("id", "City ID"),
        ("name", "Name"),
        ("country__iso_code", "Country"),
        ("region", "Region"),
        ("province", "Province"),
        ("external_code", "External code"),
    )
    fieldsets = (
        (None, {"fields": ("name", "country")}),
        ("Administrative area", {"fields": ("region", "province", "external_code")}),
        ("Record details", {"fields": ("id", "created_at", "updated_at")}),
    )
