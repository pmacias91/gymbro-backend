from rest_framework.permissions import DjangoModelPermissions


class AdminModelPermissions(DjangoModelPermissions):
    """Require active staff and Django model permissions for API writes."""

    def has_permission(self, request, view):
        user = request.user
        if user and user.is_authenticated and not (user.is_active and user.is_staff):
            return False
        return super().has_permission(request, view)
