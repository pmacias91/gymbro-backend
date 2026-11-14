from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

from .models import Gym, GymMembership


def join_gym(*, user, gym: Gym, access_type: str = "") -> GymMembership:
    """Create the membership once per user and gym, also under concurrent requests."""
    try:
        with transaction.atomic():
            return GymMembership.objects.create(user=user, gym=gym, access_type=access_type)
    except IntegrityError:
        raise ValidationError({"gym_id": ["You already joined this gym."]}) from None


def update_gym_membership(*, membership: GymMembership, changes: dict) -> GymMembership:
    """Save membership changes without overwriting fields changed by other requests."""
    for field, value in changes.items():
        setattr(membership, field, value)
    if changes:
        # auto_now fields are only refreshed when listed in update_fields.
        membership.save(update_fields=[*changes, "updated_at"])
    return membership


def replace_gym_memberships(*, user, entries: list[dict]) -> list[GymMembership]:
    """Atomically replace saved gyms, preserving unchanged memberships and omitted access types."""
    with transaction.atomic():
        saved = {m.gym_id: m for m in GymMembership.objects.filter(user=user)}
        listed_ids = {entry["gym"].pk for entry in entries}
        removed = [m.pk for gym_id, m in saved.items() if gym_id not in listed_ids]
        if removed:
            GymMembership.objects.filter(pk__in=removed).delete()
        added = []
        for entry in entries:
            membership = saved.get(entry["gym"].pk)
            if membership is None:
                added.append(
                    GymMembership(
                        user=user, gym=entry["gym"], access_type=entry.get("access_type", "")
                    )
                )
            elif "access_type" in entry and entry["access_type"] != membership.access_type:
                update_gym_membership(
                    membership=membership, changes={"access_type": entry["access_type"]}
                )
        if added:
            GymMembership.objects.bulk_create(added)
    return list(GymMembership.objects.filter(user=user).select_related("gym"))
