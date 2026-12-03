"""Versioned service profiles derived from the supplied 2026 service lists.

Filters identify candidates, not eligibility (ownership/specialization require
additional evidence). Dictionaries are AND clauses; the list is OR.
"""
from dataclasses import asdict, dataclass

REGISTRY_VERSION = 1


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    name_ru: str
    filters: tuple[dict[str, str], ...]
    geometry: str = "Point"
    capacity_requirement: str = "none"
    capacity_unit: str | None = None


def _spec(name, label, filters, geometry="Point", requirement="none", unit=None):
    return ServiceSpec(name, label, tuple(filters), geometry, requirement, unit)


_SERVICES = (
    _spec("bus_station", "Автовокзал", [{"amenity": "bus_station"}]),
    _spec("fuel", "Автозаправочная станция", [{"amenity": "fuel"}]),
    _spec("pharmacy", "Аптека", [{"amenity": "pharmacy"}]),
    _spec("hospital", "Больница", [{"amenity": "hospital"}, {"healthcare": "hospital"}], requirement="required", unit="beds"),
    _spec("subway", "Станция или вход метро", [{"railway": "subway_entrance"}, {"railway": "station", "station": "subway"}]),
    _spec("kindergarten", "Детский сад", [{"amenity": "kindergarten"}], requirement="required", unit="places"),
    _spec("train_station", "Железнодорожная станция", [{"railway": "station"}]),
    _spec("train_building", "Железнодорожный вокзал", [{"building": "train_station"}]),
    _spec("museum", "Музей", [{"tourism": "museum"}]),
    _spec("bus_stop", "Остановка общественного транспорта", [{"highway": "bus_stop"}, {"railway": "tram_stop"}, {"public_transport": "platform"}]),
    _spec("park", "Парк", [{"leisure": "park"}], "Polygon"),
    _spec("parking", "Парковка", [{"amenity": "parking"}], "Polygon", "optional", "parking_spaces"),
    _spec("fire_station", "Пожарная станция", [{"amenity": "fire_station"}]),
    _spec("polyclinic", "Поликлиника", [{"amenity": "clinic"}, {"healthcare": "clinic"}], requirement="required", unit="visits_per_shift"),
    _spec("police", "Полицейский участок", [{"amenity": "police"}]),
    _spec("pier", "Причал", [{"man_made": "pier"}]),
    _spec("post_office", "Почтовое отделение", [{"amenity": "post_office"}]),
    _spec("supermarket", "Продуктовый магазин", [{"shop": "supermarket"}, {"shop": "convenience"}, {"shop": "food"}]),
    _spec("theatre", "Театр", [{"amenity": "theatre"}]),
    _spec("college", "Учреждение СПО", [{"amenity": "college"}], requirement="required", unit="places"),
    _spec("university", "Учреждение ВПО", [{"amenity": "university"}], requirement="required", unit="places"),
    _spec("school", "Школа", [{"amenity": "school"}], requirement="required", unit="places"),
    _spec("religion", "Религиозный объект", [{"amenity": "place_of_worship"}]),
    _spec("emergency", "Станция скорой помощи", [{"emergency": "ambulance_station"}]),
    _spec("circus", "Цирк", [{"amenity": "circus"}, {"amenity": "theatre", "theatre:type": "circus"}]),
    _spec("zoo", "Зоопарк", [{"tourism": "zoo"}], "Polygon"),
    _spec("mfz", "МФЦ", [{"government": "public_service"}]),
    _spec("cafe", "Кафе", [{"amenity": "cafe"}]),
    _spec("restaurant", "Ресторан", [{"amenity": "restaurant"}]),
    _spec("bakery", "Булочная", [{"shop": "bakery"}]),
    _spec("swimming_pool", "Бассейн", [{"leisure": "swimming_pool"}]),
    _spec("sport_centre", "Спортивный центр", [{"leisure": "sports_centre"}]),
    _spec("stadium", "Стадион", [{"leisure": "stadium"}], requirement="required", unit="spectator_seats"),
    _spec("dog_park", "Площадка для выгула собак", [{"leisure": "dog_park"}], "Polygon"),
    _spec("veterinary", "Ветеринарная клиника", [{"amenity": "veterinary"}]),
    _spec("cemetery", "Кладбище", [{"landuse": "cemetery"}], "Polygon"),
    _spec("mall", "Торговый центр", [{"shop": "mall"}]),
)


def service_registry(profile: str = "core") -> dict[str, ServiceSpec]:
    if profile not in ("core", "extended"):
        raise ValueError("profile must be core or extended")
    return {s.name: s for s in _SERVICES[:22 if profile == "core" else 37]}


def registry_payload(profile: str = "core") -> dict:
    return {"registry_version": REGISTRY_VERSION, "profile": profile,
            "classification": "candidates_only", "services": [asdict(s) for s in service_registry(profile).values()]}


def classify(properties: dict, profile: str) -> list[str]:
    declared = properties.get("service_type")
    registry = service_registry(profile)
    if declared:
        return [declared] if declared in registry else []
    matches = []
    for name, spec in registry.items():
        if name == "train_station" and (properties.get("station") == "subway" or properties.get("subway") == "yes"):
            continue
        if any(all(properties.get(k) == v for k, v in clause.items()) for clause in spec.filters):
            matches.append(name)
    return matches
