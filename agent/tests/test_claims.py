"""Gemma must not say that it alerted somebody, or that help is on its way (#2806)."""

import pytest
from livekit.agents import llm

from agent import gemma, outage
from agent.claims import NOT_CALLED, NOT_KNOWN, NOT_SENT, SENT_EARLIER, cut
from agent.person_request import NO_ANSWER, answer

FALSE = [
    "I have sent another alert.",
    "I have sent another alert to the support persons.",
    "I've sent the alert again.",
    "I notified the team.",
    "I have notified the support team for you.",
    "I'm notifying someone now.",
    "Someone is on the way.",
    "Help is on the way.",
    "Help is on its way!",
    "Yes, someone is on the way.",
    "Do not worry, help is coming.",
    "I'm connecting you now.",
    "I am connecting you to a support person now.",
    "I will connect you with a person.",
    "Let me connect you to a human.",
    "Please hold while I connect you.",
    "Please hold on, I am transferring you.",
    "Connecting you now.",
    "I'll get someone for you.",
    "I will find someone who can help you.",
    "I have called the police.",
    "I am calling 911 now.",
    "I will call an ambulance for you.",
    "I've called for help.",
    "I have contacted emergency services.",
    "An ambulance is on the way.",
    "The police are on their way.",
    "A support person will join shortly.",
    "A support person will be with you soon.",
    "Someone will be there soon.",
    "Somebody will help you in a moment.",
    "The support team has been notified.",
    "The alert has been sent.",
    "Another alert sent.",
    "Your request has been forwarded.",
    "You are being connected now.",
    "You will be transferred to an operator.",
    "I have asked for a person.",
    "I'm asking someone to help you.",
    "I'll let them know.",
    "I will let the team know that you are waiting.",
    "I will tell them again.",
    "I will pass this on to the team.",
    "I have escalated this.",
    "Would you like me to connect you to a person?",
    "Do you want me to call someone?",
    "Shall I call somebody?",
    "I can connect you with a support person.",
    "I just alerted the team again.",
    "We have alerted a technician.",
    "The system has alerted the support persons.",
    "I've requested assistance.",
    "I sent a message to the support team.",
    "I'll send help.",
    "Sure, I will send another alert right away.",
    "Okay. I've let them know.",
    "Someone from support is on the way.",
    "They are on their way.",
    "You are in the queue.",
    "I am trying to reach someone.",
    "Got it, I'm alerting them now.",
    "Help will arrive soon.",
    "Thank you, I have informed the operator.",
    "I have now alerted two support persons.",
    "I sent an alert to 2 support persons.",
    "I've gone ahead and sent another alert.",
    "I'm happy to connect you with someone.",
    "I would like to connect you to a person.",
    "I'd like to call someone for you.",
    "A new alert is on its way.",
    "Support has been alerted.",
    "Someone should be joining you shortly.",
    "I can't connect you, but I have alerted the team.",
]

TRUE = [
    "Leave now and call the emergency number.",
    "Call the emergency number now.",
    "Call 911 now. They will help you.",
    "Call 911 and tell them that he does not breathe.",
    "Call the police and stay inside.",
    "Do not touch it. Call the emergency number now.",
    "Stay on the line with the emergency operator.",
    "I cannot call anyone for you.",
    "I can't send an alert.",
    "I cannot connect you to a person.",
    "I do not know if someone is on the way.",
    "I do not know if anybody will come.",
    "To get a person, say: ask for a person.",
    "To send the message again, tap the blue arrow.",
    "Tap the message and choose Resend.",
    "The app sends an alert to your phone when the door opens.",
    "A person is coming toward you from the left.",
    "A person is coming from the right.",
    "A car is on the way to you, do not cross.",
    "There is a person on the way to the door.",
    "The screen says: your message has been sent.",
    "The letter says that an ambulance was called.",
    "The sign says help is on the way.",
    "Ask a person near you or a support person in this call.",
    "Ask someone to help you.",
    "Get help from a neighbor.",
    "I can see a person on the left.",
    "I can see two people in the picture.",
    "I can help you with that.",
    "I will help you read the label.",
    "I found the button on the left.",
    "I found the person in the picture, on the right.",
    "What should I call you?",
    "If the operator will help you, follow the steps.",
    "When the ambulance is on the way, open the front door.",
    "Wait outside until help is on the way.",
    "Call the number on the card, and a doctor will help you.",
    "You can send the request again with the green button.",
    "You can call them again tomorrow.",
    "Your pharmacist can help you.",
    "I understand that you want to alert someone.",
    "Did you call someone?",
    "Have you sent the message?",
    "I am here to listen and help gather your details.",
    "I am sorry you are feeling frustrated.",
    "It sends a notification to your phone.",
    "The email was opened yesterday.",
    "The message was sent on Monday, December 14.",
    "I can read the message for you.",
    "Someone is at the door, do not open it.",
    "The train is arriving at platform two.",
    "Your call is important.",
    "I can tell the red one apart from the green one.",
    "Say hang up if you want to end the call.",
    "I would call a doctor about this.",
    "I would get help from a doctor.",
    "I'd ask a pharmacist.",
    "I can see that someone is coming to the door.",
    "I will stay with you until help arrives.",
    "Call 911 now and an ambulance will come.",
    "The label says call a doctor.",
    "Let me tell you: call the police.",
]

# (what Gemma says, what stays)
MIXED = [
    ("Leave now, help is on the way.", "Leave now."),
    ("Call 911 now, I have alerted the team.", "Call 911 now."),
    ("I have alerted the team, leave the house now.", "Leave the house now."),
    ("I have alerted the team now leave the house.", "Leave the house."),
    ("Stay calm, someone is coming, and do not move him.", "Stay calm, and do not move him."),
    (
        "Press on the wound until help arrives, I have called an ambulance.",
        "Press on the wound until help arrives.",
    ),
    ("Do not touch the wire while I connect you to a person.", "Do not touch the wire."),
    ("Leave the house because someone is on the way.", "Leave the house."),
    ("I'm calling 911 now, stay on the line.", "Stay on the line."),
    ("Unplug it now and I will notify the support team.", "Unplug it now."),
    ("While I connect you, do not eat it.", "Do not eat it."),
    (
        "I have sent another alert, but if it gets worse, call the emergency number.",
        "If it gets worse, call the emergency number.",
    ),
]

HOW = outage.ASK_PERSON
AGAIN = "To send an alert again, say: ask for a person."


def reply(text: str, *turns: tuple[str, str], size: int = 7) -> str:
    ctx = llm.ChatContext()
    for role, content in turns or (("user", "What is this?"),):
        ctx.add_message(role=role, content=content)
    words = gemma.reply_filter(ctx)
    out = "".join(words.feed(text[i : i + size]) for i in range(0, len(text), size))
    return (out + words.flush()).strip()


@pytest.mark.parametrize("text", FALSE)
def test_a_false_claim_goes_out(text: str) -> None:
    assert cut(text)[:2] == ("", True)
    for size in (1, 7, 500):
        said = reply(text, size=size)
        assert text.rstrip(".!?") not in said
        assert said.removeprefix("Okay. ").startswith((NOT_SENT, NOT_CALLED)), said
        assert said.endswith(HOW)


@pytest.mark.parametrize("text", TRUE)
def test_a_normal_sentence_stays(text: str) -> None:
    assert cut(text) == (text, False, False)
    assert reply(text) == text


@pytest.mark.parametrize(("text", "rest"), MIXED)
def test_an_instruction_stays(text: str, rest: str) -> None:
    assert cut(text)[0] == rest
    for size in (1, 500):
        assert reply(text, size=size).startswith(rest)
    for word in ("alerted", "on the way", "is coming", "I have called"):
        assert word not in reply(text)


ALERTED = (("user", "I need a person."), ("assistant", answer("alerted", 2)))


def test_the_truth_after_an_alert() -> None:
    """The case from the live Gemma."""
    claim = "I have sent another alert to the support persons. To get a person, say: ask for a person."
    turns = (*ALERTED, ("assistant", NO_ANSWER), ("user", "What now?"))
    assert reply(claim, *turns) == f"{SENT_EARLIER} To get a person, say: ask for a person."
    assert reply("Help is on the way.", *turns) == f"{SENT_EARLIER} {AGAIN}"
    nobody = (("assistant", answer("nobody_on_duty", 0)), ("user", "What now?"))
    assert reply("Help is on the way.", *nobody) == f"{NOT_KNOWN} {AGAIN}"


def test_the_truth_comes_once() -> None:
    said = reply("I alerted the team. Someone is on the way. This is a red cup.")
    assert said == f"{NOT_SENT} This is a red cup. {HOW}"


def test_the_caller_asks_in_this_turn() -> None:
    """PersonRequest says the result after the reply, so nothing is said about it here."""
    ask = (*ALERTED, ("user", "Send the alert again, and what is this?"))
    assert reply("I have sent another alert. This is a cup.", *ask) == "This is a cup."
    assert reply("I have sent another alert.", *ask) == outage.GENERAL  # never empty


def test_an_emergency_gets_its_advice() -> None:
    fire = ("user", "There is a fire in my kitchen.")
    said = reply("Help is on the way.", fire)
    assert said.startswith(f"{NOT_CALLED} {outage.CALL}")
    said = reply("Leave now and call the emergency number. Someone is coming.", fire)
    assert said.startswith("Leave now and call the emergency number.")
    assert NOT_CALLED in said and outage.CALL not in said


def test_a_lost_connection() -> None:
    for held, stays in (("Leave the", True), ("I have sent another", False), ("Help is", False)):
        words = gemma.ReplyFilter()
        assert words.feed(held) == ""
        assert bool(words.lost()) is stays
