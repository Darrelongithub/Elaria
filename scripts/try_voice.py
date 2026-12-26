#!/usr/bin/env python3
"""Ask Tiema a few things as text and print what she says. Uses your own Gemini key, on your laptop.

    python scripts/try_voice.py                  # the test questions
    python scripts/try_voice.py "your question"  # your own, one per argument
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assistant.config import load_config, load_humour_profile  # noqa: E402
from assistant.gemini_client import GeminiClient  # noqa: E402
from assistant.persona import (PersonaGovernor, TurnContext, build_chat_prompt,  # noqa: E402
                               character_note, in_game, wit_allowed)
from assistant.store import Store  # noqa: E402

ASK = ["What do i put for the bio on ig?!?!", "And pfp>", "Thats a bit corny mate",
       "I'll start the project on Monday", "Should I learn Rust or Go?"]

config = load_config()
profile = load_humour_profile(config)
governor = PersonaGovernor.from_config(config, profile)
with tempfile.TemporaryDirectory() as tmp:
    store = Store(Path(tmp) / "try.db")       # throwaway: her real memory is not touched
    client = GeminiClient(config, store)
    history, plain = "", 0
    for said in sys.argv[1:] or ASK:
        decision = governor.decide(TurnContext(user_text=said))
        wit = not decision.serious_gate and wit_allowed(said, plain)
        plain = 0 if wit else plain + 1
        note = character_note(profile, decision, wit=wit, game=in_game(said, history))
        body = f"Recent conversation in this session:\n{history}\nUser: {said}" if history else said
        prompt, settings = build_chat_prompt(body, decision=decision, character=note)
        reply = client.generate("chat", prompt, gen_config=settings, purpose="user_turn",
                                is_user_turn=True).text.strip()
        print(f"\nYOU:   {said}\nTIEMA: {reply}")
        history += f"user: {said}\nassistant: {reply}\n"
    store.close()
