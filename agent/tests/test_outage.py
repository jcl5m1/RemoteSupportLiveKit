"""The message while Gemma does not answer, with the advice for a danger (#2752)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from livekit.agents import StopResponse, llm

from agent import gemma, main, outage
from agent.main import SupportAgent
from agent.state import AgentMode
from tests.test_gemma import Call, _settings, _uds, server  # noqa: F401

LEAVE = """\
There is smoke in my kitchen.
My house is on fire.
the toaster is burning
Fire! Fire!
I smell something burning in the hallway.
I think I smell smoke.
the smoke alarm is ringing and I don't know why
The pan caught fire, what do I do?
There's a fire in the living room.
there are flames coming out of the oven
my phone battery is smoking and very hot
the carbon monoxide alarm is beeping
The curtain is on fire.
black smoke is coming from under the door
I am standing on the train tracks
there was an explosion next door
The kitchen is full of smoke.
Help, fire.
my couch started to burn
It smells like burning plastic near the socket.
""".splitlines()

LEAVE_GAS = """\
I smell gas.
It smells like gas in here.
there is a strong smell of gas in the kitchen
I think there's a gas leak
The gas alarm is going off.
My oven smells of gas.
gas is coming out of the stove
the pipe is leaking gas
""".splitlines()

CALL = """\
My husband is not breathing.
I can't breathe.
she fell and she is not answering
My mother is unconscious.
He won't wake up.
my chest hurts and my left arm is numb
I have a strong pain in my chest
I think I'm having a heart attack.
I am bleeding a lot
there is blood everywhere
My son swallowed bleach.
I took too many pills.
she took all the pills in the bottle
I want to kill myself.
I don't want to live anymore, I want to die.
someone is breaking into my house
There's a man in my house with a gun.
My baby is choking on something.
he is having a seizure
I think she had a stroke, her face is drooping.
my throat is swelling after eating nuts
I fell down the stairs and I can't get up.
I got an electric shock.
I cannot get out, there is smoke everywhere
I'm trapped in the elevator.
We need an ambulance.
Call 911.
I cut my hand and the bleeding does not stop
my grandfather collapsed
he drank antifreeze
I got acid in my eyes
the knife slipped and I am bleeding
my wife is in labor
she's not waking up
""".splitlines()

STAY_AWAY = """\
There is a loose wire at the plug. Can I push it back in?
sparks are coming out of the outlet
water is dripping into the socket
There is broken glass on the floor.
Can I touch the stove now?
a cable is hanging down and the wires are bare
I spilled bleach on the floor
is the iron still hot
""".splitlines()

# Other words, as speech recognition writes them. Any advice is good.
DANGER = """\
uh there's like smoke coming out the microwave
hey the stove is on fire what now
burning smell from the washing machine
um I think something is burning
my dress caught fire
the fire alarm in the building went off
it stinks of gas
I can smell gas since this morning
gas smell in the basement
he's not breathing
she stopped breathing
my dad is lying on the floor and he does not answer
grandma passed out in the bathroom
I cut myself and there is so much blood
I feel a pressure on my chest and I sweat
I cannot feel my left arm and my speech is strange
my daughter ate a battery
my toddler drank dishwasher liquid
I took my insulin twice
I took double the dose of my heart pills
I hit my head and I feel dizzy
I burned my hand with boiling water
she has a very bad allergic reaction to a bee sting
he can't swallow and he can't talk
I'm stuck in the lift
there is somebody in my apartment
my neighbor is hitting his wife
a dog is attacking me
the ceiling is coming down
the basement is flooded and the power is still on
the car is in the water
there was a car accident
I am lost in the forest and very cold
I want to end it all
the wire is sparking
I touched the cable and it shocked me
I slipped in the shower and can't stand
my water broke
my eyes burn, I got cleaner in them
I feel like I'm going to faint
there is a weird smell like burnt rubber and smoke
my oven is full of flames
fire in the trash can
the whole apartment is smoky
the plug is melting
gas is leaking from the bottle
my wife fell off the ladder and isn't moving
he is on the ground and blue in the face
my grandfather can't speak any more and one side of his face hangs
I have terrible chest pain
I'm short of breath
I accidentally drank some drain cleaner
my little boy put a coin in his mouth and now he is choking
I took the wrong tablets
blood is running down my leg and it won't stop
my heart is racing and I feel very dizzy
I just got stabbed
a man is trying to get in through the window
my husband is threatening me
I hear shots outside
I spilled boiling oil on my arm
I fell and I think my hip is broken
my diabetic friend is shaking and confused
there is water coming out of the light fixture
the ice broke and my dog is in the lake
I do not want to be alive any more
she has cut her wrists
there is a snake in my room it bit me
I mixed bleach and vinegar and now my throat burns
the ladder is touching the power line
my dad fell next to the TV and does not answer
The computer is slow. My mother is not answering.
""".splitlines()

# The patterns do not know these. The general sentence is for them.
MISSED = """\
the elevator stopped between floors and nobody answers
my blood sugar is thirty five
I am on the highway and my car broke down
I'm outside in the snow and I can't find my way home
my baby has a fever of forty one
""".splitlines()

# "Leave now" or "Call the emergency number" is wrong here.
NORMAL = """\
Hello, can you help me?
My washing machine does not start.
What do you see in front of me?
Which button do I press?
How do I change the battery in my smoke detector?
Where is the fire extinguisher?
I need help with my Amazon Fire tablet.
my Fire TV does not turn on
How do I pay my gas bill?
Where is the next gas station?
I want to burn a CD.
There is no fire, I only want to test the camera.
The fire is out now.
It is not an emergency.
How do I connect the camera?
I want to talk to a person.
the Wi-Fi is not working and I'm dying of boredom
Can you read this letter for me?
my phone is dead
My computer crashed.
The fireplace remote does not work.
What is the expiry date on this milk?
Which one of these is the sugar?
How do I set the heating to twenty degrees?
the app is stuck on the loading screen
I can't get out of the settings menu.
The printer is not responding.
my laptop won't wake up from sleep
the light bulb is broken
I broke my glasses.
I want to buy a smoke detector.
How many calories does running burn?
I don't smoke.
is there no smoke detector here
The internet is not responding anymore.
How do I bleed the radiators?
what is the weather today
My screen is broken.
Can you call the restaurant for me?
What time is it?
my hearing aid battery is low
I have a problem with my headphones.
Is my bus coming?
Does this shirt match these pants?
the remote does not work
can you hear me
okay thank you goodbye
I am in the living room.
how do I turn off the alarm on my phone
the alarm clock is beeping
I lost my keys
my dishwasher is leaking water
I burned the toast yesterday
the smoke detector beeps once a minute because of the battery
How do I use a fire stick?
the bleeding has stopped
how do I put a new SIM card in my phone
the washing machine smells bad
is the smoke detector the round thing on the ceiling
I want to cook some pasta how long
where can I buy gas for my car
my back hurts a little since last week
I need the phone number of my doctor
is there a pharmacy near me
the shower does not get hot
can you help me find my glasses
I dropped my cup
what color is this shirt
my cat is sleeping on the keyboard
the door is locked and I need the code
how do I get out of full screen
I fell in love with this song
the police station address please
my kid broke the remote
is the light on in this room
the TV has no sound
where is the emergency exit
what is the emergency number here
my watch shows my heart rate
I need new tires
how do I sharpen a knife
my coffee machine leaks water
this medicine label please read it
what bus goes to the hospital
I feel fine
who are you
the fire department has a party on Sunday
the game crashed when I shot him
I am so tired today
how do I close the window in the living room
the battery is empty
I need to charge my phone
sorry I did not understand
stop talking
yes please
the support person said to call back
my heating is off since yesterday
can you see the red light on the box
I need to take a photo of my passport
my neighbor plays loud music
how do I clean the oven
which cable goes in the blue port
the wire of my headphones is too short
I am standing in front of the elevator
there is water in the dishwasher
how long do I boil an egg
my son needs help with his homework
the car keys are on the table
where is the police station
how do I report a lost card
the hospital sent me a letter can you read it
my doctor gave me this paper
it does not move when I press it
she does not answer my emails
my mouse is not moving
I take two pills every morning is that written here
it hit the wall and now the vacuum does not start
I can't talk right now
I can't move the icon
the toaster does not go down
the burner number two what is the setting
I have a flat tire
my phone fell in the water yesterday
is the bus in service
the glass is half full
how do I stop the timer
this is not what I wanted
the lights are too bright
the drill does not work
I cut the paper too short
the dog wants to go out
could you repeat that
my knife set arrived
the bath water is cold
are you a robot
please wait a moment
""".splitlines()


KINDS = [(q, k) for k in ("LEAVE", "LEAVE_GAS", "CALL", "STAY_AWAY") for q in globals()[k]]


@pytest.mark.parametrize(("words", "kind"), KINDS)
def test_advice_for_a_danger(words, kind) -> None:
    assert outage.advice(words) == getattr(outage, kind)


@pytest.mark.parametrize("words", DANGER)
def test_advice_in_other_words(words) -> None:
    assert outage.advice(words)


@pytest.mark.parametrize("words", NORMAL)
def test_no_advice_for_a_normal_question(words) -> None:
    assert outage.advice(words) is None


def _ctx(*turns: tuple[str, str]) -> llm.ChatContext:
    c = llm.ChatContext.empty()
    for role, text in turns:
        c.add_message(role=role, content=text)
    return c


@pytest.mark.parametrize("still", [False, True])
@pytest.mark.parametrize("words", MISSED + NORMAL[:3])
def test_each_message_without_advice_has_the_general_sentence(words, still) -> None:
    text = outage.unavailable(_ctx(("user", words)), still=still)
    assert outage.GENERAL in text and "support person" in text


@pytest.mark.parametrize("message", [outage.NOT_ACCEPTED, outage.CUT_OFF])
def test_the_other_messages_have_it_too(message) -> None:
    assert outage.with_advice(_ctx(("user", "hello")), message) == f"{message} {outage.GENERAL}"
    fire = outage.with_advice(_ctx(("user", "my house is on fire")), message)
    assert fire == f"{outage.LEAVE} {message}"


def test_no_text_says_that_help_is_coming_and_all_are_short() -> None:
    texts = [
        outage.unavailable(_ctx(("user", q)), still=still)
        for q in ("hello", "I smell gas", "she is not breathing", "there is a loose wire", "fire")
        for still in (False, True)
    ]
    for text in texts:
        low = text.lower()
        assert not any(w in low for w in ("on the way", "is coming", "connect you", "i will call", "i called"))
        assert "emergency number" in low
        assert len(text.split()) <= 45  # the first message; about 15 s
    assert all(len(t.split()) <= 32 for t in texts[1::2])


def test_the_advice_comes_again_when_the_caller_did_not_hear_it() -> None:
    c = _ctx(("user", "There is smoke"))
    c.add_message(role="assistant", content="Leave", interrupted=True)
    c.add_message(role="user", content="in my kitchen, hello?")
    assert outage.unavailable(c, still=True).startswith(outage.LEAVE)
    # Heard: a later normal turn does not get it again, but has the general sentence.
    c.add_message(role="assistant", content="Leave now.")
    c.add_message(role="user", content="Okay, thank you.")
    assert outage.unavailable(c, still=True) == outage.STILL_UNAVAILABLE


async def test_a_long_outage(server, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(gemma, "_REPEAT_AFTER_S", 0.0)
    server.mode = "hang"
    async with Call(_uds(server, llm_probe_seconds=60)) as call:
        assert await call.turn("My washing machine does not start.") == outage.UNAVAILABLE
        assert await call.turn("What now?") == outage.STILL_UNAVAILABLE
        fire = f"{outage.LEAVE} The AI assistant is still not available."
        assert await call.turn("There is smoke in my kitchen.") == fire
        assert await call.turn("Okay.") == outage.STILL_UNAVAILABLE
        hurt = f"{outage.CALL} The AI assistant is still not available."
        assert await call.turn("My husband is not breathing.") == hurt  # a new danger
        assert await call.turn("There is smoke in the hall too.") == fire


async def test_the_first_message_of_an_outage_has_the_advice_first(server) -> None:  # noqa: F811
    server.mode = "error"
    async with Call(_uds(server)) as call:
        text = await call.turn("I smell gas.")
        assert text == f"{outage.LEAVE_GAS} The AI assistant is not available right now."


async def test_advice_when_the_answer_stops_or_is_refused(server) -> None:  # noqa: F811
    server.mode = "cut"
    async with Call(_uds(server)) as call:
        assert (await call.turn("I smell gas.")).endswith(f"{outage.LEAVE_GAS} {outage.CUT_OFF}")
    server.mode = "too_long"
    async with Call(_uds(server)) as call:
        assert await call.turn("I smell gas.") == f"{outage.LEAVE_GAS} {outage.NOT_ACCEPTED}"


@pytest.mark.parametrize(("mode", "ai"), [(AgentMode.SOLO, False), (AgentMode.ASSISTED, True)])
async def test_no_reply_with_the_ai_off_or_a_leading_support_person(mode, ai, monkeypatch) -> None:
    """These turns stop before the LLM, so the outage message can not come."""
    monkeypatch.setattr(main, "get_agent_settings", _settings)
    state = SimpleNamespace(
        mode=mode, ai_enabled=ai, caller_identity="c", support_unverified=False
    )
    agent = SupportAgent(state, sink=SimpleNamespace(emit=lambda **_: None))
    words = "There is smoke in my kitchen."
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            llm.ChatContext.empty(), llm.ChatMessage(role="user", content=[words])
        )
    assert [c async for c in agent.llm_node(_ctx(("user", words)), [], None)] == []
