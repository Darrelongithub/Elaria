"""The weather is looked up, never made up."""
import pytest

from assistant import weather

DAYS = {"time": [f"2026-12-{d}" for d in range(26, 32)] + ["2027-01-01"], "weather_code": [80, 55, 0, 1, 2, 3, 95],
        "temperature_2m_max": [23.9, 24.3, 24, 24, 25, 26, 25], "temperature_2m_min": [15.7, 16.3, 16, 15, 14.6, 16, 15],
        "precipitation_probability_max": [97, 88, 10, 41, 43, 46, None]}


@pytest.fixture(autouse=True)
def nothing_kept():
    weather._kept.clear()


def service(asked=None, found=True):
    def get(url, **q):
        if asked is not None:
            asked.append(q)
        if "geocoding" in url:
            return {"results": [{"name": q["name"].title(), "latitude": -1.28333, "longitude": 36.81667}]} if found else {}
        return {"daily": DAYS, "current": {"temperature_2m": 16.3, "weather_code": 51}}
    return get


@pytest.mark.parametrize(("said", "want"), [
    ("what's the weather", ("weather", "", "")), ("whats the weather like today", ("weather", "today", "")), ("weather", ("weather", "", "")),
    ("how's the weather in Mombasa tomorrow", ("weather", "tomorrow", "Mombasa")), ("weather tomorrow in new york", ("weather", "tomorrow", "new york")),
    ("will it rain tomorrow", ("rain", "tomorrow", "")), ("is it going to rain on Friday", ("rain", "friday", "")), ("do i need an umbrella today", ("rain", "today", "")),
    ("how hot is it outside", ("weather", "", "")), ("is it raining", ("rain", "", "")), ("what's the forecast for this week", ("weather", "this week", "")),
    ("will it be cold tonight", ("weather", "tonight", "")), ("what's the weather this weekend", ("weather", "this weekend", ""))])
def test_ways_of_asking(said, want):
    got = weather.parse(said)
    assert got and (got["what"], got["when"], got["where"]) == want


@pytest.mark.parametrize("said", ["how hot is it in my laptop", "is it cold war history", "under the weather", "how does weather work", "how hot is my laptop",
                                  "will it work", "it's raining", "i love the rain", "weather the storm", "how cold is space"])
def test_not_the_weather(said):
    assert weather.parse(said) is None


def test_the_answers():
    say = lambda *a: weather.report(*a, get=service())[0]
    assert say("weather", "", "Nairobi") == "Nairobi: 16 degrees and light drizzle now. Today goes up to 24, with a 97 percent chance of rain."
    assert say("rain", "tomorrow", "Nairobi") == "Very likely: 88 percent chance of rain in Nairobi tomorrow."
    assert say("weather", "monday", "Nairobi") == "Nairobi on Monday: clear, 16 to 24 degrees, 10 percent chance of rain."
    assert say("weather", "this week", "Nairobi") == "Nairobi this week: 15 to 26 degrees. Rain is likely on Saturday, Sunday."


def test_only_a_town_is_sent_and_failure_is_said():
    asked = []
    weather.report("weather", "", "", get=service(asked))
    assert set(asked[0]) == {"name", "count", "language"} and asked[1]["latitude"] == -1.28

    weather._kept.clear()

    def down(url, **q):
        raise OSError
    assert weather.report("weather", "", "Nairobi", get=down) == ("I couldn't get the weather just now.", False)
    assert "can't find" in weather.report("weather", "", "Xyzzy", get=service(found=False))[0]


def test_asked_again_it_is_not_fetched_again():
    asked = []
    for _ in range(2):
        weather.report("rain", "tomorrow", "Nairobi", get=service(asked))
    assert len(asked) == 2
