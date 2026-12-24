#!/usr/bin/env python3
"""Take the WhatsApp keys privately, check them with Meta, and save them.

Run it yourself in a terminal; nothing typed is shown or logged. The keys go to
~/.config/assistant/whatsapp.env, readable only by you, and are sent only to
Meta, to check them.
"""
import getpass
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FILE = Path("~/.config/assistant/whatsapp.env").expanduser()
META = "https://graph.facebook.com/v23.0/"


def ask(what: str, shape: str, hint: str) -> str:
    while True:
        given = re.sub(r"\s+", "", getpass.getpass(f"{what} (hidden): "))
        if re.fullmatch(shape, given):
            return given
        print(f"  That doesn't look right: {hint}")


def meta(path: str, token: str, **query: str) -> dict:
    url = META + path + ("?" + urllib.parse.urlencode(query) if query else "")
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=20) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as problem:
        try:
            why = json.load(problem)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            why = f"error {problem.code}"
        return {"problem": why}
    except OSError:
        return {"problem": "Meta couldn't be reached. Check the internet."}


def main() -> None:
    print("Paste each one and press Enter. Nothing will show; that's normal.\n")
    phone_id = ask("1. Phone number ID", r"\d{10,20}", "it is a long number, not the phone number itself.")
    token = ask("2. Permanent access token", r"[A-Za-z0-9_-]{60,}", "it is very long and starts with EAA.")
    secret = ask("3. App secret", r"[0-9a-fA-F]{32}", "it is 32 letters and numbers.")
    owner = ask("4. Your OWN WhatsApp number, with country code", r"\+?[1-9]\d{8,14}", "like +254700000000.")

    good = True
    number = meta(phone_id, token, fields="verified_name,platform_type,code_verification_status,display_phone_number")
    if "problem" in number:
        good = False
        print(f"\n[X] Phone number ID or token: {number['problem']}")
    else:
        print(f"\n[OK] Number found: {number.get('verified_name', '(no name)')}, "
              f"{number.get('platform_type')}, {number.get('code_verification_status')}")
    if re.sub(r"\D", "", number.get("display_phone_number", "")) == owner.lstrip("+"):
        good = False
        print("[X] Number 4 is the assistant's own number. It has to be the one YOU write from.")
    about = meta("debug_token", token, input_token=token).get("data", {})
    account = next((s["target_ids"][0] for s in about.get("granular_scopes", [])
                    if s.get("scope", "").startswith("whatsapp_business") and s.get("target_ids")), "")
    app = str(about.get("app_id") or "")
    missing = {"whatsapp_business_messaging", "whatsapp_business_management"} - set(about.get("scopes", []))
    if app and missing:
        good = False
        print("[X] The token is missing: " + ", ".join(sorted(missing)))
    if about.get("expires_at"):
        good = False
        print("[X] This token expires. Make a permanent one (System users, expiry: Never).")
    elif app and not missing:
        print("[OK] The token is permanent and has both permissions.")
    if app:
        checked = meta(app, f"{app}|{secret}", fields="id")
        good = good and "problem" not in checked
        print("[OK] The app secret matches." if "problem" not in checked else f"[X] App secret: {checked['problem']}")
    else:
        good = False
        print("[X] Meta wouldn't say which app the token belongs to.")

    kept = dict(re.findall(r"^(\w+)=(.*)$", FILE.read_text(), re.M)) if FILE.exists() else {}
    kept |= {"ALIVE_WA_PHONE_NUMBER_ID": phone_id, "ALIVE_WA_TOKEN": token, "ALIVE_WA_APP_SECRET": secret,
             "ALIVE_OWNER_E164": "+" + owner.lstrip("+"), "META_APP_ID": app, "META_ACCOUNT_ID": account}
    for made in ("ALIVE_MAC_KEY", "ALIVE_FROM_HASH_SALT", "ALIVE_VERIFY_TOKEN"):
        kept.setdefault(made, secrets.token_hex(32))
    draft = FILE.with_suffix(".new")
    draft.unlink(missing_ok=True)
    with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write("".join(f"{k}={v}\n" for k, v in kept.items()))
    draft.replace(FILE)
    print("\nSaved. " + ("Everything checks out: tell Claude \"done\"." if good
                         else "Something above has an [X]: fix it and run this again, or tell Claude what it says."))


if __name__ == "__main__":
    main()
