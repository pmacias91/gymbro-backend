import uuid

from django.utils.text import slugify

from apps.gyms.models import Gym, GymChain, UserGym


def make_gym(**values):
    values.setdefault("name", f"Gym {uuid.uuid4().hex[:8]}")
    values.setdefault("address", "1 Test Street")
    values.setdefault("slug", f"gym-{uuid.uuid4().hex}")
    return Gym.objects.create(**values)


def make_chain(**values):
    values.setdefault("slug", slugify(values.get("name", "chain")))
    return GymChain.objects.create(**values)


def make_user_gym(**values):
    values.setdefault("access_type", "MEMBERSHIP")
    return UserGym.objects.create(**values)
