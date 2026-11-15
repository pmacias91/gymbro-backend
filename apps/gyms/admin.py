from django.contrib import admin
from django.db.models import Count
from django.utils.html import format_html, format_html_join

from common.admin import InspectionAdmin, RecordAdmin, list_link, object_link, status_badge

from .choices import GymImportResultChoices
from .models import Gym, GymChain, GymImport, UserGym


@admin.register(GymChain)
class GymChainAdmin(RecordAdmin):
    list_display = ("name", "slug", "is_active", "gyms_count")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("name", "id")
    export_fields = (
        ("id", "Chain ID"),
        ("name", "Name"),
        ("slug", "Slug"),
        ("website_url", "Website"),
        ("is_active", "Active"),
    )
    fieldsets = (
        (None, {"fields": ("name", "slug", "website_url", "is_active")}),
        ("Record details", {"fields": ("id", "created_at", "updated_at")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_gyms_count=Count("gyms"))

    @admin.display(description="Gyms", ordering="_gyms_count")
    def gyms_count(self, obj):
        return list_link(Gym, obj._gyms_count, chain__id__exact=obj.pk)


@admin.register(Gym)
class GymAdmin(RecordAdmin):
    prepopulated_fields = {"slug": ("name",)}
    list_display = (
        "name",
        "chain",
        "city",
        "address",
        "postal_code",
        "is_active",
        "members_count",
    )
    list_filter = (
        "is_active",
        ("chain", admin.RelatedOnlyFieldListFilter),
        ("city__country", admin.RelatedOnlyFieldListFilter),
    )
    search_fields = ("name", "address", "postal_code", "slug", "city__name", "chain__name")
    search_help_text = "Search name, address, postal code, city or chain; paste an exact gym UUID."
    ordering = ("name", "city__name", "id")
    list_select_related = ("chain", "city", "city__country")
    autocomplete_fields = ("chain", "city")
    export_fields = (
        ("id", "Gym ID"),
        ("name", "Name"),
        ("chain__name", "Chain"),
        ("city__name", "City"),
        ("city__country__iso_code", "Country"),
        ("address", "Address"),
        ("postal_code", "Postal code"),
        ("slug", "Slug"),
        ("website_url", "Website"),
        ("latitude", "Latitude"),
        ("longitude", "Longitude"),
        ("is_active", "Active"),
    )
    fieldsets = (
        (None, {"fields": ("name", "slug", "chain", "city", "website_url", "is_active")}),
        ("Location", {"fields": ("address", "postal_code", "latitude", "longitude")}),
        ("Record details", {"fields": ("id", "created_at", "updated_at")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_members_count=Count("user_gyms"))

    @admin.display(description="Members", ordering="_members_count")
    def members_count(self, obj):
        return list_link(UserGym, obj._members_count, gym__id__exact=obj.pk)


@admin.register(UserGym)
class UserGymAdmin(InspectionAdmin):
    list_display = ("reference", "member_link", "gym_link", "access_type", "created_at")
    list_display_links = ("reference",)
    list_filter = ("access_type", ("gym__city__country", admin.RelatedOnlyFieldListFilter))
    search_fields = ("user__email", "gym__name", "gym__city__name")
    search_help_text = "Search member email, gym or city; paste an exact membership UUID."
    list_select_related = ("user", "gym", "gym__city")
    ordering = ("created_at", "id")
    date_hierarchy = "created_at"
    readonly_fields = ("member_link", "gym_link")
    export_fields = (
        ("id", "Membership ID"),
        ("user__email", "Member"),
        ("gym__name", "Gym"),
        ("gym__city__name", "City"),
        ("access_type", "Access type"),
        ("created_at", "Joined at (UTC)"),
    )
    fieldsets = (
        (None, {"fields": ("id", "member_link", "gym_link", "access_type")}),
        ("Record details", {"fields": ("created_at", "updated_at")}),
    )

    def has_delete_permission(self, request, obj=None):
        # Support may remove a membership; the API enforces no further invariants on delete.
        return admin.ModelAdmin.has_delete_permission(self, request, obj)

    @admin.display(description="Member", ordering="user__email")
    def member_link(self, obj):
        return object_link(obj.user)

    @admin.display(description="Gym", ordering="gym__name")
    def gym_link(self, obj):
        return object_link(obj.gym)


def _message_table(entries, columns):
    """Render [{"line": ..., ...}] entries as an HTML table; every value is escaped."""
    if not entries:
        return "None"
    header = format_html_join("", "<th>{}</th>", ((label,) for _, label in columns))
    body = format_html_join(
        "",
        "<tr>{}</tr>",
        (
            (
                format_html_join(
                    "",
                    "<td>{}</td>",
                    (
                        (entry.get(key) if entry.get(key) is not None else "—",)
                        for key, _ in columns
                    ),
                ),
            )
            for entry in entries
        ),
    )
    return format_html('<table class="import-messages"><tr>{}</tr>{}</table>', header, body)


@admin.register(GymImport)
class GymImportAdmin(InspectionAdmin):
    """Read-only history of CSV imports of gyms (previews are not recorded)."""

    list_display = (
        "reference",
        "created_at",
        "result_badge",
        "uploader",
        "city_label",
        "file_name",
        "rows_summary",
        "warnings_count",
    )
    list_display_links = ("reference",)
    list_filter = ("result", ("city", admin.RelatedOnlyFieldListFilter))
    search_fields = ("file_name", "file_sha256", "user_email", "city_name")
    search_help_text = "Search file name, SHA-256, uploader email or city; paste an exact UUID."
    list_select_related = ("user", "city")
    ordering = ("-created_at", "id")
    date_hierarchy = "created_at"
    readonly_fields = (
        "result_badge",
        "uploader",
        "city_label",
        "errors_table",
        "warnings_table",
    )
    fieldsets = (
        (None, {"fields": ("id", "result_badge", "created_at", "uploader", "city_label")}),
        ("File", {"fields": ("file_name", "file_size", "file_sha256")}),
        (
            "Rows",
            {
                "fields": (
                    "total_rows",
                    "created_count",
                    "updated_count",
                    "duplicate_count",
                    "invalid_count",
                )
            },
        ),
        ("Errors", {"fields": ("errors_table",)}),
        ("Warnings", {"fields": ("warnings_table",)}),
    )
    export_fields = (
        ("id", "Import ID"),
        ("created_at", "Imported at (UTC)"),
        ("result", "Result"),
        ("user_email", "Uploader"),
        ("city_name", "City"),
        ("file_name", "File name"),
        ("file_size", "Size (bytes)"),
        ("file_sha256", "SHA-256"),
        ("total_rows", "Rows"),
        ("created_count", "Created"),
        ("updated_count", "Updated"),
        ("duplicate_count", "Unchanged"),
        ("invalid_count", "Invalid"),
    )

    @admin.display(description="Result", ordering="result")
    def result_badge(self, obj):
        succeeded = obj.result == GymImportResultChoices.SUCCEEDED
        return status_badge(obj.get_result_display(), "success" if succeeded else "danger")

    @admin.display(description="Uploader", ordering="user_email")
    def uploader(self, obj):
        if obj.user:
            return object_link(obj.user, obj.user_email or str(obj.user))
        return f"{obj.user_email} (deleted)" if obj.user_email else "—"

    @admin.display(description="City", ordering="city_name")
    def city_label(self, obj):
        if obj.city:
            return object_link(obj.city, obj.city_name or str(obj.city))
        return f"{obj.city_name} (deleted)" if obj.city_name else "—"

    @admin.display(description="Created / updated / unchanged / invalid")
    def rows_summary(self, obj):
        return (
            f"{obj.created_count} / {obj.updated_count} / "
            f"{obj.duplicate_count} / {obj.invalid_count}"
        )

    @admin.display(description="Warnings")
    def warnings_count(self, obj):
        return len(obj.warnings)

    @admin.display(description="Errors")
    def errors_table(self, obj):
        return _message_table(
            obj.errors, (("line", "Line"), ("field", "Field"), ("message", "Message"))
        )

    @admin.display(description="Warnings")
    def warnings_table(self, obj):
        return _message_table(obj.warnings, (("line", "Line"), ("message", "Message")))
