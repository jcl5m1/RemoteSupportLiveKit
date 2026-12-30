# 15 — Alert for a waiting caller (#2666)

A caller asks for a person by voice or with a button. The supporters on duty get an
alert. The caller hears only what really happened.

## Design

```
caller: "Ask for a person" ─► agent ─┐
caller: button in the app ───────────┴► POST /v1/sessions/{id}/support-request
                                          │ waiting list (support_requests)
                                          ├► web push, no content ─► closed page: notification
                                          └► room metadata ─► app shows the result
supporter: /support-web/waiting/  ◄── asks each 5 s: list and sound in the open page
```

### Why web push

| Channel | Reaches a closed page or app | Download | Actions in a console | Decision |
|---|---|---|---|---|
| Sound and list in the open page | No | 0 | None | Used, but not sufficient alone |
| Web push (W3C, own VAPID key) | Yes: Chrome on Android; on a computer while the browser runs | 0 | None for the push | **Chosen** |
| Firebase Cloud Messaging in the Android app | Yes | One more Firebase package | A service account with a messaging role | Later, if web push is not reliable enough on real phones |

Web push is free and needs no new package. The push service is that of the browser
(Google, Mozilla, Microsoft or Apple). On an iPhone, web push works only for a page
on the Home Screen, and this page is not made for that yet.

**The page needs the Google sign-in in a browser.** The host must be an authorized
domain in Firebase (#2631), and `FIREBASE_WEB_API_KEY` must be set.

## What the caller hears

The words of the caller are found with fixed rules (`agent/agent/person_request.py`),
and the answers are fixed text. No LLM decides or speaks here, so it works with the
AI off and while the LLM is down. The prompt forbids the LLM to say that it connects
a person. It tells the caller to say "Ask for a person".

| `state` | Meaning |
|---|---|
| `alerted` | An alert went to `people` supporters now |
| `waiting` | The last alert is less than 2 minutes old. No new alert |
| `nobody_on_duty` | No alert. The caller is on the list |
| `not_reached` | Supporters are on duty, but no push service took the alert |
| `limit` | Too many alerts. The caller stays on the list |
| `joined` | A supporter used the one place in this call |

If nobody joins in 2 minutes (`SUPPORT_ANSWER_SECONDS`), the caller hears "Nobody
has answered yet".

A supporter counts as alerted if a push service took the alert, or if the page was
open in the last 75 seconds. Nobody can know if the person saw it. So the agent says
"I sent an alert", not "They know".

## On duty

- The switch is off until the supporter switches it on. It is for the person, not
  for one browser. Each browser where the switch was used gets the alerts.
- Before each alert, the server checks the email against the allowlist again. A
  supporter who did not open the page for 14 days gets no alert.
- The button "Send a test alert to me" proves the alert on a device.

## Protections

- **No private data in a push:** it has no content. The text of the notification is
  fixed in `sw.js`. Only a signed-in supporter sees the name in the list.
- **The join has all normal rules:** sign-in, consent, spoken notice, one supporter.
- **Limits** (`services/support_requests.py`): 3 alerts for a call, 2 minutes
  between them, 6 in an hour from one address, 30 in an hour in all. A request over
  a limit still puts the caller on the list. A caller with many addresses can use up
  the limit of all callers for one hour; the open page rings also then.
- **Only a caller in the call:** the button works only while LiveKit has the caller
  in the room.
- **Push addresses come from clients:** the server sends only to the known push
  services, with no redirect. The address is a secret and never goes to a log.

## Setup

Make one key for the server. A new key makes all subscriptions invalid; each
supporter must then open the page again.

```bash
python3 -c "import secrets,base64; n=secrets.randbelow(2**255)+1; print(base64.urlsafe_b64encode(n.to_bytes(32,'big')).decode().rstrip('='))"
```

Put it in `WEB_PUSH_PRIVATE_KEY` of the backend. Without it, only the open page rings.
Deploy the backend before the agent: an older backend does not know the request, and
the caller then hears that the alert was not sent.
