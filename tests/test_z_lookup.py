"""Quick facts: one search, one answer, no made-up figures."""
import pytest

from assistant import lookup

FOUND = "Bitcoin price today\nhttps://x\nBitcoin is trading at $87,412.55 as of 26 December 2026, down 1.2%."


@pytest.mark.parametrize(("said", "want"), [
    ("look up the price of bitcoin right now", "the price of bitcoin right now"), ("what's the price of bitcoin?", "what's the price of bitcoin"),
    ("what's the latest news", "what's the latest news"), ("who won the arsenal game", "who won the arsenal game"), ("how much is a dollar in shillings", "how much is a dollar in shillings"),
    ("100 dollars in shillings", "100 dollars in shillings"), ("search the web for iphone 18 release date", "iphone 18 release date"),
    ("any news about openai", "any news about openai"), ("did arsenal win yesterday", "did arsenal win yesterday"), ("when is the next f1 race", "when is the next f1 race"),
    ("who is the current president of france", "who is the current president of france")])
def test_what_is_a_quick_fact(said, want):
    assert lookup.wanted(said) == want


@pytest.mark.parametrize("said", [
    "look up flights and write me a report", "look up my cv", "look up lofi on youtube", "what's the latest download", "what's the current time", "who won my heart",
    "did you win", "how are you", "tell me a joke", "what's the volume", "research the best laptops", "find out everything about whales", "what is recursion",
    "give me the latest screenshot", "when is the next bus stop meeting with my boss"])
def test_what_is_not(said):
    assert lookup.wanted(said) is None


@pytest.mark.parametrize(("reply", "bad"), [
    ("Bitcoin is at 87,412.55 dollars.", False), ("About 87,400 dollars.", False), ("Around 87 thousand dollars.", False), ("It's at 91,000 dollars.", True),
    ("Down 1.2 percent.", False), ("Down 15 percent.", True)])
def test_figures_must_come_from_the_results(reply, bad):
    assert lookup.made_up(reply, FOUND, "bitcoin") is bad


async def run(replies, found=FOUND):
    asked = []

    async def web(q):
        if isinstance(found, Exception):
            raise found
        return found, []

    async def think(p):
        asked.append(p)
        return replies.pop(0)
    return await lookup.answer("bitcoin price", "Saturday 26 December 2026", web=web, think=think), asked


async def test_the_answer():
    assert (await run(["It's at 87,412.55 dollars."]))[0] == ("It's at 87,412.55 dollars.", True)
    (said, ok), asked = await run(["It's 91,000.", "It's 87,412.55."])
    assert ok and len(asked) == 2 and "87,412.55" in said
    assert not (await run(["It's 91,000.", "It's 92,000."]))[0][1]
    assert not (await run(["UNSURE"]))[0][1] and not (await run([""]))[0][1]
    assert not (await run([], OSError()))[0][1] and not (await run([], ""))[0][1]


@pytest.mark.parametrize(("said", "want"), [
    ("100 dollars in shillings", (100, "USD", "KES", "shillings")), ("how much is a dollar in kenyan shillings", (1, "USD", "KES", "kenyan shillings")),
    ("convert 2,500 bob to euros", (2500, "KES", "EUR", "euros")), ("fifty euros in shillings?", (50, "EUR", "KES", "shillings")), ("what's the exchange rate for 50 dollars in shillings", (50, "USD", "KES", "shillings")),
    ("what's the exchange rate from dollars to shillings", (1, "USD", "KES", "shillings")), ("5 dollars in dollars", None),
    ("5 pounds in kg", None), ("a dollar in my pocket", None)])
def test_money(said, want):
    assert lookup.change_wanted(said) == want


def test_money_is_worked_out():
    get = lambda url: {"rates": {"KES": 129.5}}
    assert lookup.change(100, "USD", "KES", "shillings", get=get) == ("About 12,950 shillings.", True)
    assert not lookup.change(1, "USD", "XXX", "x", get=get)[1]


async def test_the_year_is_searched_when_it_matters():
    seen = []

    async def web(q):
        seen.append(q)
        return FOUND, []

    async def think(p):
        return "UNSURE"
    for q in ("who won the last f1 championship", "who won the world cup in 2010", "how tall is mount kenya"):
        await lookup.answer(q, "Saturday 26 December 2026", web=web, think=think)
    assert seen == ["who won the last f1 championship 2026", "who won the world cup in 2010", "how tall is mount kenya"]


@pytest.mark.parametrize(("said", "want"), [("what's the price of bitcoin", "bitcoin"), ("look up the price of bitcoin right now", "bitcoin"), ("how much is eth worth", "eth"),
                                            ("bitcoin price", "bitcoin"), ("bitcoin", None), ("what is bitcoin", None), ("explain bitcoin", None)])
def test_coins(said, want):
    assert lookup.coin_wanted(said) == want


def test_a_coins_price_is_read_not_searched():
    assert lookup.coin("bitcoin", get=lambda u: {"data": {"amount": "87412.55"}}) == ("Bitcoin is at 87,413 dollars.", True)


@pytest.mark.parametrize(("said", "want"), [("what's the latest news", ""), ("any news about openai", "openai"), ("what's the news in kenya today", "kenya"), ("headlines", ""), ("can you look up the news for me", ""), ("news for me today", ""),
                                            ("give me the news", ""), ("i have news", None), ("good news", None), ("what's new", None), ("news flash i passed", None)])
def test_asking_for_news(said, want):
    assert lookup.news_wanted(said) == want


def test_headlines_are_said_as_written():
    page = ("<item><title>Rain floods city &amp; roads - The Star</title><source url='x'>The Star</source></item>"
            "<item><title>Short</title></item><item><title>Shilling holds steady against dollar - BBC</title><source url='y'>BBC</source></item>")
    assert lookup.news("", feed=lambda u: page) == ("Rain floods city & roads, from The Star. Shilling holds steady against dollar, from BBC.", True)
    assert not lookup.news("zzz", feed=lambda u: "")[1]


def test_she_is_told_she_can_look_things_up_only_when_she_can():
    from assistant.honesty import limits_note

    assert "see live or current information" in limits_note(frozenset({"files"}))
    able = limits_note(frozenset({"files", "live info"}))
    assert "see live or current information" not in able and "looks up news" in able


@pytest.mark.parametrize(("reply", "asked", "does"), [
    ("You can ask me to look it up, but I can't check the live list.", "who is the tallest man alive", True), ("I can't check that right now.", "is the bridge open", True),
    ("I can't check your calendar.", "what's on my calendar", False), ("He is 41.", "how old is he", False), ("You can ask me to look it up.", "you're funny", False)])
def test_an_offer_to_look_it_up_is_simply_done(reply, asked, does):
    assert lookup.offered(reply, asked) is does


async def test_unsure_is_never_read_out():
    assert (await run(["Unsure"]))[0][0] != "Unsure" and not (await run(["unsure."]))[0][1]


async def test_a_follow_up_is_searched_by_the_answer_before_it():
    seen = []

    async def web(q):
        seen.append(q)
        return FOUND, []

    async def think(p):
        return "UNSURE"
    await lookup.answer("how old is he (who leads atlantis: Ana Reyes.)", "Saturday 26 December 2026", web=web, think=think)
    assert seen == ["how old is he Ana Reyes."]


@pytest.mark.parametrize(("said", "want"), [
    ("How much is $200 in shillings?", (200, "USD", "KES", "shillings")), ("€50 to KES", (50, "EUR", "KES", "kes")), ("KSh 5,000 in dollars", (5000, "KES", "USD", "dollars")),
    ("What's £20 in euros?", (20, "GBP", "EUR", "euros"))])
def test_money_as_the_transcriber_writes_it(said, want):
    assert lookup.change_wanted(said) == want


def test_a_follow_up_ignores_other_years():
    found = "Final 2022\nhttps://a\nMessi scored\n\nFinal 2026\nhttps://b\nRodri scored\n\nFinals\nhttps://c\nA list"
    left = lookup.same_time(found, "who scored (who won: Spain won on 19 July 2026)")
    assert "Messi" not in left and "Rodri" in left and "A list" in left
    assert lookup.same_time(found, "who scored in the final") == found


def test_the_final_is_the_one_just_talked_about():
    before = "who won the last world cup: Spain won the final on 19 July 2026"
    assert lookup.goes_on("who scored in the final", before) == f"who scored in the final ({before})"
    assert lookup.goes_on("who scored in the final yesterday night", "bitcoin price: 49,000") is None
