"""tests/test_serp.py: which search service is asked, when it stops, and that the answers look the same. No network."""
import pytest
import requests

from raptor import serp


class R:
    def __init__(self, body=None, code=200):
        self.body, self.status_code, self.headers = body, code, {}

    def json(self):
        if self.body is None:
            raise ValueError("not json")
        return self.body


class Web:
    """Stands in for requests: SerpAPI per key, Bright Data, and its count of free searches."""

    def __init__(self):
        self.serp, self.free, self.bright, self.asked = {}, R({"is_enabled": True, "included_credits": 5000, "used_credits": 0, "left_credits": 5000}), None, []

    def get(self, url, params=None, headers=None, timeout=None):
        if url == serp.BRIGHT_CREDITS_URL:
            self.asked.append("credits")
            return self.free
        assert url == serp.SERPAPI_URL
        self.asked.append(params["api_key"])
        r = self.serp.get(params["api_key"], R({"organic_results": [{"title": params["api_key"]}]}))
        if isinstance(r, Exception):
            raise r
        return r

    def post(self, url, json=None, headers=None, timeout=None):
        assert url == serp.BRIGHT_URL and headers == {"Authorization": "Bearer bk"} and json["zone"] == "z" and json["format"] == "raw"
        self.asked.append(json["url"])
        self.sent = json
        r = self.bright(json["url"]) if callable(self.bright) else self.bright
        if isinstance(r, Exception):
            raise r
        return r


OUT = R({"error": "Your account has run out of searches."}, 429)
Q = {"engine": "google", "q": "x"}


@pytest.fixture
def web(monkeypatch):
    w = Web()
    monkeypatch.setattr(serp.requests, "get", w.get)
    monkeypatch.setattr(serp.requests, "post", w.post)
    for n in ("SERPAPI_KEY", "SERPAPI_KEYS", "BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE"):
        monkeypatch.delenv(n, raising=False)
    serp._rest.clear()
    monkeypatch.setattr(serp.time, "sleep", lambda s: w.asked.append("waited"))
    serp._credits.update(left=None, at=0.0, since=0)
    return w


@pytest.fixture
def bright(web, monkeypatch):
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "bk")
    monkeypatch.setenv("BRIGHTDATA_ZONE", "z")
    return web


def test_the_next_account_answers_when_one_has_run_out_and_the_empty_one_is_left_alone(web, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "a")
    monkeypatch.setenv("SERPAPI_KEYS", " b, c ,a,,")
    assert serp.serpapi_keys() == ["a", "b", "c"]
    web.serp["a"] = OUT
    assert serp.search(Q)["organic_results"][0]["title"] == "b"
    serp.search(Q)
    assert web.asked == ["a", "b", "b"]                                  # "a" is not asked again every time
    monkeypatch.setattr(serp.time, "monotonic", lambda t=serp.time.monotonic() + serp.REST_EMPTY + 5: t)
    web.serp["a"] = R({"organic_results": [{"title": "a"}]})
    assert serp.search(Q)["organic_results"][0]["title"] == "a"          # its searches came back


def test_all_accounts_empty_says_so_and_a_key_going_too_fast_rests_shortly(web, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEYS", "a,b")
    web.serp.update(a=OUT, b=R({"error": "hourly limit"}, 429))
    with pytest.raises(serp.SerpError) as e:
        serp.search(Q)
    assert e.value.kind == "used_up" and "429" in str(e.value)
    now = serp.time.monotonic()
    assert serp._rest["b"] - now <= serp.REST_BUSY < serp._rest["a"] - now


def test_a_service_that_is_down_does_not_burn_through_the_keys(web, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEYS", "a,b")
    web.serp["a"] = requests.ConnectionError("down secret-a")
    with pytest.raises(serp.SerpError) as e:
        serp.search(Q)
    assert e.value.kind == "failed" and web.asked == ["a"] and "secret" not in str(e.value)


def test_nothing_set_up(web):
    with pytest.raises(serp.SerpError) as e:
        serp.search(Q)
    assert e.value.kind == "not_set" and web.asked == []


def test_bright_data_comes_first_and_its_answer_looks_like_serpapis(bright, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "a")

    def page(url):
        second = "start=10" in url
        return R({"general": {}, "organic": [{"link": "https://%s.com/" % n, "title": n, "description": "about " + n, "global_rank": 9} for n in (("c", "a") if second else ("a", "b"))],
                  "top_ads": [] if second else [{"title": "Ad", "link": "https://ad.com/x", "display_link": "ad.com", "description": "buy"}],
                  "snack_pack": [{"name": "Clinic", "link": "https://clinic.in", "rating": "4.7", "reviews_cnt": "1,231", "phone": "020 1"}, {"name": "Paid", "sponsored": True}]})
    bright.bright = page
    out = serp.search({"engine": "google", "q": "spa & yoga", "location": "Pune, Maharashtra, India", "gl": "in", "num": 20})
    assert [(r["position"], r["link"], r["snippet"]) for r in out["organic_results"]] == [(1, "https://a.com/", "about a"), (2, "https://b.com/", "about b"), (3, "https://c.com/", "about c")]
    assert out["ads"] == [{"position": 1, "title": "Ad", "link": "https://ad.com/x", "displayed_link": "ad.com", "description": "buy"}]
    assert out["local_results"]["places"] == [{"position": 1, "title": "Clinic", "website": "https://clinic.in", "phone": "020 1", "rating": 4.7, "reviews": 1231}]
    assert bright.asked[0] == "credits" and "a" not in bright.asked and len(bright.asked) == 3
    assert "q=spa+%26+yoga" in bright.asked[1] and "uule=Pune%2CMaharashtra%2CIndia" in bright.asked[1] and "gl=in" in bright.asked[1]
    from raptor.audit import search as audit                             # the audit reads it as it reads SerpAPI's
    info = audit.analyse(out, "b.com", "B")
    assert info["position"] == 2 and info["advertisers"] == ["ad.com"] and info["map_pack"][0]["rating"] == 4.7


def test_maps_and_news_from_bright_data(bright):
    bright.bright = lambda url: R({"organic": [{"title": "Oxford Golf", "address": "Pune", "phone": "+91 20", "link": "https://www.google.com/maps/place/x", "site": "https://oxford.in", "category": "Golf club",
                                                "rating": 4.5, "reviews_cnt": 3262}, {"title": "No site", "link": "https://maps.google.com/?cid=1"}]}) if "/maps/search/" in url else \
        R({"news": [{"title": "T", "link": "https://n.in/1", "source": "Paper", "date": "1 day ago"}]})
    places = serp.search({"engine": "google_maps", "type": "search", "q": "golf club/Pune"})["local_results"]
    assert places[0] == {"position": 1, "title": "Oxford Golf", "website": "https://oxford.in", "phone": "+91 20", "address": "Pune", "type": "Golf club", "rating": 4.5, "reviews": 3262}
    assert "website" not in places[1] and "golf%20club%2FPune" in bright.asked[1]
    news = serp.search({"engine": "google_news", "q": '"Acme"'})["news_results"][0]
    assert news["title"] == "T" and news["source"] == {"name": "Paper"} and "tbm=nws" in bright.asked[-1]


@pytest.mark.parametrize("free", [R({"is_enabled": True, "left_credits": serp.RESERVE}), R({"is_enabled": False, "left_credits": 0}), R({}, 403), R(None), R([1])])
def test_bright_data_is_never_asked_when_the_next_search_might_cost_money(bright, monkeypatch, free):
    monkeypatch.setenv("SERPAPI_KEY", "a")
    bright.free = free
    assert serp.search(Q)["organic_results"][0]["title"] == "a"
    assert bright.asked == ["credits", "a"]


def test_it_stops_at_the_reserve_while_counting_by_itself(bright, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "a")
    bright.free, bright.bright = R({"is_enabled": True, "left_credits": serp.RESERVE + 3}), R({"organic": []})
    for _ in range(5):
        serp.search(Q)
    assert len([x for x in bright.asked if x.startswith("https")]) == 3 and bright.asked.count("a") == 2


def test_only_bright_data_set_up_and_used_up(bright):
    bright.free = R({"is_enabled": True, "left_credits": 0})
    with pytest.raises(serp.SerpError) as e:
        serp.search(Q)
    assert e.value.kind == "used_up"


@pytest.mark.parametrize("answer", [requests.Timeout("t"), R(None), R({"error": "bad zone"}, 400), R({"unexpected": 1}), R([])])
def test_serpapi_answers_when_bright_data_cannot(bright, monkeypatch, answer):
    monkeypatch.setenv("SERPAPI_KEY", "a")
    bright.bright = answer
    assert serp.search(Q)["organic_results"][0]["title"] == "a"


def test_keys_are_never_logged(bright, monkeypatch, caplog):
    monkeypatch.setenv("SERPAPI_KEYS", "serp-secret-1,serp-secret-2")
    bright.bright, bright.serp["serp-secret-1"] = requests.ConnectionError("url with serp-secret-1"), OUT
    serp.search(Q)
    assert "secret" not in caplog.text


# ---- what the first real searches (2027-01-02) showed ----

def test_a_position_is_never_read_from_bright_data(bright, monkeypatch):
    from raptor.audit import search as audit
    with pytest.raises(serp.SerpError):
        serp.search(Q, steady=True)
    monkeypatch.setenv("SERPAPI_KEY", "a")
    bright.bright = R({"organic": [{"name": "Acme", "title": "Acme", "link": "https://acme.com"}]})
    audit.run({"site": {"registrable": "acme.com"}, "company": "Acme", "city": "Pune, India", "keywords": ["robots"]})
    assert bright.asked.count("a") == 2 and all("/maps/" in u or "tbm=nws" in u for u in bright.asked if u.startswith("http"))


def test_googles_hidden_links_give_the_website_and_never_google(bright):
    hidden = "https://www.google.com/goto?url=CAES"
    bright.bright = R({"organic": [{"title": "A", "link": hidden + "1", "display_link": "https://www.justdial.com \u203a ... \u203a Gifts"}, {"title": "B", "link": "/goto?url=2", "display_link": "keralaayurveda.com"},
                                   {"title": "C", "link": hidden + "3", "display_link": "1.2L+ followers"}, {"title": "D", "link": hidden + "4"}, {"title": "E", "link": "https://real.in/page"}],
                       "snack_pack": [{"name": "P", "site": hidden, "rating": 4.8, "reviews_cnt": 14000}]})
    out = serp.search(Q)
    assert [r["link"] for r in out["organic_results"]] == ["https://www.justdial.com/", "https://keralaayurveda.com/", "https://real.in/page"]
    assert out["local_results"]["places"] == [{"position": 1, "title": "P", "rating": 4.8}]                # no Google link as a website, no rounded review count


def test_profile_searches_ask_for_the_full_addresses(bright):
    bright.bright = R({"organic": []})
    serp.search({"q": "site:linkedin.com/in HR Pune"})
    assert bright.sent["headers"] == {"x-unblock-resolve-links": "all"}
    serp.search({"q": "hr companies Pune", "location": "Pune, India"})
    assert "headers" not in bright.sent and "gl=in" in bright.asked[-1]


def test_a_refusal_for_now_is_asked_once_more_only_when_nobody_else_can_answer(bright, monkeypatch):
    answers = [R(None), R({"organic": [{"title": "T", "link": "https://t.in"}]})]
    bright.bright = lambda url: answers.pop(0)
    assert serp.search(Q)["organic_results"][0]["title"] == "T" and "waited" in bright.asked
    monkeypatch.setenv("SERPAPI_KEY", "a")
    bright.asked.clear()
    bright.bright = R(None)
    assert serp.search(Q)["organic_results"][0]["title"] == "a" and "waited" not in bright.asked


def test_one_matching_place_is_found_through_the_list_of_local_businesses(bright):
    bright.bright = lambda url: R({"general": {}}) if "/maps/" in url else R({"organic": [{"name": "Swastik", "rating": 4.6, "reviews_cnt": 148, "type": [{"title": "Wellness center"}]}]})
    assert serp.search({"engine": "google_maps", "q": "Swastik Pune"})["local_results"] == [{"position": 1, "title": "Swastik", "type": "Wellness center", "rating": 4.6, "reviews": 148}]


def test_somebody_waiting_is_not_kept_waiting(bright):
    bright.bright = R(None)
    with pytest.raises(serp.SerpError):
        serp.search({"q": "site:linkedin.com/in x"}, patient=False)
    assert "waited" not in bright.asked and "headers" not in bright.sent


def test_no_answer_is_not_called_used_up_and_maps_gets_more_time(bright, monkeypatch):
    bright.bright = R(None)
    with pytest.raises(serp.SerpError) as e:
        serp.search(Q)
    assert e.value.kind == "failed"
    given, post = [], serp.requests.post
    monkeypatch.setattr(serp.requests, "post", lambda url, timeout=None, **k: given.append(timeout) or post(url, timeout=timeout, **k))
    bright.bright = R({"organic": [{"title": "T"}]})
    serp.search({"engine": "google_maps", "q": "x"}), serp.search({"engine": "google_maps", "q": "x"}, timeout=20, patient=False)
    assert given == [90, 20]


def test_several_keys_may_also_stand_in_the_old_setting(web, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", 'a, "b",')
    web.serp["a"] = OUT
    assert serp.serpapi_keys() == ["a", "b"] and serp.search(Q)["organic_results"][0]["title"] == "b"
