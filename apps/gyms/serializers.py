from django.core.exceptions import NON_FIELD_ERRORS
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.settings import api_settings

from apps.location.serializers import CitySerializer
from common.serializers import ModelValidationMixin

from . import csv_import
from .choices import AccessTypeChoices
from .models import Gym, GymChain, UserGym
from .services import join_gym, update_user_gym


class GymChainSerializer(ModelValidationMixin, serializers.ModelSerializer):
    class Meta:
        model = GymChain
        fields = ("id", "name", "slug", "website_url", "is_active")
        extra_kwargs = {"slug": {"validators": []}}


class GymSerializer(ModelValidationMixin, serializers.ModelSerializer):
    class Meta:
        model = Gym
        # "chain" is null for independent gyms.
        fields = (
            "id",
            "city",
            "chain",
            "name",
            "slug",
            "address",
            "postal_code",
            "website_url",
            "latitude",
            "longitude",
            "is_active",
        )
        # ModelValidationMixin handles uniqueness.
        validators = []
        extra_kwargs = {"slug": {"validators": []}}


class GymFilterSerializer(serializers.Serializer):
    country_id = serializers.UUIDField(required=False, help_text="Only gyms in this country.")
    city_id = serializers.UUIDField(required=False, help_text="Only gyms in this city.")
    chain_id = serializers.UUIDField(required=False, help_text="Only gyms of this chain.")
    # None prevents an omitted query parameter from filtering by chain.
    independent = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="true: only gyms without a chain; false: only gyms in a chain.",
    )

    def validate(self, attrs):
        if attrs.get("independent") and "chain_id" in attrs:
            raise serializers.ValidationError(
                {"independent": ["Independent gyms cannot be filtered by chain."]}
            )
        return attrs


class UserGymSerializer(serializers.ModelSerializer):
    gym = GymSerializer(read_only=True)
    gym_id = serializers.PrimaryKeyRelatedField(
        source="gym",
        queryset=Gym.objects.filter(is_active=True, city__country__is_active=True).filter(
            Q(chain__isnull=True) | Q(chain__is_active=True)
        ),
        write_only=True,
    )

    class Meta:
        model = UserGym
        fields = ("id", "gym", "gym_id", "access_type", "created_at")
        read_only_fields = ("id", "created_at")

    def create(self, validated_data):
        return join_gym(
            user=self.context["request"].user,
            gym=validated_data["gym"],
            access_type=validated_data["access_type"],
        )


class UserGymUpdateSerializer(serializers.ModelSerializer):
    """Change how the user accesses a saved gym; the gym itself is not replaceable."""

    gym = GymSerializer(read_only=True)

    class Meta:
        model = UserGym
        fields = ("id", "gym", "access_type", "created_at")
        read_only_fields = ("id", "created_at")

    def update(self, instance, validated_data):
        return update_user_gym(membership=instance, changes=validated_data)


@extend_schema_field(OpenApiTypes.UUID)
class SelectableGymField(serializers.PrimaryKeyRelatedField):
    """Active gyms, plus gyms the user already saved so a list can be resent unchanged."""

    def get_queryset(self):
        saved = UserGym.objects.filter(user=self.context["request"].user).values("gym_id")
        return Gym.objects.filter(
            (
                Q(is_active=True, city__country__is_active=True)
                & (Q(chain__isnull=True) | Q(chain__is_active=True))
            )
            | Q(pk__in=saved)
        )


class UserGymEntrySerializer(serializers.Serializer):
    gym_id = SelectableGymField(source="gym")
    # Omitted: keep an existing entry's access type; new entries require one.
    access_type = serializers.ChoiceField(
        choices=AccessTypeChoices.choices,
        required=False,
        help_text="Required for new entries; omitted on saved entries to keep their access type.",
    )


class UserGymReplaceSerializer(serializers.Serializer):
    """Complete list of the user's gyms; an empty list clears it, a missing one is invalid."""

    gyms = UserGymEntrySerializer(many=True, allow_empty=True)

    def validate_gyms(self, value):
        gym_ids = [entry["gym"].pk for entry in value]
        if len(gym_ids) != len(set(gym_ids)):
            raise serializers.ValidationError("List each gym only once.")
        saved = set(
            UserGym.objects.filter(user=self.context["request"].user).values_list(
                "gym_id", flat=True
            )
        )
        if any(entry["gym"].pk not in saved and "access_type" not in entry for entry in value):
            raise serializers.ValidationError("New gyms require an access_type.")
        return value


class GymImportSerializer(serializers.Serializer):
    # Record empty-file failures in import history.
    file = serializers.FileField(
        allow_empty_file=True,
        help_text=(
            f"UTF-8 CSV with the columns {', '.join(csv_import.COLUMNS)}; optionally "
            f"{', '.join(csv_import.OPTIONAL_COLUMNS)}. At most "
            f"{csv_import.MAX_FILE_BYTES // 1024} KiB and {csv_import.MAX_ROWS} rows."
        ),
    )
    city_id = serializers.UUIDField(help_text="City for all imported gyms.")
    dry_run = serializers.BooleanField(
        default=False,
        help_text=("true: preview, not recorded. false or omitted: import and record history."),
    )


class GymImportChainSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    slug = serializers.CharField()


class GymImportGymSerializer(serializers.Serializer):
    """The gym a row describes, with its values cleaned as they would be saved."""

    name = serializers.CharField()
    address = serializers.CharField()
    postal_code = serializers.CharField()
    slug = serializers.CharField()
    website_url = serializers.URLField(allow_blank=True)
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, allow_null=True)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, allow_null=True)
    is_active = serializers.BooleanField()
    chain = GymImportChainSerializer(
        allow_null=True, help_text="Matched chain; null for independent gyms."
    )


class GymImportConflictSerializer(serializers.Serializer):
    """A gym already saved in the city that the row cannot coexist with."""

    id = serializers.UUIDField(source="gym.id")
    name = serializers.CharField(source="gym.name")
    address = serializers.CharField(source="gym.address")
    slug = serializers.CharField(source="gym.slug")
    is_active = serializers.BooleanField(source="gym.is_active")
    reasons = serializers.ListField(
        child=serializers.ChoiceField(
            choices=[csv_import.CONFLICT_NAME_ADDRESS, csv_import.CONFLICT_SLUG]
        ),
        help_text="Matching name/address (case-insensitive) or slug.",
    )
    differences = serializers.ListField(
        child=serializers.ChoiceField(choices=csv_import.GYM_FIELDS),
        help_text="Fields differing from the saved gym.",
    )


class GymImportChangeSerializer(serializers.Serializer):
    """Changed value; chains use {id, name} or null."""

    field = serializers.ChoiceField(choices=csv_import.GYM_FIELDS)
    old = serializers.JSONField(help_text="Saved value.")
    new = serializers.JSONField(help_text="Value from the file.")


def _change_value(name, value):
    if name == "chain":
        return {"id": str(value.pk), "name": value.name, "slug": value.slug} if value else None
    if name in ("latitude", "longitude"):
        return str(value) if value is not None else None
    return value


class GymImportRowSerializer(serializers.Serializer):
    line = serializers.IntegerField(help_text="Row start line; header is line 1.")
    action = serializers.ChoiceField(
        choices=[csv_import.CREATE, csv_import.UPDATE, csv_import.DUPLICATE, csv_import.ERROR],
        help_text=(
            "create: new; update: changed; duplicate: unchanged; error: rejects the import."
        ),
    )
    gym = GymImportGymSerializer(
        source="values", allow_null=True, help_text="Null for malformed rows."
    )
    duplicate_of_gym_id = serializers.UUIDField(
        source="duplicate_of_gym.pk", allow_null=True, help_text="Identical saved gym."
    )
    duplicate_of_line = serializers.IntegerField(
        allow_null=True, help_text="Identical earlier row number."
    )
    update_of_gym_id = serializers.UUIDField(
        source="update_of_gym.pk", allow_null=True, help_text="Gym being updated."
    )
    changes = serializers.SerializerMethodField(help_text="Old and new values for updated fields.")
    errors = serializers.SerializerMethodField(help_text="Messages by field or non_field_errors.")
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text="Unmatched or ambiguous chains; gym stays independent.",
    )
    conflicts = GymImportConflictSerializer(many=True)

    @extend_schema_field(
        serializers.DictField(child=serializers.ListField(child=serializers.CharField()))
    )
    def get_errors(self, row):
        return api_errors(row.errors)

    @extend_schema_field(GymImportChangeSerializer(many=True))
    def get_changes(self, row):
        return [
            {
                "field": name,
                "old": _change_value(name, getattr(row.update_of_gym, name)),
                "new": _change_value(name, row.values[name]),
            }
            for name in row.changes
        ]


class GymImportSummarySerializer(serializers.Serializer):
    total_rows = serializers.IntegerField()
    to_create = serializers.IntegerField(help_text="Gyms an import would create.")
    to_update = serializers.IntegerField(help_text="Saved gyms an import would change.")
    duplicates = serializers.IntegerField(help_text="Unchanged saved gyms or repeated rows.")
    invalid = serializers.IntegerField(help_text="Invalid rows; any reject the import.")
    chained = serializers.IntegerField(help_text="Gyms to create or update with a chain.")
    independent = serializers.IntegerField(help_text="Gyms to create or update without one.")
    rows_with_warnings = serializers.IntegerField()
    rows_with_conflicts = serializers.IntegerField(help_text="Rows clashing with saved gyms.")


class GymImportPreviewSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(help_text="Always true: nothing was saved.")
    city = CitySerializer()
    summary = GymImportSummarySerializer()
    rows = GymImportRowSerializer(many=True)


class GymImportAppliedSerializer(serializers.Serializer):
    applied = serializers.IntegerField(help_text="Created plus updated gyms; 0 if unchanged.")


def api_errors(errors: dict) -> dict:
    """Django's message_dict with the API's name for errors not tied to one field."""
    return {
        api_settings.NON_FIELD_ERRORS_KEY if key == NON_FIELD_ERRORS else key: messages
        for key, messages in errors.items()
    }
