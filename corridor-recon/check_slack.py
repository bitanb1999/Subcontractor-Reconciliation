#!/usr/bin/env python3
"""Check the Slack setup without posting anything and without printing tokens."""
import os
from pathlib import Path

from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv(Path(__file__).resolve().parent / ".env")
ok = True


# Print a pass/fail line for one setup check and remember if anything failed.
def report(name, good, detail=""):
    global ok
    ok &= good
    print(f"{'✓' if good else '✗'} {name}{': ' + detail if detail else ''}")


bot, app_tok, chan = (os.environ.get(k, "") for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_APPROVAL_CHANNEL"))
report("SLACK_BOT_TOKEN set (xoxb-)", bot.startswith("xoxb-"))
report("SLACK_APP_TOKEN set (xapp-)", app_tok.startswith("xapp-"))
report("SLACK_APPROVAL_CHANNEL set", bool(chan), chan)

if bot.startswith("xoxb-"):
    try:
        r = WebClient(token=bot).auth_test()
        report("Bot token works", True, f"bot @{r['user']} in workspace {r['team']}")
    except SlackApiError as e:
        report("Bot token works", False, e.response["error"])
if app_tok.startswith("xapp-"):
    try:
        WebClient().apps_connections_open(app_token=app_tok)
        report("App token works and Socket Mode is on", True)
    except SlackApiError as e:
        report("App token works and Socket Mode is on", False, e.response["error"])
approvers = os.environ.get("APPROVERS", "")
report("APPROVERS set (optional)", True, approvers or "empty: anyone in the channel can approve")
print("\nReady." if ok else "\nFix the ✗ items above.")
