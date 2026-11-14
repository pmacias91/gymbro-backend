"""Small, shared building blocks for the operational Django admin."""

import csv
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import admin
from django.http import HttpResponse
from django.urls import reverse
from django.utils.html import format_html


def object_link(obj, label=None):
    if obj is None:
        return "—"
    opts = obj._meta
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[obj.pk])
    text = label if label is not None else str(obj)
    return format_html('<a href="{}" title="{}">{}</a>', url, text, text)


def list_link(model, label, **filters):
    opts = model._meta
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")
    if filters:
        url = f"{url}?{urlencode(filters)}"
    return format_html('<a href="{}">{}</a>', url, label)


def status_badge(label, tone="neutral"):
    return format_html('<span class="status-badge status-{}">{}</span>', tone, label)


def csv_value(value):
    text = "" if value is None else str(value)
    # Spreadsheet programs must not interpret user-supplied labels as formulas.
    if isinstance(value, str) and (
        text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n"))
    ):
        return "'" + text
    return text


class OperationalAdminMixin:
    class Media:
        css = {"all": ("admin/operations.css",)}

    list_per_page = 50
    list_max_show_all = 200
    show_full_result_count = False
    show_facets = admin.ShowFacets.ALLOW
    empty_value_display = "—"
    export_fields = ()
    actions = ("export_csv",)

    def get_search_results(self, request, queryset, search_term):
        original = queryset
        result, duplicates = super().get_search_results(request, queryset, search_term)
        try:
            identity = UUID(search_term)
        except (ValueError, TypeError, AttributeError):
            return result, duplicates
        return result | original.filter(pk=identity), duplicates

    @admin.display(description="Reference", ordering="id")
    def reference(self, obj):
        return str(obj.pk)[:8]

    @admin.action(description="Export selected rows (CSV)", permissions=["view"])
    def export_csv(self, request, queryset):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="{self.model._meta.model_name}.csv"'
        )
        response["Cache-Control"] = "no-store"
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow([label for _, label in self.export_fields])
        fields = [field for field, _ in self.export_fields]
        for row in queryset.values_list(*fields).iterator(chunk_size=1000):
            writer.writerow([csv_value(value) for value in row])
        return response


class RecordAdmin(OperationalAdminMixin, admin.ModelAdmin):
    readonly_fields = ("id", "created_at", "updated_at")


class InspectionAdmin(OperationalAdminMixin, admin.ModelAdmin):
    """Inspect workflow records without bypassing their application services."""

    def get_readonly_fields(self, request, obj=None):
        return (
            tuple(field.name for field in self.model._meta.concrete_fields) + self.readonly_fields
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class InspectionInline(admin.TabularInline):
    extra = 0
    show_change_link = True
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
