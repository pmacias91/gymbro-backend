from copy import copy

from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.settings import api_settings

CONFLICT_MESSAGE = "This conflicts with a record saved at the same time. Try again."


def _serializer_errors(exc):
    return {
        api_settings.NON_FIELD_ERRORS_KEY if field == NON_FIELD_ERRORS else field: messages
        for field, messages in exc.message_dict.items()
    }


class ModelValidationMixin:
    """Use full_clean() for model constraints; disable DRF uniqueness validators."""

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = copy(self.instance) if self.instance else self.Meta.model()
        for field, value in attrs.items():
            setattr(instance, field, value)
        try:
            instance.full_clean()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_serializer_errors(exc)) from None
        return attrs

    def create(self, validated_data):
        # A concurrent request can save a conflicting record after validation.
        try:
            with transaction.atomic():
                return super().create(validated_data)
        except IntegrityError:
            raise serializers.ValidationError(
                {api_settings.NON_FIELD_ERRORS_KEY: [CONFLICT_MESSAGE]}
            ) from None
