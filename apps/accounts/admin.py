from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminUserCreationForm, UserChangeForm
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from common.admin import (
    InspectionAdmin,
    InspectionInline,
    OperationalAdminMixin,
    list_link,
    object_link,
    status_badge,
)

from .choices import RevocationReasonChoices
from .models import AuthEmail, AuthRateBucket, AuthSession, EmailChallenge, User


class CreateUserForm(AdminUserCreationForm):
    class Meta(AdminUserCreationForm.Meta):
        model = User
        fields = ("email",)


class ChangeUserForm(UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User
        fields = "__all__"


class ActiveSessionInline(InspectionInline):
    model = AuthSession
    verbose_name_plural = "Active authentication sessions"
    fields = (
        "transport",
        "client_type",
        "client_summary",
        "last_ip",
        "last_seen_at",
        "expires_at",
    )
    readonly_fields = fields
    classes = ("collapse",)
    ordering = ("-created_at", "id")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(revoked_at__isnull=True, expires_at__gt=timezone.now())
        )

    @admin.display(description="Browser / OS")
    def client_summary(self, obj):
        return " / ".join(filter(None, (obj.browser, obj.os))) or "Unknown"


@admin.register(User)
class AccountAdmin(OperationalAdminMixin, UserAdmin):
    add_form = CreateUserForm
    form = ChangeUserForm
    ordering = ("email",)
    list_display = (
        "email",
        "first_name",
        "is_profile_complete",
        "gender",
        "is_active",
        "verified",
        "is_staff",
        "active_sessions",
        "date_joined",
    )
    list_filter = ("is_active", "is_staff")
    search_fields = ("email", "first_name")
    search_help_text = "Search email, first name or paste an exact user UUID."
    autocomplete_fields = ("city",)
    date_hierarchy = "date_joined"
    readonly_fields = (
        "id",
        "date_joined",
        "last_login",
        "email_verified_at",
        "is_profile_complete",
        "active_sessions",
        "session_history_link",
    )
    export_fields = (
        ("id", "User ID"),
        ("email", "Email"),
        ("first_name", "First name"),
        ("gender", "Gender"),
        ("is_active", "Active"),
        ("is_staff", "Staff"),
        ("date_joined", "Joined at (UTC)"),
    )
    fieldsets = (
        (None, {"fields": ("id", "email", "password")}),
        (
            "Profile",
            {
                "fields": (
                    "first_name",
                    "date_of_birth",
                    "gender",
                    "city",
                    "experience_level",
                    "is_profile_complete",
                )
            },
        ),
        (
            "Permissions",
            {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")},
        ),
        ("Dates", {"fields": ("date_joined", "last_login", "email_verified_at")}),
        (
            "Related records",
            {
                "fields": (
                    "active_sessions",
                    "session_history_link",
                )
            },
        ),
    )
    add_fieldsets = ((None, {"fields": ("email", "password1", "password2")}),)
    inlines = (ActiveSessionInline,)

    def get_inline_instances(self, request, obj=None):
        if obj is None:
            return []
        return super().get_inline_instances(request, obj)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                _active_sessions=Count(
                    "auth_sessions",
                    filter=Q(
                        auth_sessions__revoked_at__isnull=True,
                        auth_sessions__expires_at__gt=timezone.now(),
                    ),
                    distinct=True,
                ),
            )
        )

    @admin.display(description="Verified", boolean=True)
    def verified(self, obj):
        return obj.email_verified_at is not None

    @admin.display(description="Active sessions", ordering="_active_sessions")
    def active_sessions(self, obj):
        if obj is None:
            return "—"
        return list_link(AuthSession, obj._active_sessions, user__id__exact=obj.pk, state="active")

    @admin.display(description="Session history")
    def session_history_link(self, obj):
        if obj is None:
            return "—"
        return list_link(AuthSession, "View all sessions", user__id__exact=obj.pk)


class SessionStateFilter(admin.SimpleListFilter):
    title = "session state"
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return (("active", "Active"), ("revoked", "Revoked"), ("expired", "Expired"))

    def queryset(self, request, queryset):
        if self.value() == "active":
            return queryset.filter(revoked_at__isnull=True, expires_at__gt=timezone.now())
        if self.value() == "revoked":
            return queryset.filter(revoked_at__isnull=False)
        if self.value() == "expired":
            return queryset.filter(revoked_at__isnull=True, expires_at__lte=timezone.now())
        return queryset


@admin.register(AuthSession)
class AuthSessionAdmin(InspectionAdmin):
    list_display = (
        "reference",
        "user_link",
        "state",
        "client_type",
        "device_type",
        "client_summary",
        "last_ip",
        "last_seen_at",
        "expires_at",
    )
    list_display_links = ("reference",)
    list_filter = (SessionStateFilter, "client_type")
    search_fields = ("user__email", "browser", "os", "created_ip", "last_ip")
    search_help_text = "Search email, browser, OS or IP; paste an exact session UUID."
    list_select_related = ("user",)
    ordering = ("-created_at", "id")
    date_hierarchy = "created_at"
    readonly_fields = ("user_link", "state")
    fieldsets = (
        (
            "Identity",
            {"fields": ("id", "user_link", "installation_id", "state", "transport", "client_type")},
        ),
        (
            "Device (client-reported)",
            {
                "fields": (
                    "device_type",
                    "device_model",
                    "device_brand",
                    "is_emulator",
                    "browser",
                    "browser_version",
                    "os",
                    "os_version",
                    "app_version",
                    "app_build",
                    "time_zone",
                    "locale",
                    "user_agent",
                )
            },
        ),
        (
            "Network and activity",
            {
                "fields": (
                    "created_ip",
                    "last_ip",
                    "last_seen_at",
                    "last_refreshed_at",
                )
            },
        ),
        (
            "Lifecycle (UTC)",
            {"fields": ("created_at", "expires_at", "revoked_at", "revocation_reason")},
        ),
    )
    actions = ("export_csv", "revoke_sessions")
    export_fields = (
        ("id", "Session ID"),
        ("user__email", "User"),
        ("transport", "Transport"),
        ("client_type", "Client"),
        ("device_type", "Device"),
        ("browser", "Browser"),
        ("os", "OS"),
        ("device_model", "Device model"),
        ("os_version", "OS version"),
        ("app_version", "App version"),
        ("installation_id", "Installation ID"),
        ("created_ip", "Initial IP"),
        ("last_ip", "Last IP"),
        ("created_at", "Created (UTC)"),
        ("last_seen_at", "Last activity (UTC)"),
        ("expires_at", "Expires (UTC)"),
        ("revoked_at", "Revoked (UTC)"),
        ("revocation_reason", "Revocation reason"),
    )

    @admin.display(description="User", ordering="user__email")
    def user_link(self, obj):
        return object_link(obj.user)

    @admin.display(description="State")
    def state(self, obj):
        if obj.revoked_at:
            return status_badge("Revoked", "danger")
        if obj.expires_at <= timezone.now():
            return status_badge("Expired", "warning")
        return status_badge("Active", "success")

    @admin.display(description="Browser / OS")
    def client_summary(self, obj):
        return " / ".join(filter(None, (obj.device_model, obj.browser, obj.os))) or "Unknown"

    def has_delete_permission(self, request, obj=None):
        # Missing session identities are rejected by both JWT authentication and refresh.
        return request.user.has_perm("accounts.delete_authsession")

    def has_revoke_permission(self, request):
        return request.user.has_perm("accounts.change_authsession")

    @admin.action(description="Revoke selected active sessions", permissions=["revoke"])
    def revoke_sessions(self, request, queryset):
        now = timezone.now()
        with transaction.atomic():
            sessions = queryset.filter(revoked_at__isnull=True, expires_at__gt=now)
            # Keep audit logging bounded in memory and atomic with the revocation.
            for session in sessions.order_by("pk").iterator(chunk_size=200):
                self.log_change(request, session, "Revoked authentication session.")
            revoked = sessions.update(
                revoked_at=now, revocation_reason=RevocationReasonChoices.ADMIN
            )
        self.message_user(request, f"Revoked {revoked} active session(s).", messages.SUCCESS)


@admin.register(EmailChallenge)
class EmailChallengeAdmin(InspectionAdmin):
    """Inspect and delete verification records without exposing their secrets."""

    list_display = (
        "reference",
        "email",
        "purpose",
        "attempts",
        "verified_at",
        "consumed_at",
        "expires_at",
    )
    list_filter = ("purpose", ("verified_at", admin.EmptyFieldListFilter))
    search_fields = ("email",)
    ordering = ("-created_at", "id")
    date_hierarchy = "created_at"
    actions = ("delete_selected",)
    readonly_fields = ("emails_link",)
    fields = (
        "id",
        "email",
        "purpose",
        "subject_id",
        "attempts",
        "created_at",
        "expires_at",
        "resend_at",
        "verified_at",
        "grant_expires_at",
        "consumed_at",
        "emails_link",
    )

    @admin.display(description="Email deliveries")
    def emails_link(self, obj):
        return list_link(AuthEmail, "View emails", challenge__id__exact=obj.pk)

    def has_delete_permission(self, request, obj=None):
        return request.user.has_perm("accounts.delete_emailchallenge")


@admin.register(AuthEmail)
class AuthEmailAdmin(InspectionAdmin):
    """Inspect mail delivery and retries without exposing encrypted codes."""

    list_display = (
        "reference",
        "recipient",
        "purpose",
        "attempts",
        "available_at",
        "delivered_at",
        "failed_at",
    )
    list_filter = (
        "challenge__purpose",
        ("delivered_at", admin.EmptyFieldListFilter),
        ("failed_at", admin.EmptyFieldListFilter),
    )
    search_fields = ("challenge__email",)
    list_select_related = ("challenge",)
    ordering = ("-created_at", "id")
    date_hierarchy = "created_at"
    actions = ("delete_selected",)
    readonly_fields = ("challenge_link", "recipient", "purpose")
    fields = (
        "id",
        "challenge_link",
        "recipient",
        "purpose",
        "created_at",
        "available_at",
        "attempts",
        "delivered_at",
        "failed_at",
        "lease_until",
        "lease_id",
    )

    @admin.display(description="Challenge")
    def challenge_link(self, obj):
        return object_link(obj.challenge, str(obj.challenge_id)[:8])

    @admin.display(description="Email", ordering="challenge__email")
    def recipient(self, obj):
        return obj.challenge.email

    @admin.display(description="Purpose", ordering="challenge__purpose")
    def purpose(self, obj):
        return obj.challenge.get_purpose_display()

    def has_delete_permission(self, request, obj=None):
        return request.user.has_perm("accounts.delete_authemail")


@admin.register(AuthRateBucket)
class AuthRateBucketAdmin(InspectionAdmin):
    """Inspect counters and delete them to reset limits during debugging."""

    list_display = ("key", "count", "expires_at")
    search_fields = ("key",)
    ordering = ("-expires_at", "key")
    fields = ("key", "count", "expires_at")
    actions = ("delete_selected",)

    def has_delete_permission(self, request, obj=None):
        return request.user.has_perm("accounts.delete_authratebucket")
