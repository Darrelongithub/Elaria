"""Commands in Kiswahili, where the clock starts at dawn."""
from datetime import datetime

import pytest

from assistant.kiswahili import back, english

NOW = datetime(2026, 12, 26, 11, 40)


@pytest.mark.parametrize(("said", "meant"), [
    ("Nikumbushe kunywa maji saa mbili usiku.", "remind me to kunywa maji today at 8:00 PM"),
    ("nikumbushe saa 2 usiku kunywa maji", "remind me to kunywa maji today at 8:00 PM"),
    ("Elaria, nikumbushe kumpigia mama kesho saa tatu asubuhi", "remind me to kumpigia mama tomorrow at 9:00 AM"),
    ("nikumbushe kula saa saba na nusu mchana", "remind me to kula today at 1:30 PM"),
    ("nikumbushe kulala saa sita usiku", "remind me to kulala tomorrow at 12:00 AM"),
    ("nikumbushe kuondoka saa kumi na moja jioni", "remind me to kuondoka today at 5:00 PM"),
    ("nikumbushe kusoma saa nane kasorobo mchana", "remind me to kusoma today at 1:45 PM"),
    ("nikumbushe kuamka saa moja asubuhi", "remind me to kuamka tomorrow at 7:00 AM"),
    ("nikumbushe kupika saa tisa", "remind me to kupika today at 3:00 PM"),
    ("nikumbushe kupumzika baada ya dakika kumi", "remind me to kupumzika in 10 minutes"),
    ("futa kikumbusho hicho", "cancel my reminder"), ("saa ngapi sasa?", "what time is it"), ("fungua youtube", "open youtube"), ("funga hiyo", "close it"),
    ("ongeza sauti kidogo", "turn it up"), ("zima muziki", "pause the music"), ("hali ya hewa kesho ikoje", "what's the weather tomorrow")])
def test_a_command_is_read(said, meant):
    assert english(said, NOW) == meant


@pytest.mark.parametrize("said", ["habari za leo", "unaendeleaje", "nikumbushe kunywa maji", "nikumbushe kitu saa ishirini usiku", "nikumbushe leo saa moja asubuhi kuamka", "",
                                  "remind me to call mum at 5", "open youtube", "nafungua mlango", "mama alifungua duka"])
def test_anything_else_is_left_alone(said):
    assert english(said, NOW) is None


def test_the_answer_comes_back_in_the_same_language():
    assert back("I'll remind you at 8:00 PM: kunywa maji.") == "Nitakukumbusha saa 2 usiku: kunywa maji."
    assert back("I'll remind you tomorrow at 9:30 AM: soma.") == "Nitakukumbusha kesho saa 3:30 asubuhi: soma."
    assert back("It's 12:05 AM.") == "Ni saa 6:05 usiku." and back("Opened YouTube.") == "Opened YouTube."
