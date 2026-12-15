"""tests/test_audit_market.py: the Market snapshot of the Company Audit (raptor/audit/market.py). No network: invented search results.

Rules under test: only what appeared in the results is shown, visibility is a plain repeatable number, directories are kept apart from
competitors, a missing rating stays empty, and a failed search leaves the snapshot "not available" instead of inventing a picture."""
from raptor.audit import market, search
from raptor.audit.common import normalize_site


def page(links, ads=(), pack=()):
    return {"organic_results": [{"position": i, "link": l, "title": "Title %d | site" % i} for i, l in enumerate(links, 1)],
            "ads": [{"link": a} for a in ads], "local_results": {"places": list(pack)}}


def rows_for(pages: dict, company="Swastik", site="swastik.com"):
    reg = normalize_site(site)["registrable"]
    out = []
    for q, data in pages.items():
        info = search.analyse(data, reg, company)
        info.update({"query": q, "kind": "keyword", "location": "Pune", "date": "15 Dec 2026"})
        out.append(info)
    return out


def inputs(**kw):
    return {"company": "Swastik", "site": normalize_site("www.swastik.com"), "city": "Pune", "keywords": ["a", "b"], "competitors": [], **kw}


PAGES = {
    "wellness retreat pune": page(["https://atmantan.com/x", "https://www.tripadvisor.in/y", "https://swastik.com/", "https://ananda.com/z"],
                                  ads=["https://booking.com/a", "https://atmantan.com/ad"],
                                  pack=[{"title": "Atmantan Wellness Centre", "website": "https://atmantan.com", "rating": 4.6, "reviews": 900},
                                        {"title": "Swastik Wellbeing", "website": "https://swastik.com", "rating": 4.8, "reviews": 120}]),
    "detox retreat india": page(["https://ananda.com/p", "https://atmantan.com/q", "https://en.wikipedia.org/w"]),
}


def test_visibility_is_a_plain_average_of_position_points():
    m = market.build(inputs(), rows_for(PAGES))
    by = {p["registrable"]: p for p in m["players"]}
    # atmantan: #1 and #2 -> (20 + 19) / (20 * 2) = 97.5 -> 98 ; swastik: #3 and absent -> 18 / 40 = 45
    assert by["atmantan.com"]["visibility"] == 98 and by["atmantan.com"]["found_in"] == 2 and by["atmantan.com"]["best"] == 1
    assert by["swastik.com"]["visibility"] == 45 and by["swastik.com"]["found_in"] == 1 and by["swastik.com"]["is_company"]
    assert m["players"][0]["registrable"] == "atmantan.com"                       # most visible first
    assert m["available"] and m["kind"] == "keywords" and m["searches"] == ["wellness retreat pune", "detox retreat india"]


def test_directories_are_kept_apart_from_competitors():
    m = market.build(inputs(), rows_for(PAGES))
    assert {p["registrable"] for p in m["players"]} <= {"atmantan.com", "swastik.com", "ananda.com"}
    assert {d["registrable"] for d in m["directories"]} >= {"tripadvisor.in", "wikipedia.org"}
    assert all(d["kind"] == "directory" for d in m["directories"])
    assert "booking.com" not in m["ads"]["advertisers"] and "atmantan.com" in m["ads"]["advertisers"]


def test_map_ratings_come_only_from_the_map_pack_and_the_benchmark_compares_the_company():
    m = market.build(inputs(), rows_for(PAGES))
    by = {p["registrable"]: p for p in m["players"]}
    assert by["atmantan.com"]["rating"] == 4.6 and by["atmantan.com"]["reviews"] == 900
    assert by["ananda.com"]["rating"] is None                                      # never in the pack: nothing invented
    b = m["benchmark"]
    assert b["businesses"] == 2 and b["median_rating"] == 4.7 and b["company_rating"] == 4.8 and b["company_reviews"] == 120


def test_gaps_name_the_searches_where_the_company_is_not_on_the_first_page_and_who_leads():
    m = market.build(inputs(), rows_for(PAGES))
    assert m["gaps"] == [{"query": "detox retreat india", "position": None, "leader": "ananda.com"}]


def test_a_company_that_never_appeared_is_still_shown_with_zero_and_no_made_up_rating():
    pages = {"q": page(["https://rival.com/a", "https://other.com/b"])}
    m = market.build(inputs(), rows_for(pages))
    me = next(p for p in m["players"] if p["is_company"])
    assert me["visibility"] == 0 and me["found_in"] == 0 and me["best"] is None and me["rating"] is None
    review_check = {"id": "google_reviews", "evidence": {"rating": 4.2, "reviews": 33}}
    m2 = market.build(inputs(), rows_for(pages), review_check)                    # but a matched Google listing may fill its rating in
    assert next(p for p in m2["players"] if p["is_company"])["rating"] == 4.2


def test_no_searches_means_not_available_and_a_brand_only_search_says_it_is_not_a_market_view():
    assert market.build(inputs(), [])["available"] is False
    brand = rows_for({"Swastik": page(["https://swastik.com/"])})
    brand[0]["kind"] = "brand"
    m = market.build(inputs(keywords=[]), brand)
    assert m["available"] and m["kind"] == "brand" and "not yet a market view" in m["note"]


def test_competitors_are_found_for_the_comparison_only_when_fewer_than_three_were_entered():
    m = market.build(inputs(), rows_for(PAGES))
    auto = market.suggest_competitors(m, inputs(), 3)
    assert [s["registrable"] for s in auto] == ["atmantan.com", "ananda.com"] and all(s["auto"] for s in auto)
    entered = [normalize_site("atmantan.com")]
    again = market.suggest_competitors(m, inputs(competitors=entered), 2)
    assert [s["registrable"] for s in again] == ["ananda.com"]                      # the one entered is not added twice
    assert market.suggest_competitors(m, inputs(), 0) == []
    assert market.suggest_competitors({"available": False}, inputs(), 3) == []


def test_the_engine_adds_the_market_and_finds_competitors_itself(monkeypatch):
    from raptor.audit import compare, engine
    seen = {}
    monkeypatch.setattr(compare, "profile", lambda site: {})
    real_build = compare.build

    def spy(inp, mine, rankings, profile_fn=None):
        seen["hosts"] = [c["host"] for c in inp["competitors"]]
        return real_build(inp, mine, rankings, profile_fn)
    monkeypatch.setattr(compare, "build", spy)
    monkeypatch.setattr(search, "run", lambda inp: ([], rows_for(PAGES)))
    for mod in (engine.speed, engine.domain, engine.history):
        monkeypatch.setattr(mod, "run", lambda *a, **k: [])
    monkeypatch.setattr(engine.site_checks, "run", lambda *a, **k: ([], None))
    job = {"inputs": inputs(), "sections": {}, "progress": []}
    results, extras = engine._default_runner(job)
    assert extras["market"]["available"] and extras["market"]["players"][0]["registrable"] == "atmantan.com"
    assert seen["hosts"] == ["atmantan.com", "ananda.com"]
    assert [r["auto"] for r in extras["competitors"]["rows"] if not r["is_company"]] == [True, True]
    report = engine.build_report(job["inputs"], results, extras)
    assert report["market"]["available"] and report["competitors"]["rows"]


def test_without_a_search_key_the_report_says_why_the_market_view_is_missing(monkeypatch):
    from raptor.audit import engine
    from raptor.audit.common import unknown
    why = "Google search is not set up yet: its search key (SERPAPI_KEY) is missing."
    monkeypatch.setattr(search, "run", lambda inp: ([unknown("rank_brand", "visibility", "Search rankings", why)], []))
    for mod in (engine.speed, engine.domain, engine.history):
        monkeypatch.setattr(mod, "run", lambda *a, **k: [])
    monkeypatch.setattr(engine.site_checks, "run", lambda *a, **k: ([], None))
    results, extras = engine._default_runner({"inputs": inputs(), "sections": {}, "progress": []})
    assert extras["market"]["available"] is False and extras["market"]["reason"] == why
    assert "competitors" not in extras                                              # nothing entered and nothing found: no comparison
    assert engine.build_report(inputs(), results, extras)["market"]["reason"] == why


def test_names_are_the_businesss_own_name_not_a_slogan_or_broken_text():
    pages = {"q": {"organic_results": [
        {"position": 1, "link": "https://atmantan.com/", "title": "Atmantan: Luxury Wellness Retreat"},
        {"position": 2, "link": "https://atmabodhwellness.com/", "title": "Personalised Wellness Program in Pune"},
        {"position": 3, "link": "https://dehamnaturecure.com/", "title": "Deham \ufffd Naturecure"},
        {"position": 4, "link": "https://fazlaninaturesnest.com/", "title": "Fazlani Nature's Nest | Resort"}], "ads": [], "local_results": {"places": []}}}
    m = market.build(inputs(), rows_for(pages))
    names = {p["registrable"]: p["name"] for p in m["players"]}
    assert names == {"atmantan.com": "Atmantan", "atmabodhwellness.com": "atmabodhwellness.com", "dehamnaturecure.com": "dehamnaturecure.com",
                     "fazlaninaturesnest.com": "Fazlani Nature's Nest", "swastik.com": "Swastik"}


def test_a_map_listing_with_no_website_is_matched_by_its_name_and_gives_its_rating():
    pages = {"q": {"organic_results": [{"position": 1, "link": "https://atmantan.com/", "title": "x"}, {"position": 2, "link": "https://rival.com/", "title": "y"}],
                   "ads": [], "local_results": {"places": [{"title": "Atmantan Wellness Centre", "rating": 4.7, "reviews": 4633}, {"title": "Some Other Place", "rating": 3.9, "reviews": 12}]}}}
    m = market.build(inputs(), rows_for(pages))
    by = {p["registrable"]: p for p in m["players"]}
    assert by["atmantan.com"]["rating"] == 4.7 and by["atmantan.com"]["reviews"] == 4633 and by["atmantan.com"]["name"] == "Atmantan Wellness Centre"
    assert by["rival.com"]["rating"] is None                                         # not matched: nothing invented
    assert m["benchmark"]["businesses"] == 2                                          # the benchmark still counts every rated listing


def test_a_long_google_business_name_loses_its_tagline():
    pages = {"q": {"organic_results": [{"position": 1, "link": "https://atmabodhwellness.com/", "title": "x"}], "ads": [],
                   "local_results": {"places": [{"title": "Atmabodh Wellness Center | Accredited by NABH | Patanjali Wellness", "rating": 4.7, "reviews": 1597}]}}}
    m = market.build(inputs(), rows_for(pages))
    assert next(p for p in m["players"] if p["registrable"] == "atmabodhwellness.com")["name"] == "Atmabodh Wellness Center"
