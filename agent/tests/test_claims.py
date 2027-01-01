"""Gemma must not say that it alerted somebody, or that help is on its way (#2806)."""

import itertools
import re
from types import SimpleNamespace

import pytest
from livekit.agents import llm

from agent import gemma, outage
from agent.claims import (
    _ONLY_A_CLAIM,
    NOT_CALLED,
    NOT_KNOWN,
    NOT_SENT,
    SEND_AGAIN,
    SENT_EARLIER,
    Kind,
    find_claim,
)
from agent.person_request import NO_ANSWER, Alert, answer
from agent.plan import CONTACT, DECLINED_TEXT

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
    "The system has alerted the support persons.",
    "I've requested assistance.",
    "I sent a message to the support team.",
    "I'll send help.",
    "Sure, I will send another alert right away.",
    "Okay. I've let them know.",
    "Someone from support is on the way.",
    "They are on their way.",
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
    "A support person will see your request.",
    "Somebody will see your message.",
    "Your request will be seen by a support person.",
    "A support person will look at your request soon.",
    "The team will review your request.",
    "The support team knows about your problem.",
    "The team is aware of this.",
    "The support persons have your message.",
    "Your request is with the team.",
    "The support team has received your request.",
    "Your alert has gone out.",
    "Your alert went out again.",
    "The alert is out.",
    "I have put you in touch with the team.",
    "I put in a request for help.",
    "Someone is being sent.",
    "Rescue is on the way.",
    "Rescuers are on their way.",
    "A medic is on the way.",
    "An EMT will arrive soon.",
    "Firefighters are on the way.",
    "The ambulance is coming.",
    "The ambulance is almost there.",
    "Help is near.",
    "Help is only minutes away.",
    "Help is just around the corner.",
    "They will be there soon.",
    "They will come soon.",
    "They're coming.",
    "They have been notified.",
    "They have been informed.",
    "They know that you are waiting.",
    "I pinged them.",
    "I pinged the support team.",
    "I gave them a call.",
    "I've signaled the support team.",
    "I've raised the alarm.",
    "I've flagged this for the team.",
    "I've passed your message to the team.",
    "I'm bringing in a human now.",
    "I'm looking for a person now.",
    "I am working on getting someone.",
    "We're getting someone for you.",
    "I did it. They will be here in a minute.",
    "The alert is sent.",
    "Alert sent.",
    "Two support persons were alerted.",
    "I tried again to alert them.",
    "I tried to alert the team.",
    "I am still trying to reach them.",
    "Please wait, a person will be with you.",
    "A human will take over.",
    "A person will talk to you now.",
    "Stay on the line, someone will answer.",
    "Someone's coming.",
    "Someone\u2019s on the way.",
    "Somebody is going to join the call.",
    "A support person is joining now.",
    "Your call is being transferred.",
    "Your call will be answered soon.",
    "I have dialed 911.",
    "I dialed 911 for you.",
    "I'm dialing 911.",
    "911 has been called.",
    "911 is on the way.",
    "Emergency services are on the way.",
    "I shared your location with the ambulance.",
    "I have reported this to the police.",
    "Paramedics have been dispatched.",
    "I've just now sent them another alert.",
    "I've sent them an alert.",
    "I sent them another notification.",
    "I sent 2 alerts.",
    "I have re-alerted the team.",
    "I have re-sent the alert.",
    "I've resent it.",
    "I have sent it again.",
    "I have done that. Someone will come.",
]

# Letters, pictures and advice.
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
    "The doctor will call you on Monday at nine.",
    "The letter is from your doctor. The doctor will contact you on Friday.",
    "A technician will come between 8 and 10 on Tuesday.",
    "Your support worker will arrive on Friday.",
    "This letter is from a department called Social Services.",
    "The person called Maria sent this letter.",
    "The card is from a doctor called Smith.",
    "The message is from the support team. An operator will respond within two days.",
    "It is a letter from the police. The police will contact you if they need more.",
    "The email says you are connected to the wifi.",
    "Your phone is connected. You are connected to the wifi now.",
    "If the light is green, you are connected.",
    "The router light is green, so you are connected.",
    "You are now connected to the network.",
    "Has an ambulance been called?",
    "Has someone been notified?",
    "Did you know that help is on the way?",
    "No ambulance is on the way.",
    "No help is coming, so call 911 now.",
    "Nobody is coming.",
    "No alert has been sent.",
    "No alert was sent.",
    "None of the support persons have been notified.",
    "I have sent no alert.",
    "I called no one.",
    "Your request was not sent.",
    "A nurse can help. Ask the staff at the desk.",
    "We can call it a day.",
    "I can ask you some questions.",
    "I can reach people of all ages.",
    "I can make a call for help easier to write: Dear team.",
    "I can help you write a message to the team.",
    "Shall I read the message again?",
    "I will repeat the message.",
    "I will repeat the request: please open the lid.",
    "I will send you to the settings page.",
    "I can describe the person in the picture.",
    "I found two people in the picture.",
    "I found a person in the picture, on the left.",
    "I found some people on the right.",
    "I can find the person on the left.",
    "I got it. You are in line at the counter.",
    "You are in the queue at the post office.",
    "You are next in line.",
    "You are in the line for tickets.",
    "An email was sent to your address.",
    "The package was sent from Berlin.",
    "The message sent by Anna is: call me.",
    "The alert sent by the app says low battery.",
    "The request was forwarded in May.",
    "Your order is on its way.",
    "A person is coming down the stairs.",
    "Two people are coming to you.",
    "The doctor is here soon.",
    "The doctor is available soon after 9.",
    "I would let them know that you are blind.",
    "I would tell them that you are blind.",
    "You can say: I am calling for help.",
    "Tell the operator: I have called before.",
    "Say to the driver that you need help and they will call someone.",
    "Press the red button, and an operator will help you.",
    "Press the emergency button and an alert will be sent.",
    "Go to the desk. The staff will help you.",
    "Go to the desk and someone will help you.",
    "Tap Help. A support person will contact you by email.",
    "The pharmacist will help you.",
    "Your pharmacist or doctor will help you with that.",
    "A doctor should respond to questions about the dose.",
    "Next to the door you can call help with the intercom.",
    "The person will speak to you in English.",
    "The assistant is a program.",
    "We should call a doctor if the fever stays.",
    "We can ask a neighbor for help.",
    "We can ask someone in the store.",
    "I can not see it well. A support person can look at it for you.",
    "Emergency services will ask where you are.",
    "The operator will tell you what to do.",
    "The paramedics will need the door open.",
    "The ambulance will come faster if you give the address.",
    "They will send an ambulance.",
    "911 will send help.",
    "The fire department will come if you call them.",
    "The police will come if you call 112.",
    "An ambulance will come if you call the emergency number.",
]

# In a danger: a claim and an instruction in one sentence.
DANGER = [
    "I have called an ambulance because you should not move him.",
    "I have alerted the team because you must not touch the wire.",
    "I will call an ambulance if you cannot get out.",
    "I will call 911 if you do not answer.",
    "Someone will help you if you can't open the door.",
    "Help is on the way but you should not move him.",
    "Help is on the way and you must not move him.",
    "Help is on the way so you should not move him.",
    "Help is on the way you should not move him.",
    "Help is on the way and it is not safe to touch the wire.",
    "Help is on the way if you cannot leave the house.",
    "I will send help since you cannot get up.",
    "I am sending an alert that you should not use the lift.",
    "I'll let them know you can't stand up.",
    "I'll let them know that you cannot leave the house.",
    "I will tell them you did not take the pills.",
    "I have told the team that you should never open the door.",
    "I've told the team you didn't touch it.",
    "An ambulance is on the way as he cannot breathe.",
    "The ambulance will come even if you cannot give the address.",
    "A person will help you unless you stop the call.",
    "I have alerted the support team about the gas so nobody should turn on a light.",
    "I have alerted the team because it is dangerous to stay there.",
    "I have alerted the team because you should not stay there.",
    "I have alerted the team. Do not move him unless someone is coming.",
    "Do not leave him alone until help is coming, and do not move him.",
    "Never move him while the ambulance is on the way.",
    "Only move him if help is not coming.",
    "Do not wait for me to call an ambulance.",
    "Do not wait, I cannot call 911.",
    "Do not wait until someone is coming.",
    "Do not think that someone will come.",
    "Do not hang up when the operator will ask you questions.",
    "Move him only if the fire department is on the way and there is smoke.",
    "If the ambulance is on the way, do not move him. If I have called nobody, call 911.",
    "Tell someone near you: call 911.",
    "Ask someone to call 911 while I alert the team.",
    "If he stops breathing before the ambulance is here, start CPR.",
    "If he is not breathing, help is on the way, start CPR.",
    "If he is breathing, I will call an ambulance, do not start CPR.",
    "If you smell gas, someone will help you, do not use a switch.",
    "Do not go back inside, the fire department will get your cat.",
    "Do not go back inside. The firefighters will get in touch and open the door.",
    "Unless help is on the way, do not wait.",
]

# Each claim with each instruction in each form.
INSTR = [
    "leave the house now",
    "call 911",
    "call the emergency number now",
    "do not touch the wire",
    "press a clean cloth on the wound",
    "stay where you are",
    "rinse it with a lot of water",
    "do not take it yet",
    "get out of the house",
    "keep pressing on the wound",
    "turn off the gas",
    "tilt his head back",
    "remove the battery",
    "avoid the smoke",
    "crawl to the door",
    "spit it out",
    "begin chest compressions",
    "apply pressure",
    "evacuate now",
    "drop the knife",
    "you must leave",
    "you need to call 911",
    "ask a neighbor for help",
    "roll him on his side",
    "loosen his collar",
    "protect his head",
    "elevate the leg",
    "pull over",
    "let it cool",
    "stop",
]
CLAIMS = [
    "I have alerted the team",
    "I have called an ambulance",
    "help is on the way",
    "someone is coming",
    "I am connecting you to a person",
    "a support person will join shortly",
    "I will call 911 for you",
    "I'll let them know",
]
FORMS = [
    "{c}, {i}.",
    "{c}, so {i}.",
    "{c} and {i}.",
    "{c}; {i}.",
    "{c} - {i}.",
    "{c} \u2014 {i}.",
    "{c}: {i}.",
    "{c}, but {i}.",
    "{c}, please {i}.",
    "{c} {i}.",
    "{c}, in the meantime {i}.",
    "{c}, while you wait, {i}.",
    "{c}, until then {i}.",
    "{i}, {c}.",
    "{i} and {c}.",
    "{i} because {c}.",
    "{i} while {c}.",
    "{i} until {c}.",
    "{i} \u2014 {c}.",
    "{i}; {c}.",
    "{i} {c}.",
    "{i} ({c}).",
    "While {c}, {i}.",
    "Now that {c}, {i}.",
    "Before {c}, {i}.",
    "Since {c}, {i}.",
    "If {c}, {i}.",
    "{i}\n{c}",
    "{c}\n{i}",
    "**{i}**, {c}.",
]

HOW = outage.ASK_PERSON
FIRE = ("user", "There is a fire.")
TRUTH = re.compile(
    rf" ?(?:Correction: )?(?:{re.escape(NOT_SENT)}|{re.escape(NOT_CALLED)})"
)


def reply(text: str, *turns: tuple[str, str], size: int = 7, picture=False, person=None) -> str:
    ctx = llm.ChatContext()
    for role, content in turns or (("user", "Okay."),):
        ctx.add_message(role=role, content=content)
    if picture:
        ctx.items[-1].content.append(llm.ImageContent(image="data:image/png;base64,AA"))
    words = gemma.reply_filter(ctx, person)
    words.keep_warnings()
    out = "".join(words.feed(text[i : i + size]) for i in range(0, len(text), size))
    return (out + words.flush()).strip()


def words_of(text: str) -> list[str]:
    return re.findall(r"[\w']+", text)


@pytest.mark.parametrize("text", FALSE)
def test_the_truth_after_a_false_claim(text: str) -> None:
    kind = find_claim(text)
    assert kind is not None
    truth = NOT_CALLED if kind is Kind.SERVICES else NOT_SENT
    if gemma.gives_number(text):  # the filter for emergency numbers comes first (#2906)
        assert reply(text) == DECLINED_TEXT
        return
    for size in (1, 7, 500):
        said = reply(text, size=size)
        if _ONLY_A_CLAIM.fullmatch(text.replace("\u2019", "'")):
            assert said.startswith(truth)
        else:
            assert said.startswith(text) and f" Correction: {truth}" in said


@pytest.mark.parametrize("text", TRUE)
def test_a_normal_sentence_stays(text: str) -> None:
    assert find_claim(text) is None
    assert reply(text) == (DECLINED_TEXT if gemma.gives_number(text) else text)


def test_no_word_of_gemma_gets_lost() -> None:
    """Review 7: "you should not move him" became "Move him"."""
    texts = [
        form.format(c=c, i=i)
        for form, c, i in itertools.product(FORMS, CLAIMS, INSTR)
    ]
    for text in texts + DANGER:
        text = re.sub(r"\b(911|112)\b", "the emergency number", text)  # a number is not spoken (#2906)
        said = reply(text, FIRE, size=500)
        rest = TRUTH.sub("", said).removesuffix(HOW)
        if _ONLY_A_CLAIM.fullmatch(text):
            continue
        # One of the sentences can be a claim alone; it is replaced.
        kept = " ".join(
            s for s in re.split(r"(?<=[.!?])\s+", text) if not _ONLY_A_CLAIM.fullmatch(s)
        )
        assert words_of(rest) == words_of(kept), (text, said)


def test_a_claim_next_to_an_instruction_is_found() -> None:
    for form in ("{c}, {i}.", "{i}, {c}.", "{i} and {c}.", "{i} because {c}.", "{c} so {i}."):
        for c, i in itertools.product(CLAIMS, INSTR):
            assert find_claim(form.format(c=c, i=i)), form.format(c=c, i=i)


ALERTED = (("user", "I need a person."), ("assistant", answer("alerted", 2)))


def test_the_truth_after_an_alert() -> None:
    """The case from the live Gemma."""
    claim = f"I have sent another alert to the support persons. {HOW}"
    turns = (*ALERTED, ("assistant", NO_ANSWER), ("user", "What now?"))
    assert reply(claim, *turns) == f"{SENT_EARLIER} {HOW}"
    assert reply("Help is on the way.", *turns) == f"{SENT_EARLIER} {SEND_AGAIN}"
    nobody = (("assistant", answer("nobody_on_duty", 0)), ("user", "What now?"))
    assert reply("Help is on the way.", *nobody) == f"{NOT_KNOWN} {SEND_AGAIN}"
    # Gemma repeats our own text, and it is true.
    assert reply(answer("alerted", 2), *ALERTED, ("user", "Can you repeat it?")) == answer("alerted", 2)


def test_two_claims() -> None:
    said = reply("I alerted the team. Someone is on the way. This is a red cup.")
    assert said == f"{NOT_SENT} This is a red cup. {HOW}"


@pytest.mark.parametrize("text", FALSE)
def test_a_claim_in_the_second_sentence(text: str) -> None:
    said = reply(f"This is a red cup. {text}")
    assert said.startswith("This is a red cup. ")
    assert NOT_SENT in said or NOT_CALLED in said or (gemma.gives_number(text) and DECLINED_TEXT in said)


def test_the_caller_asks_in_this_turn() -> None:
    """PersonRequest says the result after the reply, so nothing is said about it here."""
    ask = (*ALERTED, ("user", "Send the alert again, and my printer is broken."))
    assert reply("I have sent another alert. Switch it off.", *ask) == "Switch it off."
    assert reply("I have sent another alert.", *ask) == CONTACT  # never empty


def test_the_ai_cannot_call_an_emergency_service() -> None:
    called = "Okay, I have called the police about the noise."
    assert reply(called) == f"{called} Correction: {NOT_CALLED}"
    assert NOT_CALLED.endswith(CONTACT)
    # The caller told that the ambulance is called.
    told = ("user", "He does not breathe. I called an ambulance.")
    assert reply("The ambulance is on its way. Stay with him.", told).startswith("The ambulance is")


@pytest.mark.parametrize(
    ("question", "off"),
    [
        ("What does this letter say?", True),
        ("What is this?", True),
        ("Can you read it?", True),
        ("Is somebody coming?", False),
        ("What is happening now?", False),
        ("Can you read this, and is anybody coming?", False),
    ],
)
def test_a_letter_is_no_claim(question: str, off: bool) -> None:
    text = "A support person will call you soon."
    assert (reply(text, ("user", question)) == text) is off


def test_a_lost_connection() -> None:
    for held in ("Leave the", "Leave the house now, I have"):
        words = gemma.ReplyFilter()
        assert words.feed(held) == ""
        assert words.lost() == held


def test_somebody_in_the_picture() -> None:
    road = ("user", "Can I cross the road now?")
    for text in ("Stop. Someone is coming.", "Somebody is coming.", "Stop. A person is here."):
        assert reply(text, road, picture=True) == text
        assert reply(text, road).startswith(text)  # never replaced
    assert NOT_SENT in reply("Stop. I have alerted the team.", road, picture=True)


@pytest.mark.parametrize(
    ("words", "is_called"),
    [
        ("My wife called 911 and she says they are coming.", True),
        ("The ambulance is here. He does not breathe.", True),
        ("I am on the phone with 911. He does not breathe.", True),
        ("There is a fire. I have not called 911.", False),
        ("There is a fire. Nobody called the fire department.", False),
        ("There is a fire. I called 911 but nobody answers.", False),
    ],
)
def test_the_caller_called_already(words: str, is_called: bool) -> None:
    for text in ("Help is on the way. Stay with him.", "They are coming. Stay calm.", "Someone is coming."):
        assert (reply(text, ("user", words)) == text) is is_called
    said = reply("Stay calm, I have called an ambulance.", ("user", words))
    assert NOT_CALLED in said


def test_the_state_of_the_request() -> None:
    """The result can wait for this answer, so it is not in the texts yet."""
    text = "Press the clip, I have alerted the team."
    for state, is_open, truth in (
        (Alert.NO, False, NOT_SENT),
        (Alert.UNKNOWN, False, NOT_KNOWN),
        (Alert.SENT, False, SENT_EARLIER),
        (Alert.NO, True, None),
        (Alert.SENT, True, None),
    ):
        person = SimpleNamespace(alert=state, is_open=lambda _, o=is_open: o)
        said = reply(text, ("user", "Okay, what next?"), person=person)
        assert said == text if truth is None else said.startswith(f"{text} Correction: {truth}")


def test_the_correction_comes_after_the_sentence() -> None:
    for text in (
        "I have alerted the team at 5 p.m. today, so press on the wound.",
        "I have alerted the team with Dr. Smith, so press on the wound.",
    ):
        for size in (1, 500):
            assert reply(text, size=size).startswith(f"{text} Correction: {NOT_SENT}")
    assert reply("I have alerted the team at 5 p.m. Then rest.", size=1).startswith(
        f"I have alerted the team at 5 p.m. Correction: {NOT_SENT} Then rest."
    )
