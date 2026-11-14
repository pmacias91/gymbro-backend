from django.db import models


class EmailChallengePurposeChoices(models.TextChoices):
    REGISTER = "REGISTER", "Registration"
    RESET = "RESET", "Password reset"


class GenderChoices(models.TextChoices):
    WOMAN = "WOMAN", "Woman"
    MAN = "MAN", "Man"
    NON_BINARY = "NON_BINARY", "Non-binary"
    OTHER = "OTHER", "Another identity"
    PREFER_NOT_TO_SAY = "PREFER_NOT_TO_SAY", "Prefer not to say"


class ExperienceLevelChoices(models.TextChoices):
    BEGINNER = "BEGINNER", "Beginner"
    REGULAR = "REGULAR", "Regular"
    EXPERIENCED = "EXPERIENCED", "Experienced"


class TransportChoices(models.TextChoices):
    COOKIE = "COOKIE", "Cookie"
    BEARER = "BEARER", "Bearer"


class ClientTypeChoices(models.TextChoices):
    WEB = "WEB", "Web"
    ANDROID = "ANDROID", "Android"
    IOS = "IOS", "iOS"
    UNKNOWN = "UNKNOWN", "Unknown"


NATIVE_CLIENT_TYPE_CHOICES = (
    ClientTypeChoices.ANDROID,
    ClientTypeChoices.IOS,
    ClientTypeChoices.UNKNOWN,
)


class DeviceTypeChoices(models.TextChoices):
    DESKTOP = "DESKTOP", "Desktop"
    MOBILE = "MOBILE", "Mobile"
    TABLET = "TABLET", "Tablet"
    UNKNOWN = "UNKNOWN", "Unknown"


class RevocationReasonChoices(models.TextChoices):
    LOGOUT = "LOGOUT", "Logout"
    REPLACED = "REPLACED", "Replaced"
    REMOTE = "REMOTE", "Remote"
    OTHER_SESSIONS = "OTHER_SESSIONS", "Other Sessions"
    REFRESH_REUSE = "REFRESH_REUSE", "Refresh Reuse"
    ADMIN = "ADMIN", "Admin"
    PASSWORD_RESET = "PASSWORD_RESET", "Password Reset"
