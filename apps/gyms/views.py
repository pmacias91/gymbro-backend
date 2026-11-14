from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema, extend_schema_view
from rest_framework import generics, status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from common.openapi import error_responses
from common.permissions import AdminModelPermissions
from common.views import CatalogueListCreateView

from . import csv_import
from .models import Gym, GymChain, GymMembership
from .serializers import (
    GymChainSerializer,
    GymFilterSerializer,
    GymImportAppliedSerializer,
    GymImportPreviewSerializer,
    GymImportSerializer,
    GymMembershipReplaceSerializer,
    GymMembershipSerializer,
    GymMembershipUpdateSerializer,
    GymSerializer,
    api_errors,
)
from .services import replace_gym_memberships


@extend_schema_view(
    post=extend_schema(
        summary="Add a gym chain",
        description=("Requires active staff with `gyms.add_gymchain`."),
        responses={201: GymChainSerializer, **error_responses(400, 401, 403)},
    ),
)
class GymChainListView(CatalogueListCreateView):
    queryset = GymChain.objects.all()
    serializer_class = GymChainSerializer


@extend_schema_view(
    get=extend_schema(
        description="Filters combine with each other and with `search` (name or address).",
        parameters=[GymFilterSerializer],
        responses={200: GymSerializer(many=True), **error_responses(400)},
    ),
    post=extend_schema(
        summary="Add a gym",
        description=("Requires active staff with `gyms.add_gym`."),
        responses={201: GymSerializer, **error_responses(400, 401, 403)},
    ),
)
class GymListView(CatalogueListCreateView):
    queryset = Gym.objects.filter(is_active=True, city__country__is_active=True)
    serializer_class = GymSerializer
    search_fields = ["name", "address"]

    def get_queryset(self):
        params = GymFilterSerializer(data=self.request.query_params)
        params.is_valid(raise_exception=True)
        queryset = super().get_queryset()
        if "city_id" in params.validated_data:
            queryset = queryset.filter(city_id=params.validated_data["city_id"])
        if "country_id" in params.validated_data:
            queryset = queryset.filter(city__country_id=params.validated_data["country_id"])
        if "chain_id" in params.validated_data:
            queryset = queryset.filter(chain_id=params.validated_data["chain_id"])
        if params.validated_data["independent"] is not None:
            queryset = queryset.filter(chain__isnull=params.validated_data["independent"])
        return queryset


@extend_schema_view(
    get=extend_schema(
        summary="List my saved gyms",
        responses={200: GymMembershipSerializer(many=True), **error_responses(401)},
    ),
    post=extend_schema(
        summary="Save a gym",
        responses={201: GymMembershipSerializer, **error_responses(400, 401)},
    ),
    put=extend_schema(
        summary="Replace my saved gyms",
        description=(
            "Replace saved gyms atomically; an empty list clears them. "
            "Omitted `access_type` preserves the saved value (blank for new gyms)."
        ),
        request=GymMembershipReplaceSerializer,
        responses={200: GymMembershipSerializer(many=True), **error_responses(400, 401)},
    ),
)
class GymMembershipListView(generics.ListCreateAPIView):
    """Gyms of the authenticated user: list them, join another gym or replace the list."""

    serializer_class = GymMembershipSerializer

    def get_queryset(self):
        return GymMembership.objects.filter(user=self.request.user).select_related(
            "gym", "gym__city"
        )

    def put(self, request):
        params = GymMembershipReplaceSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        params.is_valid(raise_exception=True)
        memberships = replace_gym_memberships(
            user=request.user, entries=params.validated_data["gyms"]
        )
        return Response(self.get_serializer(memberships, many=True).data)


@extend_schema_view(
    patch=extend_schema(
        summary="Change the access type of a saved gym",
        responses={200: GymMembershipUpdateSerializer, **error_responses(400, 401, 404)},
    ),
    delete=extend_schema(
        summary="Remove a saved gym", responses={204: None, **error_responses(401, 404)}
    ),
)
class GymMembershipDetailView(generics.UpdateAPIView, generics.DestroyAPIView):
    """Change or remove an owned membership, including for inactive gyms."""

    http_method_names = ["patch", "delete", "options"]
    serializer_class = GymMembershipUpdateSerializer
    lookup_url_kwarg = "membership_id"

    def get_queryset(self):
        return GymMembership.objects.filter(user=self.request.user).select_related("gym")


# Allow multipart overhead above the file-size limit.
GYM_IMPORT_MAX_REQUEST_BYTES = csv_import.MAX_FILE_BYTES + 64 * 1024


class RequestTooLarge(APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = "The request body is too large."
    default_code = "request_too_large"


@extend_schema_view(
    post=extend_schema(
        summary="Import gyms from a CSV, or preview the import",
        description=(
            "Active staff with `gyms.add_gym`. Upload a multipart CSV for one city.\n\n"
            "`dry_run=true` previews; false or omitted imports atomically and returns `applied`. "
            "Existing external codes identify updates; identical rows are skipped. "
            "Any invalid row rejects the whole import.\n\n"
            "Chains match existing names; unknown names produce warnings. "
            "Imports are recorded in the admin import history; previews are not. "
            "See README for CSV rules."
        ),
        request={"multipart/form-data": GymImportSerializer},
        responses={
            200: PolymorphicProxySerializer(
                component_name="GymImportResult",
                serializers=[GymImportPreviewSerializer, GymImportAppliedSerializer],
                resource_type_field_name=None,
            ),
            **error_responses(400, 401, 403, 413, 415),
        },
    ),
)
class GymImportView(generics.GenericAPIView):
    """Import a CSV of gyms into one city, or preview the import without saving."""

    # POST requires gyms.add_gym.
    permission_classes = [AdminModelPermissions]
    queryset = Gym.objects.none()
    parser_classes = [MultiPartParser]
    serializer_class = GymImportSerializer

    def initial(self, request, *args, **kwargs):
        # Reject oversized bodies before authentication can trigger CSRF form parsing.
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > GYM_IMPORT_MAX_REQUEST_BYTES:
            raise RequestTooLarge()
        super().initial(request, *args, **kwargs)

    def post(self, request):
        params = self.get_serializer(data=request.data)
        params.is_valid(raise_exception=True)
        file, city = params.validated_data["file"], params.validated_data["city_id"]
        try:
            if params.validated_data["dry_run"]:
                result = csv_import.validate_gym_csv(file, city=city)
                preview = {
                    "dry_run": True,
                    "city": result.city,
                    "summary": result.summary,
                    "rows": result.rows,
                }
                return Response(GymImportPreviewSerializer(preview).data)
            imported = csv_import.import_gym_csv(
                file, city=city, user=request.user, file_name=file.name or ""
            )
        except DjangoValidationError as exc:
            errors = api_errors(exc.message_dict)
            if "city" in errors:
                errors["city_id"] = errors.pop("city")
            raise ValidationError(errors) from None
        except csv_import.GymCsvRowsInvalid as exc:
            # Return directly to preserve integer line numbers in the error envelope.
            invalid = exc.result.invalid_rows
            noun = "row has" if len(invalid) == 1 else "rows have"
            errors = {
                "file": [f"{len(invalid)} {noun} errors; nothing was saved."],
                "rows": [{"line": row.line, "errors": api_errors(row.errors)} for row in invalid],
            }
            return Response({"errors": errors}, status=status.HTTP_400_BAD_REQUEST)
        return Response(GymImportAppliedSerializer({"applied": imported.applied}).data)
