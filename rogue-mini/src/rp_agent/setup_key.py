"""rogue-mini-setup: saves the user's OpenRouter key.

rogue-mini reaches all its models through OpenRouter: the writer, the test
model and the engine's judge. The key is typed here once. It is handed to
the evidence engine's own settings page, which saves it in
~/.rogue-protector/settings.json, readable by this user only. It is not
shown while it is typed and it is written nowhere else.
"""

import getpass
import json
import sys
import urllib.request

from rp_agent import engine


def call(url, body=None):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def main():
    url = engine.start()
    now = call(url + "/app/settings")
    if now.get("openrouter_key"):
        print(f"An OpenRouter key is saved already ({now['openrouter_key']}).")
        if input("Replace it? (y/n) ").strip().lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return
    key = getpass.getpass("OpenRouter key (it is not shown while you type): ").strip()
    if not key:
        sys.exit("No key was typed: nothing was changed.")
    # The way and the judge's address stay as they are when settings exist
    # already; a first setup uses OpenRouter for everything.
    first = not now.get("saved_in_app")
    saved = call(url + "/app/settings", {
        "way": "openrouter" if first else now.get("way") or "openrouter",
        "judge_url": "" if first else now.get("judge_url", ""),
        "openrouter_key": key})
    print(f"Saved: {saved.get('openrouter_key')}  (in {engine.HOME / 'settings.json'})")
    if saved.get("way") != "openrouter":
        print("Note: the engine's judge is set to another way than OpenRouter "
              f"({saved.get('way')}); rogue-mini leaves that as it is.")


if __name__ == "__main__":
    main()
