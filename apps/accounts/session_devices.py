"""Descriptive session metadata, never proof of device identity."""

from datetime import timedelta
from ipaddress import ip_address, ip_network

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from ua_parser import parse

from .choices import ClientTypeChoices, DeviceTypeChoices
from .models import AuthSession

ACTIVITY_INTERVAL = timedelta(minutes=5)


def client_ip(request):
    try:
        peer = ip_address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return None
    trusted = [ip_network(value) for value in settings.AUTH_TRUSTED_PROXY_CIDRS]

    def is_trusted(address):
        return any(address in network for network in trusted)

    if is_trusted(peer):
        # Trust forwarded IPs only up to the first untrusted hop.
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if not forwarded.strip():
            return str(peer)
        for value in reversed(forwarded.split(",")):
            if not is_trusted(peer):
                break
            try:
                peer = ip_address(value.strip())
            except ValueError:
                return None
    return str(peer)


def device_metadata(request, *, client_type=ClientTypeChoices.UNKNOWN, device=None):
    user_agent = request.META.get("HTTP_USER_AGENT", "")[:512]
    parsed = parse(user_agent)
    os_name = parsed.os.family if parsed.os else ""
    browser = parsed.user_agent.family if parsed.user_agent else ""
    # Classification is deliberately conservative; unknown clients remain unknown.
    ua = user_agent.lower()
    if "ipad" in ua or "tablet" in ua or (os_name == "Android" and "mobile" not in ua):
        device_type = DeviceTypeChoices.TABLET
    elif os_name in {"Android", "iOS"} or "mobile" in ua:
        device_type = DeviceTypeChoices.MOBILE
    elif os_name in {"Windows", "Mac OS X", "Linux", "Ubuntu", "Chrome OS"}:
        device_type = DeviceTypeChoices.DESKTOP
    else:
        device_type = DeviceTypeChoices.UNKNOWN

    def version(parts):
        return ".".join(str(part) for part in parts if part is not None)[:100]

    address = client_ip(request)
    metadata = {
        "user_agent": user_agent,
        "device_type": device_type,
        "browser": browser[:100],
        "os": os_name[:100],
        "browser_version": version(
            (parsed.user_agent.major, parsed.user_agent.minor, parsed.user_agent.patch)
        )
        if parsed.user_agent
        else "",
        "os_version": version((parsed.os.major, parsed.os.minor, parsed.os.patch))
        if parsed.os
        else "",
        "created_ip": address,
        "last_ip": address,
        "last_seen_at": timezone.now(),
    }
    if client_type in {ClientTypeChoices.ANDROID, ClientTypeChoices.IOS}:
        metadata["os"] = "Android" if client_type == ClientTypeChoices.ANDROID else "iOS"
        metadata["device_type"] = DeviceTypeChoices.MOBILE
    if device and client_type != ClientTypeChoices.WEB:
        # Only serializer-validated, allowlisted descriptive fields. Never security claims.
        metadata.update(device)
    return metadata


def touch_auth_session(session, request, *, force=False):
    """At most one activity write per interval, including concurrent requests."""
    now = timezone.now()
    cutoff = now - ACTIVITY_INTERVAL
    if not force and session.last_seen_at is not None and session.last_seen_at > cutoff:
        return
    address = client_ip(request)
    sessions = AuthSession.objects.filter(
        pk=session.pk, revoked_at__isnull=True, expires_at__gt=now
    )
    if not force:
        sessions = sessions.filter(Q(last_seen_at__isnull=True) | Q(last_seen_at__lte=cutoff))
    updated = sessions.update(last_seen_at=now, last_ip=address)
    if updated:
        session.last_seen_at = now
        session.last_ip = address
