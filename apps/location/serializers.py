from rest_framework import serializers

from .models import City, Country


class CountrySerializer(serializers.ModelSerializer):
    class Meta:
        model = Country
        fields = ("id", "name", "iso_code")


class CitySerializer(serializers.ModelSerializer):
    class Meta:
        model = City
        fields = ("id", "country", "name", "region", "province", "external_code")


class CityFilterSerializer(serializers.Serializer):
    country_id = serializers.UUIDField(required=False, help_text="Only cities in this country.")
