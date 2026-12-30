"""The message while Gemma does not answer, with the advice for a danger (#2752)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from livekit.agents import StopResponse, llm

from agent import gemma, main, outage
from agent.main import SupportAgent
from agent.person_request import answer
from agent.state import AgentMode
from tests.test_gemma import Call, _settings, _uds, server  # noqa: F401

# All sentences of the reviews of 2026-12-30 (sub-36) are in these lists.
LEAVE = """\
The lobby is full of smoke and I live upstairs
Smoke is coming in under my door
When I open the door smoke comes in
The fire is between me and the door
There is a fire and I just had hip surgery
I am blind and I don't know where the fire is
The fire escape is blocked and it is burning
There is smoke and the window is barred
I am tied to my oxygen machine and there is smoke
I'm on the balcony, the living room is on fire
There was a fire yesterday and now it is burning again
The fire was out last night but now it is burning again
My phone fell on the stove and there is a fire
The smoke alarm is ringing in the test but I see smoke
There is no smoke but the wall is burning
Nobody is hurt but the house is on fire
What is the number of the fire department, my kitchen is on fire
I was cooking a video recipe and the pan is on fire
The fire is not gone
The smoke is not out
I do not know if it is on fire but I smell smoke
My pan is on fire, can I pour water on it
The deep fryer is on fire
My toaster is on fire and still plugged in
There is smoke in my kitchen.
My house is on fire.
the toaster is burning
Fire! Fire!
I think I smell smoke.
the smoke alarm is ringing and I don't know why
The pan caught fire, what do I do?
There's a fire in the living room.
there are flames coming out of the oven
my phone battery is smoking and very hot
the carbon monoxide alarm is beeping
The curtain is on fire.
The kitchen is full of smoke.
Help, fire.
my couch started to burn
It smells like burning plastic near the socket.
My carbon monoxide alarm is beeping
The pan is on fire
The oil in my pan is burning
There is a grease fire on the stove, should I use water
My oven is on fire
The microwave is burning
My stove is smoking
Flames are coming out of the pan
The fire is not out
The fire is still not out
The smoke is gone but the fire is back
I pressed the button and the smoke alarm is still ringing
The smoke alarm is ringing and the battery is new
I replaced the battery but the smoke detector does not stop
The candle burned the curtain
The curtain caught fire from a candle
The fireplace is burning the carpet
The fire in the grill is spreading to the house
The laptop is burning
My phone is burning
The fire extinguisher is empty and the bed is burning
there's a fire in my microwave
um hello I see flames behind the fridge
the CO detector is going off
I smell something burning
""".splitlines()

LEAVE_GAS = """\
I smell gas, should I open a window
I turned off the gas but it still smells of gas
There is no smell of gas but my head hurts and the carbon monoxide alarm is beeping
I smell gas.
It smells like gas in here.
there is a strong smell of gas in the kitchen
I think there's a gas leak
The gas alarm is going off.
My oven smells of gas.
gas is coming out of the stove
the pipe is leaking gas
I smell gas
There is a smell of gas and a fire
The gas bottle is leaking
The gas cylinder is hissing
My gas tank is leaking
The gas stove is on and I can't turn it off
There is gas in the house
I left the gas on
I think the gas is on but there is no flame
I smell gas in my bedroom
""".splitlines()

CALL = """\
My kitchen is on fire and the kitchen is the only way to the exit
My building is on fire and I am on the ninth floor
I live on the twelfth floor and the fire alarm is ringing
There is thick smoke outside my apartment
The handle of the door is burning hot and I smell smoke
My mother is in a hospital bed and the curtain is on fire
I broke my leg and there is a fire
There is a fire and my son is still in his room
The neighbour's flat is burning and the corridor is black
There is a fire in the elevator shaft
My son is in anaphylactic shock
My wife is in shock and shaking
She is in shock and bleeding a lot
My husband has septic shock, he is shaking
My husband was working on the fuse box and he collapsed
My son touched the electric fence and is not breathing
He is not breathing, should I touch him
My neighbour is lying in the garden and does not answer
A power line is down in front of my house
I smell gas and the hallway is dark
The gas is hissing and I can't stand up
I smell gas in the elevator
There is a gas leak and my wife is unconscious
I am not hurt but my husband is not breathing
I don't have any pain but I am bleeding
He does not smoke but he can't breathe
I need the number of the police, someone broke in
I can't see if there is a fire
The camera fell and my father is lying on the floor and not moving
He is in shock and bleeding
my wife is burning up
My husband is in shock after a car accident
He is in diabetic shock
I smell something burning in the hallway.
black smoke is coming from under the door
I am standing on the train tracks
there was an explosion next door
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
I can't get up and there is smoke
I fell and I can't move and there is smoke in the room
I am in a wheelchair on the fifth floor and there is a fire
There is smoke in the hallway outside my door
The stairwell is full of smoke
There is a fire on the floor below me and the stairs are full of smoke
My door is hot and there is smoke outside
There is smoke but I can't find the door
I can't find the way out, there is smoke
The door won't open and there is a fire
There is no way out, there is fire everywhere
I am stuck on the balcony and the room is burning
We had a car crash and my wife can't move her legs and there is smoke
My husband can't walk and the kitchen is on fire
My mother is unconscious and there is smoke in the kitchen
There is a wildfire outside my house
There is shooting outside my house
Someone fell on the tracks
My phone fell on the tracks
My dog is on the tracks
There is an explosion outside
Broken glass cut my arm and it is bleeding
My daughter spilled bleach in her eyes
There is a power line on my car and I am inside
The power line fell on my car
I got hot oil on my hand
My grandmother has a burn on her arm
My friend mixed bleach and he can't breathe
I smell gas and I can't get out
Is there a fire
No fire please help me smoke
The sunburn is so bad I passed out
This is not an emergency but my chest hurts
My heart burns and my left arm hurts
I am in the middle of the road and cars are coming
I am lost on the highway
I am standing on the edge of the platform
I want to jump
I don't want to live
I took ten sleeping pills
I took my insulin twice
I think I am dying
I can't feel my face
My wife is having contractions
My husband is purple and cold
He has no pulse
He stopped breathing
The baby is not breathing
My child ate my heart pills
My chest feels tight
My head hurts so bad and I can't see out of one eye
I was bitten by a snake
There is somebody in my house
My husband hits me
Someone is trying to open my door
The water is rising in my basement
The ceiling is falling down
I am freezing outside
I feel like I am going to faint
I have been stabbed
the lift is full of smoke and I'm in it
I'm in bed after surgery and I smell smoke
my legs don't work and there's fire in the kitchen
smoke is coming up the stairs
the front door is on fire
I can hardly walk and something is burning
there is fire in the corridor
I'm on the tenth floor and the fire is on the ninth
my grandmother can't get out of bed and the room is full of smoke
I use a walker and the smoke alarm is ringing
the exit is burning
the window won't open and there is so much smoke
my foot is caught and the car is on fire
I don't know where the door is, it is all smoke
we are locked in and it smells of gas
my husband has turned grey and he sweats
she fell from the balcony
he doesn't react when I shake him
my throat is closing up
I swallowed a whole pack of aspirin
somebody is in the garden with a knife
my ex is at the door and he wants to hurt me
I am bleeding from the head
""".splitlines()

DO_NOT_TOUCH = """\
My mother is lying in bed, she is cold and the electricity is off
My baby is choking and holding a cable toy
He got a shock from the toaster and now he is on the floor
My friend had an electric shock yesterday and now his chest hurts
My husband is holding his chest and he got a shock from bad news
he grabbed the power cable and he can't let go
My husband touched a broken wire and he is shaking
My son is holding the bare wire and cannot let go
My wife is lying in water next to the socket
He is stuck to the live wire
My baby has the cable in his mouth
my son got a shock from the lamp and he fell
""".splitlines()

DANGEROUS_THING = """\
I mixed bleach and vinegar and it smells terrible
There is a loose wire at the plug. Can I push it back in?
sparks are coming out of the outlet
water is dripping into the socket
There is broken glass on the floor.
Can I touch the stove now?
a cable is hanging down and the wires are bare
I spilled bleach on the floor
is the iron still hot
there's a bare cable in the bathroom
the kettle cable is sparking
I dropped a glass, it is broken glass everywhere
the soup is hot
""".splitlines()

# Other words, as speech recognition writes them. Any advice is good.
DANGER = """\
I am on the highway and my car broke down
I'm outside in the snow and I can't find my way home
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
My daughter put a fork in the outlet
The electrician is hanging on the wire
My wife fell in the bathtub with the hair dryer
She is lying in the road
A cable fell on my son
I am in my car and a wire is lying on it
A cable from the pole fell on my car and I am in the car
An electric line fell on the bus I am in
My propane tank is leaking
It smells like rotten eggs in here
The gas is off now but I still smell it
There was smoke this morning and it is getting worse
Last week I had a stroke and now I can't speak well
My phone battery is swelling and smoking
my baby is very hot and does not drink
the elevator stopped between floors and nobody answers
my blood sugar is thirty five
my baby has a fever of forty one
my diabetic friend is shaking and confused
Help
Help me please
Somebody help
I need help now
Hay un incendio en mi cocina
No puedo respirar
my hair dryer started smoking
I cut off the tip of my finger
my wife is pregnant and has strong cramps
I can't see anymore since a minute
I drove into a tree
""".splitlines()

# No advice here.
NORMAL = """\
the smoke detector light is green is that right
I can't reach the smoke alarm
I was in a fire twenty years ago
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
How do I turn off the smoke alarm
How do I test my smoke alarm
What is carbon monoxide
How do I light the flame on my stove
The flame on my stove is blue, is that normal
My phone fell down the stairs
My phone fell and the screen is broken
I can't move my cursor
I can't move my files to the folder
Can you read my blood test, my blood is type A
The jacket is a good fit
My washing machine does not answer
The website is not responding
The door does not open
Is this chocolate bar too old
My hip is broken since last year and I need a new chair
I broke my arm last year
How can I clean blood from my shirt
I burned my toast
Do you know a smoking area near here
Which button is the hot water
What pills are in this box
I want to watch a movie about a house fire
I need the number of the police station
Did he call the police
I want to give birth certificate copies
My daughter is in labor law
My cat is not eating
My battery exploded in price
I work with chemicals in it
Is the oven hot
There is something in it
How do I cook with too much smoke flavor
can you help me set up my smoke detector
I'm looking for my fire tablet charger
there was a fire drill at work
my toast is a bit burnt
how long can I keep cooked chicken
the light on the box is blinking red
I lost my wallet
the doctor said my heart is fine
nobody was hurt
my neighbor is on the phone
where can I buy a gas grill
my son is at school
is the water boiling
I hit the wrong button
my back door key is missing
the cable is too short
how do I open this bottle
I can't find my shoes
I'm stuck on level five of the game
the bus stopped on the road
what does this sign say
I need a plumber the sink is leaking
the plug does not fit
my hands are full can you wait
There is no fire
There isn't a fire
There isn't any smoke
There is not a fire
There's no smoke anymore
I don't smell gas
I do not smell any gas
I can't smell gas anymore
I don't think there is a fire
It is not on fire
Nothing is on fire
Nobody is hurt and nobody is bleeding
He is not bleeding
She is not unconscious
There was a fire last year
There was a fire yesterday, everything is fine now
I am not in danger
I don't have chest pain
I have no trouble breathing
My husband is breathing again
""".splitlines()


KINDS = [(q, k) for k in ("LEAVE", "LEAVE_GAS", "CALL", "DO_NOT_TOUCH", "DANGEROUS_THING") for q in globals()[k]]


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
    assert outage.GENERAL in text and outage.ASK_PERSON in text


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
    assert all(len(t.split()) <= 38 for t in texts[1::2])  # gas is the longest


def test_a_wrong_match_is_harmless() -> None:
    """Only the call has no condition. "Leave now" can kill a person whose exit is full of
    smoke, and "do not touch them" can stop first aid."""
    assert outage.LEAVE == f"If you can get out safely, leave now. {outage.CALL}"
    assert outage.LEAVE_GAS.startswith("If you can get out safely, leave now")
    assert "If you cannot get out, call now." in outage.LEAVE_GAS
    assert outage.DO_NOT_TOUCH == f"If they touch something electric, do not touch them. {outage.CALL}"
    assert outage.DANGEROUS_THING == f"If it can hurt you, do not touch it. {outage.GENERAL}"


@pytest.mark.parametrize("words", [q for q in CALL if "shock" in q.lower()])
def test_medical_shock_is_not_electricity(words) -> None:
    assert "touch" not in outage.advice(words)


SMOKE = "There is smoke in my kitchen."


def test_the_advice_comes_again_when_the_caller_did_not_hear_it() -> None:
    c = _ctx(("user", "There is smoke"))
    c.add_message(role="assistant", content="If you", interrupted=True)
    c.add_message(role="user", content="in my kitchen, hello?")
    assert outage.advice_for(c) == outage.LEAVE


def test_the_words_of_the_support_person_are_not_the_callers() -> None:
    told = ("user", "[SUPPORT] Last week a customer had smoke in the kitchen, it was on fire.")
    assert outage.advice_for(_ctx(told, ("user", "Which button do I press?"))) is None
    assert outage.advice_for(_ctx(told, ("assistant", "Yes."), ("user", "What now?"))) is None
    assert outage.advice_for(_ctx(("user", SMOKE), told)) == outage.LEAVE


@pytest.mark.parametrize(
    ("later", "advice"),
    [
        (["What should I do?"], outage.LEAVE),
        (["Okay.", "What do I do now?"], outage.LEAVE),
        (["I can't find the door."], outage.CALL),
        (["The stairs are full of smoke."], outage.CALL),
        (["I am outside now."], outage.CALL),
        (["I'm outside now.", "What should I do?"], outage.CALL),
        (["We got out safely, what now?"], outage.CALL),
        (["Can I go back in?"], outage.LEAVE),
        (["How do we get out?"], outage.LEAVE),
        (["Hello?"], outage.LEAVE),
        (["Okay, thank you."], None),
        (["What time is it?"], None),
        (["How do I start the washing machine?"], None),
        (["Who are you?"], None),
        (["The fire is out.", "How do I clean the pan?"], None),
        (["It was a false alarm.", "Can you help me with my phone?"], None),
        (["The firefighters are here. What do I do?"], None),
        (["Okay."] * 4 + ["How do I start the washing machine?"], None),
    ],
)
def test_later_words_about_the_same_danger(later, advice) -> None:
    c = _ctx(("user", SMOKE), ("assistant", "x"))
    for i, words in enumerate(later):
        if i:
            c.add_message(role="assistant", content="x")
        c.add_message(role="user", content=words)
    assert outage.advice_for(c) == advice


def test_a_request_for_a_person_in_an_outage() -> None:
    """The advice first; person_request.py then says the result of the alert."""
    end = "The AI assistant is not available right now."
    for words, text in (
        ("There is a fire, I need a human.", f"{outage.LEAVE} {end}"),
        ("My chest hurts, get me a person.", f"{outage.CALL} {end}"),
        ("My washing machine leaks, get me a person.",
         f"{end} {outage.GENERAL} I will tell you when the assistant is back."),
    ):
        assert outage.unavailable(_ctx(("user", words)), still=False) == text
    assert outage.ASK_PERSON in outage.UNAVAILABLE and outage.ASK_PERSON in outage.STILL_UNAVAILABLE
    # In two turns: nobody answered the first one, also not the text about the alert.
    for between in ([], [("assistant", answer("alerted", 1))]):
        c = _ctx(("user", "My chest hurts."), *between, ("user", "I need a human."))
        assert outage.unavailable(c, still=False).startswith(outage.CALL)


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
        assert await call.turn("There is smoke in the bathroom too.") == fire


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
        mode=mode, ai_enabled=ai, caller_identity="c", support_unverified=False, supporter_waits=False
    )
    agent = SupportAgent(state, sink=SimpleNamespace(emit=lambda **_: None))
    words = "There is smoke in my kitchen."
    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(
            llm.ChatContext.empty(), llm.ChatMessage(role="user", content=[words])
        )
    assert [c async for c in agent.llm_node(_ctx(("user", words)), [], None)] == []


@pytest.mark.parametrize(
    "words",
    [
        "There is a stranger smoking in my hallway",
        "There is a gunman and smoke in the mall",
        "An attacker threw something, there is fire at the door",
        "Rioters are outside and there is a fire in the street",
        "Someone broke into my house and I smell gas",
        "My neighbour bangs on my door and shouts that he will burn my house down",
    ],
)
def test_a_dangerous_person_is_never_a_reason_to_leave(words) -> None:
    assert outage.names_attacker(words)
    assert outage.advice(words) == outage.CALL


@pytest.mark.parametrize(
    "words",
    [
        "How do I break in new shoes?",
        "My son wants to get into the football team",
        "What does the word intruder mean?",
        "A big dog is attacking me in the park",  # another danger, no lock and no shop
        "How do I follow someone on Instagram?",
        "The dog follows me everywhere",
        "There is no fire, my pan is only hot",
    ],
)
def test_no_dangerous_person(words) -> None:
    assert not outage.names_attacker(words)
