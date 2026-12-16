"""Regression tests for Track A3: extractors and physical Sanity-Check."""
from __future__ import annotations

from datetime import date

from blocksnet_agent.data_pipeline.documents import register_text
from blocksnet_agent.data_pipeline.sanity import check_capacity_sanity
from blocksnet_agent.data_pipeline.web.entity_normalizer import normalize_entity
from blocksnet_agent.data_pipeline.web.extractors import extract_candidates_from_document


def test_sanity_check_catches_real_spb_anomalies():
    # МО № 78 polyclinic recorded attached population (40000) instead of visits/shift.
    res = check_capacity_sanity("polyclinic", 40000, effective_area_m2=3500.0, placement_type="standalone")
    assert res.ok is False
    assert res.reason == "likely_annual_or_attached_population"

    # School 704 (Zvezdnoe): 200 places in a 15,000 m2 building -> area_per_unit too large!
    res_under = check_capacity_sanity("school", 200, effective_area_m2=15000.0, placement_type="standalone")
    assert res_under.ok is False
    assert res_under.reason == "area_per_unit_too_large"

    # Organization total (1650) pasted into a small 3000 m2 kindergarten -> area_per_unit too small!
    res_over = check_capacity_sanity("kindergarten", 750, effective_area_m2=2000.0, placement_type="standalone")
    assert res_over.ok is False
    assert res_over.reason == "area_per_unit_too_small"
    assert res_over.suggested_action == "check_multi_campus_or_unit_error"

    # Normal Soviet school: 825 places in 9500 m2 (~11.5 m2/place) -> OK.
    res_ok = check_capacity_sanity("school", 825, effective_area_m2=9500.0, placement_type="standalone")
    assert res_ok.ok is True
    assert res_ok.ratio_m2_per_unit == 11.52


def test_extractor_distinguishes_design_capacity_and_multi_campus():
    doc = register_text(
        "https://sc704.mosk.gov.spb.ru/sveden/common",
        (
            "Государственное бюджетное общеобразовательное учреждение средняя общеобразовательная школа № 704 "
            "Московского района Санкт-Петербурга. ИНН 7810123456. Отчёт о самообследовании за 2025 год. "
            "Корпус 1 | ул. Звёздная, д. 5 | Проектная мощность здания составляет 825 мест. "
            "Корпус 2 | ул. Звёздная, д. 11 | Проектная мощность здания составляет 825 мест."
        ),
        origin="fetched",
        content_type="text/html",
    )
    ent = normalize_entity("Школа № 704", "school", "Санкт-Петербург", "Московский район", address="ул. Звёздная, д. 5")
    cands = extract_candidates_from_document(doc, ent, as_of=date(2026, 12, 16))
    assert cands
    top = cands[0]
    assert top.metric == "design_capacity"
    assert top.value == 825
    assert top.unit == "places"
    assert top.scope == "object"
    assert top.ownership == "public"
    assert top.organization_id == "inn_7810123456"
    assert top.multi_campus_detected is True


def test_extractor_rejects_wrong_district_and_annual_polyclinic_visits():
    doc_wrong_district = register_text(
        "https://sc10.nev.gov.spb.ru/info",
        "ГБОУ СОШ № 10 Невского района Санкт-Петербурга. Проектная мощность 600 мест.",
        origin="fetched",
        content_type="text/html",
    )
    ent_frunz = normalize_entity("Школа № 10", "school", "Санкт-Петербург", "Фрунзенский район")
    assert extract_candidates_from_document(doc_wrong_district, ent_frunz) == []

    doc_pol = register_text(
        "https://gp37.centr.gov.spb.ru/about",
        (
            "СПб ГБУЗ Городская поликлиника № 37 Центрального района Санкт-Петербурга. "
            "Обслуживаемое население составляет 60000 человек, 120000 посещений в год. "
            "Плановая мощность поликлиники — 450 посещений в смену."
        ),
        origin="fetched",
        content_type="text/html",
    )
    ent_pol = normalize_entity("Городская поликлиника № 37", "polyclinic", "Санкт-Петербург", "Центральный район")
    cands = extract_candidates_from_document(doc_pol, ent_pol)
    assert len(cands) >= 1
    assert cands[0].value == 450
    assert cands[0].unit == "visits_per_shift"
    assert cands[0].ownership == "public"


def test_extractor_rejects_ranges_and_supports_indirect_kindergarten_groups():
    doc_range = register_text(
        "https://gdou21.kalin.gov.spb.ru/about",
        (
            "ГБДОУ Детский сад № 21 Калининского района Санкт-Петербурга. "
            "Вместимость около 200 мест. В учреждении функционирует 12 возрастных групп."
        ),
        origin="fetched",
        content_type="text/html",
    )
    ent = normalize_entity("Детский сад № 21", "kindergarten", "Санкт-Петербург", "Калининский район")
    cands = extract_candidates_from_document(doc_range, ent)
    # "около 200" rejected as exact source -> falls back to indirect formula!
    assert len(cands) == 1
    assert cands[0].method == "formula_estimate"
    assert cands[0].formula == "kindergarten_groups"
    assert cands[0].inputs == {"groups": 12}


def test_extractor_rf_universal_cities_and_no_spb_leakage():
    # An SPb document MUST be rejected when searching for an institution in Самара!
    doc_spb = register_text(
        "https://sc42.spb.ru/sveden/education",
        "ГБОУ СОШ № 42 Санкт-Петербурга. Проектная мощность здания 825 мест.",
        origin="fetched",
        content_type="text/html",
    )
    ent_samara = normalize_entity("Школа № 42", "school", "Самара", "Октябрьский район")
    assert extract_candidates_from_document(doc_spb, ent_samara) == []

    # Real /sveden/education table in Самара WITHOUT district mentioned -> allowed because city + number match!
    doc_samara = register_text(
        "https://school42.samara.edu.ru/sveden/education",
        "МБОУ Школа № 42 г.о. Самара. ИНН 6316012345.\nЧисленность обучающихся | 850\nКоличество классов | 33",
        origin="fetched",
        content_type="text/html",
    )
    cands_samara = extract_candidates_from_document(doc_samara, ent_samara)
    assert cands_samara
    assert cands_samara[0].metric == "actual_headcount"
    assert cands_samara[0].value == 850
    assert cands_samara[0].ownership == "public"
    assert "Численность обучающихся | 850" in cands_samara[0].excerpt

    # Казань kindergarten with "количество детей ... составляет N" and table row "Количество групп | 14".
    doc_kazan = register_text(
        "https://ds15.edu.tatar.ru/sveden/common",
        "МАДОУ Детский сад № 15 г. Казани. Проектная наполняемость: 260 мест. Количество детей в саду составляет 245.",
        origin="fetched",
        content_type="text/html",
    )
    ent_kazan = normalize_entity("Детский сад № 15", "kindergarten", "Казань", "Вахитовский район")
    cands_kazan = extract_candidates_from_document(doc_kazan, ent_kazan)
    assert cands_kazan
    assert cands_kazan[0].metric == "design_capacity"
    assert cands_kazan[0].value == 260
    assert cands_kazan[0].ownership == "public"


def test_extractor_table_classes_hospital_polyclinic_and_university():
    # School total classes table fallback (when no direct capacity/headcount is present).
    doc_classes = register_text(
        "https://sc18.ekb.edu.ru/sveden/education",
        "МАОУ СОШ № 18 г. Екатеринбурга. Количество классов | 33.",
        origin="fetched",
        content_type="text/html",
    )
    ent_ekb = normalize_entity("Школа № 18", "school", "Екатеринбург", "Кировский район")
    cands_cls = extract_candidates_from_document(doc_classes, ent_ekb)
    assert len(cands_cls) == 1
    assert cands_cls[0].method == "formula_estimate"
    assert cands_cls[0].formula == "school_total_classes"
    assert cands_cls[0].inputs == {"total_classes": 33}

    # Polyclinic in Казань with расчётная мощность п/см and rejecting range/annual visits.
    doc_pol = register_text(
        "https://gp10.kazan.tatarstan.ru/o-poliklinike",
        "ГАУЗ Городская поликлиника № 10 г. Казани. Прикрепленное население 52000 человек. "
        "Расчётная мощность поликлиники составляет 540 п/см.",
        origin="fetched",
        content_type="text/html",
    )
    ent_pol = normalize_entity("Поликлиника № 10", "polyclinic", "Казань", "Приволжский район")
    cands_pol = extract_candidates_from_document(doc_pol, ent_pol)
    assert cands_pol
    assert cands_pol[0].value == 540
    assert cands_pol[0].unit == "visits_per_shift"

    # Hospital in Самара with коечный фонд.
    doc_hosp = register_text(
        "https://gkb1.samara.med.ru/about",
        "ГБУЗ СО Самарская городская больница № 1 им. Н.И. Пирогова. Коечный фонд | 680.",
        origin="fetched",
        content_type="text/html",
    )
    ent_hosp = normalize_entity("Городская больница № 1", "hospital", "Самара", "Ленинский район")
    cands_hosp = extract_candidates_from_document(doc_hosp, ent_hosp)
    assert cands_hosp
    assert cands_hosp[0].value == 680
    assert cands_hosp[0].unit == "beds"

    # University in Казань with space-separated thousands in table row.
    doc_uni = register_text(
        "https://kpfu.ru/sveden/education",
        "ФГАОУ ВО Казанский федеральный университет, г. Казань. Численность обучающихся | 12 500.",
        origin="fetched",
        content_type="text/html",
    )
    ent_uni = normalize_entity("Казанский федеральный университет", "university", "Казань", "Вахитовский район")
    cands_uni = extract_candidates_from_document(doc_uni, ent_uni)
    assert cands_uni
    assert cands_uni[0].value == 12500
    assert cands_uni[0].ownership == "public"

    # Strict range rejection for source capacities.
    doc_range = register_text(
        "https://sc42.samara.edu.ru/sveden/common",
        "МБОУ Школа № 42 г.о. Самара. Проектная мощность | 800-850.",
        origin="fetched",
        content_type="text/html",
    )
    ent_samara = normalize_entity("Школа № 42", "school", "Самара", "Октябрьский район")
    assert extract_candidates_from_document(doc_range, ent_samara) == []


def test_sanity_storeys_unknown_widens_corridor():
    # School 443: 538 places in an OSM building with unknown storeys (area underestimated).
    strict = check_capacity_sanity("school", 538, effective_area_m2=1800.0, placement_type="standalone")
    assert strict.ok is False
    relaxed = check_capacity_sanity("school", 538, effective_area_m2=1800.0, placement_type="standalone", storeys_known=False)
    assert relaxed.ok is True
    # True unit errors are still caught.
    assert check_capacity_sanity("polyclinic", 40000, effective_area_m2=3500.0, storeys_known=False).ok is False
    assert check_capacity_sanity("school", 662, effective_area_m2=1200.0, storeys_known=False).ok is False


def test_extractor_polyclinic_hospital_university_table_rows():
    doc = register_text(
        "https://gp5.kazan.tatarstan.ru/about",
        "ГАУЗ Городская поликлиника № 5 г. Казани. Мощность поликлиники рассчитана на 420 посещений. "
        "Мощность 90000 посещений в год.",
        origin="fetched",
        content_type="text/html",
    )
    ent = normalize_entity("Поликлиника № 5", "polyclinic", "Казань", "Советский район")
    cands = extract_candidates_from_document(doc, ent)
    assert cands and cands[0].value == 420
    assert all(c.value != 90000 and c.value != 9000 for c in cands)

    doc_h = register_text(
        "https://ru.wikipedia.org/wiki/GKB_1",
        "Городская клиническая больница № 1, Самара.\nКоек | 917",
        origin="fetched",
        content_type="text/html",
    )
    ent_h = normalize_entity("Городская больница № 1", "hospital", "Самара", "Ленинский район")
    ch = extract_candidates_from_document(doc_h, ent_h)
    assert ch and ch[0].value == 917 and ch[0].unit == "beds"

    doc_u = register_text(
        "https://ru.wikipedia.org/wiki/SamSU",
        "Самарский университет, г. Самара.\nСтуденты | 12 500",
        origin="fetched",
        content_type="text/html",
    )
    ent_u = normalize_entity("Самарский университет", "university", "Самара", "Советский район")
    cu = extract_candidates_from_document(doc_u, ent_u)
    assert cu and cu[0].value == 12500


def test_sanity_organization_level_university_headcount():
    # Whole-university headcount vs one building footprint must not be rejected as too small...
    assert check_capacity_sanity("university", 13951, effective_area_m2=5900.0, organization_level=True).ok is True
    assert check_capacity_sanity("university", 13951, effective_area_m2=5900.0).ok is False
    # ...but absurd numbers are still rejected by absolute bounds.
    assert check_capacity_sanity("college", 27200, effective_area_m2=5900.0, organization_level=True).ok is False


def test_extractor_polyclinic_table_cells_and_variants():
    ent = normalize_entity("Поликлиника № 8", "polyclinic", "Екатеринбург", "Ленинский район")
    doc = register_text(
        "https://gb8.ekb.ru/about",
        "ГАУЗ СО Городская поликлиника № 8 г. Екатеринбурга.\nПлановая мощность | 600\nМощность поликлиники в год | 150000",
        origin="fetched",
        content_type="text/html",
    )
    c = extract_candidates_from_document(doc, ent)
    assert c and c[0].value == 600 and c[0].unit == "visits_per_shift"
    assert all(x.value != 150000 for x in c)
    doc2 = register_text(
        "https://gb8.ekb.ru/o",
        "МАУ Городская поликлиника № 8 г. Екатеринбурга. Мощность 350 посещ./смену. Прикрепленное население 40000 человек.",
        origin="fetched",
        content_type="text/html",
    )
    c2 = extract_candidates_from_document(doc2, ent)
    assert c2 and c2[0].value == 350


def test_extractor_school_teachers_and_rejects_generic_stem_wikipedia_mismatch():
    # /sveden/employees teacher count fallback for school.
    doc_emp = register_text(
        "https://school56.samara.edu.ru/sveden/employees",
        "МБОУ Школа № 56 г.о. Самара.\nПедагогических работников | 45",
        origin="fetched",
        content_type="text/html",
    )
    ent_sch = normalize_entity("Школа № 56", "school", "Самара", "Ленинский район")
    cands = extract_candidates_from_document(doc_emp, ent_sch)
    assert len(cands) == 1
    assert cands[0].method == "formula_estimate"
    assert cands[0].formula == "school_teachers"
    assert cands[0].inputs == {"teachers": 45}

    # Wrong Wikipedia article must NEVER match via generic stems ("государственный", "институт", city).
    doc_wrong_wiki = register_text(
        "https://ru.wikipedia.org/wiki/Военная_академия_материально-технического_обеспечения",
        (
            "Военная академия материально-технического обеспечения имени генерала армии А. В. Хрулёва — "
            "высшее военное учебное заведение в Санкт-Петербурге. Государственный институт.\n"
            "Обучающихся | 1400"
        ),
        origin="fetched",
        content_type="text/html",
    )
    for bad_name, stype in [
        ("РГПУ им. А.И. Герцена", "university"),
        ("Академия русского балета имени А. Я. Вагановой", "university"),
        ("Колледж Водных Ресурсов", "college"),
        ("СЗИУ РАНХиГС", "university"),
    ]:
        ent = normalize_entity(bad_name, stype, "Санкт-Петербург", "Центральный район")
        assert extract_candidates_from_document(doc_wrong_wiki, ent) == []

    # Distinct university (СПбГУТ) must not match Университет ИТМО.
    doc_itmo = register_text(
        "https://ru.wikipedia.org/wiki/Университет_ИТМО",
        "Университет ИТМО — федеральный государственный университет в Санкт-Петербурге.\nСтуденты | 13 951",
        origin="fetched",
        content_type="text/html",
    )
    ent_spbgut = normalize_entity("СПбГУТ ФЦЭУБИ", "university", "Санкт-Петербург", "Центральный район")
    assert extract_candidates_from_document(doc_itmo, ent_spbgut) == []
