from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone
from rest_framework import serializers

from apps.location.models import City
from apps.location.serializers import CitySerializer

from .choices import (
    NATIVE_CLIENT_TYPE_CHOICES,
    ClientTypeChoices,
    DeviceTypeChoices,
    TransportChoices,
)
from .models import AuthSession, User, UserManager
from .services import update_user_profile


class UserSerializer(serializers.ModelSerializer):
    city = CitySerializer(read_only=True)
    city_id = serializers.PrimaryKeyRelatedField(
        source="city",
        queryset=City.objects.filter(country__is_active=True),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "date_joined",
            "email_verified_at",
            "first_name",
            "date_of_birth",
            "gender",
            "city",
            "city_id",
            "experience_level",
            "is_profile_complete",
        )
        read_only_fields = (
            "id",
            "email",
            "date_joined",
            "email_verified_at",
            "is_profile_complete",
        )

    def validate_date_of_birth(self, value):
        """Validate adulthood on the server without relying on the mobile clock."""
        if value is None:
            return value
        today = timezone.localdate()
        age = today.year - value.year - ((today.month, today.day) < (value.month, value.day))
        if value.year < 1900:
            raise serializers.ValidationError("Use a date of birth from 1900 onwards.")
        if age < 18:
            raise serializers.ValidationError("You must be at least 18 years old.")
        return value

    def update(self, instance, validated_data):
        return update_user_profile(user=instance, changes=validated_data)


class CredentialsSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=128)

    def validate_email(self, value):
        return UserManager.normalize_email(value)


class DeviceMetadataSerializer(serializers.Serializer):
    device_type = serializers.ChoiceField(choices=DeviceTypeChoices.choices, required=False)
    device_model = serializers.CharField(max_length=100, required=False, allow_blank=True)
    device_brand = serializers.CharField(max_length=100, required=False, allow_blank=True)
    os_version = serializers.CharField(max_length=100, required=False, allow_blank=True)
    app_version = serializers.CharField(max_length=50, required=False, allow_blank=True)
    app_build = serializers.CharField(max_length=50, required=False, allow_blank=True)
    time_zone = serializers.CharField(max_length=100, required=False, allow_blank=True)
    locale = serializers.CharField(max_length=35, required=False, allow_blank=True)
    is_emulator = serializers.BooleanField(required=False)

    def validate_time_zone(self, value):
        if value:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise serializers.ValidationError("Use an IANA time zone.") from None
        return value


class NativeClientMetadataSerializer(serializers.Serializer):
    installation_id = serializers.UUIDField(required=False)
    device = DeviceMetadataSerializer(required=False)
    client_type = serializers.ChoiceField(
        choices=NATIVE_CLIENT_TYPE_CHOICES,
        default=ClientTypeChoices.UNKNOWN,
    )


class NativeCredentialsSerializer(CredentialsSerializer, NativeClientMetadataSerializer):
    """Validate credentials and metadata for a native client login."""


class EmailChallengeStartSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)

    def validate_email(self, value):
        return UserManager.normalize_email(value)


class EmailChallengeReferenceSerializer(serializers.Serializer):
    challenge_id = serializers.UUIDField()


class EmailChallengeVerificationSerializer(EmailChallengeReferenceSerializer):
    code = serializers.RegexField(r"^[0-9]{6}$", max_length=6, min_length=6)


class PasswordSetupSerializer(serializers.Serializer):
    """Validate the grant and new password for registration or recovery."""

    grant = serializers.CharField(min_length=32, max_length=128, trim_whitespace=False)
    password = serializers.CharField(max_length=128, trim_whitespace=False, write_only=True)


class NativeRegistrationCompletionSerializer(
    PasswordSetupSerializer, NativeClientMetadataSerializer
):
    """Validate password and metadata to complete native registration."""


class AuthSessionSerializer(serializers.ModelSerializer):
    installation_id = serializers.UUIDField(read_only=True, allow_null=True)
    is_current = serializers.SerializerMethodField()
    device_label = serializers.SerializerMethodField()

    class Meta:
        model = AuthSession
        fields = (
            "id",
            "installation_id",
            "device_label",
            "transport",
            "client_type",
            "user_agent",
            "device_type",
            "browser",
            "os",
            "browser_version",
            "os_version",
            "device_model",
            "device_brand",
            "app_version",
            "app_build",
            "time_zone",
            "locale",
            "is_emulator",
            "created_ip",
            "last_ip",
            "created_at",
            "last_seen_at",
            "last_refreshed_at",
            "expires_at",
            "is_current",
        )
        read_only_fields = fields

    def get_is_current(self, obj) -> bool:
        return obj.pk == self.context["request"].auth_session.pk

    def get_device_label(self, obj) -> str:
        if obj.transport == TransportChoices.COOKIE:
            return " / ".join(filter(None, (obj.browser, obj.os))) or "Web browser"
        return obj.device_model or obj.get_client_type_display()


class RefreshInputSerializer(serializers.Serializer):
    refresh = serializers.CharField(trim_whitespace=False, max_length=4096)
