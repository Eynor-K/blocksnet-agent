import json
import geopandas as gpd
import pandas as pd
from shapely.geometry import Point
from blocksnet_agent.data_pipeline.web.runner import TrackAConfig, run_web_enrichment
from scripts.eval_hybrid_spb import _load_track_a


def legacy():
    return dict(
        service_id="u",
        service_type="university",
        canonical_name="Казанский федеральный университет",
        district="Вахитовский",
        status="found",
        capacity=40000,
        metric="actual_headcount",
        scope="object",
        method="source",
        capacity_unit="places",
        candidate=dict(
            value=40000,
            metric="actual_headcount",
            scope="object",
            source_url="https://ru.wikipedia.org/wiki/KFU",
            excerpt="Студенты | 40 000",
            multi_campus_detected=False,
        ),
    )


def test_resume(tmp_path):
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps(legacy()) + "\n")
    layer = gpd.GeoDataFrame(
        [
            dict(
                service_id="u",
                service_type="university",
                name="Казанский федеральный университет",
                address=None,
            )
        ],
        geometry=[Point(0, 0)],
        crs=4326,
    )
    out, report = run_web_enrichment(
        layer,
        "Казань",
        cache_path=tmp_path / "c.db",
        providers=[],
        config=TrackAConfig(checkpoint_path=path, offline_only=True),
    )
    assert pd.isna(out.iloc[0].capacity)
    assert report["found_count"] == 0


def test_hybrid(tmp_path):
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps(legacy()) + "\n")
    rec = _load_track_a(path).get("u", {})
    assert not (rec.get("status") == "found" and rec.get("capacity"))


def test_alloc_preserved(tmp_path):
    path = tmp_path / "alloc.jsonl"
    rec = dict(
        legacy(),
        method="allocation",
        allocated_from_total=40000,
        sibling_campuses=2,
        capacity=15000,
    )
    path.write_text(json.dumps(rec) + "\n")
    assert _load_track_a(path)["u"]["capacity"] == 15000


def test_campus_sum(tmp_path):
    path = tmp_path / "two.jsonl"
    records = [
        dict(
            legacy(),
            service_id=sid,
            scope="organization",
            candidate=dict(legacy()["candidate"], scope="organization"),
        )
        for sid in ["a", "b"]
    ]
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records))
    layer = gpd.GeoDataFrame(
        [
            dict(
                service_id=sid,
                service_type="university",
                name="Казанский федеральный университет",
                address=None,
            )
            for sid in ["a", "b"]
        ],
        geometry=[Point(0, 0), Point(1, 1)],
        crs=4326,
    )
    out, report = run_web_enrichment(
        layer,
        "Казань",
        cache_path=tmp_path / "c.db",
        providers=[],
        config=TrackAConfig(checkpoint_path=path, offline_only=True),
        building_areas={"a": 150000, "b": 250000},
    )
    assert list(out.capacity) == [15000, 25000]
    assert report["found_count"] == 2
    unresolved, _ = run_web_enrichment(
        layer,
        "Казань",
        cache_path=tmp_path / "c.db",
        providers=[],
        config=TrackAConfig(checkpoint_path=path, offline_only=True),
        building_areas={"a": 150000},
    )
    assert unresolved.capacity.isna().all()


def test_college_address_evidence(tmp_path):
    from unittest.mock import patch
    from blocksnet_agent.data_pipeline.documents import register_text

    url = "https://college.example/sveden/common"
    street = "улица Ленина 17"
    name = "Самарский медицинский колледж"
    layer = gpd.GeoDataFrame(
        [
            dict(
                service_id="c",
                service_type="college",
                name=name,
                address=street,
                website=url,
            )
        ],
        geometry=[Point(0, 0)],
        crs=4326,
    )
    for address, expected in [("", "organization"), (street, "object")]:
        doc = register_text(
            url, f"{name}, Самара. {address}\nСтуденты | 750", "fetched", "text/html"
        )
        with patch(
            "blocksnet_agent.data_pipeline.web.runner.fetch_rich_document",
            return_value=doc,
        ):
            out, report = run_web_enrichment(
                layer,
                "Самара",
                providers=[],
                cache_path=tmp_path / "cache.db",
                config=TrackAConfig(
                    offline_only=True, use_wikipedia=False, use_bus_gov=False
                ),
            )
        rec = report["records"][0]
        assert rec["scope"] == expected
        assert rec["candidate"]["value"] == 750
        if address:
            assert out.iloc[0].capacity == 750
        else:
            assert pd.isna(out.iloc[0].capacity)


def test_checkpoint_requires_full_house_number(tmp_path):
    path = tmp_path / "address.jsonl"
    rec = legacy()
    rec["candidate"]["excerpt"] = "улица Ленина 17. Студенты | 40 000"
    path.write_text(json.dumps(rec) + "\n")
    assert _load_track_a(path, {"u": "улИца Ленина 17"})["u"]["capacity"] == 40000
    assert _load_track_a(path, {"u": "улица Ленина 1"})["u"]["capacity"] is None
