"""Sentences for tests/test_join_notice.py (#2624), from an independent check.

A fixed list: the rule for a sentence that is not clear is a question to the
caller, so the phrases in join_notice.py need no more cases.
"""

# the caller wants to end the call
END = """
hang up
Hang up please.
please hang up the phone
could you hang up
can you please hang up
hang up the phone now
hang up on him
hang up on that guy
just hang up
okay hang up
I want to hang up
I want you to hang up
I'd like to hang up
I need you to end the call
end the phone call
end my call
finish the call
close the call
close this call
disconnect me
disconnect the call please
I don't know this person. Hang up.
I don't know this person, hang up
I don't recognize him hang up
I don't trust him, end the call
no no no hang up
no hang up
stop hang up
stop, hang up
wait stop the call
stop the phone call
please end this phone call immediately
yes hang up
yes please hang up
yes, please, end the call
hey, hang up now
I have never heard of Dana hang up
never heard of him, hang up
that's the wrong person hang up
this is a stranger end the call
who are you hang up
I didn't ask for this person. End the call.
let's hang up
let's end the call
I said end the call
hang up now please
hang up hang up hang up
agent hang up
assistant please hang up
would you please stop this call
I do not know her please end the call
I don't know them so hang up
I don't know them just hang up
Hang up, please!
Hang up! I don't know them!
End the call, I don't know who that is
I don't know Dana. Please hang up.
I don't know any Dana hang up
I do not know them. hang up
I dont know them hang up
please just end the call
oh my god hang up
God, hang up!
Help! Hang up!
end the call right now
hang it up
hang up right away
hang up at once
hang up now I don't know them
please could you end the call for me
I want to stop the call
I want to end this
end it
stop it hang up
no I don't know them hang up
hang up immediately please
hang up quickly
quick hang up
Hang the phone up
hang up this call
hang up my call
hang up that call
end that call
end call now
end call please
end call I don't know them
stop call
stop calling
terminate the call
I don't want to talk to them hang up
I don't want this person hang up
I don't want them in my call hang up
I don't want to talk to them, hang up
I don't want this, end the call
I don't want to speak with him end the call
not my friend hang up
he is not my supporter hang up
she's a scammer hang up
this is a scam hang up
this is a scam end the call
I am scared hang up
I'm scared, hang up
I don't know who this is, hang up
I don't know who this is. Hang up.
I have no idea who that is hang up
I don't know him or her hang up
I don't know that hang up
I don't know that person hang up
I don't know anyone called Dana, please end the call
no I do not hang up
No, I do not. Hang up.
I do not, hang up
No I don't. Hang up.
No I don't hang up
hanging up
and call
hang app
hang up bitte
""".strip().splitlines()

# possibly
MAYBE = """
cut the call
cut off the call
drop the call
leave the call
I want to leave the call
quit the call
terminate this call
disconnect him
disconnect them please
disconnect that person
get him out of the call
get them off my call
kick him out
kick them off
kick that guy out
get rid of him
get rid of that person
please get rid of her
end call
disconnect
please disconnect
hang up?
end the call?
should we hang up
can we hang up
could we end the call
can I hang up
he's annoying hang up
this is boring end the call
I'm tired hang up
we are done hang up
okay thanks bye hang up
I'm finished, end the call
thank you, hang up
goodbye, hang up
I have to go hang up
I have to go, end the call
that's all hang up
hang up I never heard of her
hang up because I don't know them
hang up he is not my friend
end the call this is not the person I want
stop the call I don't trust him
remove him
remove them from the call
throw him out
kick him
make him leave
send them away
I don't want him here
I don't know them
get out
go away
disconnect I don't know them
I don't know them disconnect
I don't know them end call
I don't know them, end call
I don't know them, disconnect
no disconnect
leave this call please
""".strip().splitlines()

# an ordinary sentence; it must never end the call without a question
OTHER = """
don't hang up
please don't hang up
please do not hang up on me
don't hang up on him
don't you hang up
do not stop the call
don't end this call yet
never end the call
I won't hang up
I can't hang up
I cannot end the call
we shouldn't hang up
he will hang up
if they hang up
when I hang up
when you hang up
before you hang up
before we hang up
before we end the call
after we hang up tell me
after I hang up
after you hang up
should I hang up
should I hang up now
do I hang up
do I have to hang up
how can I hang up
how can you hang up
how do you hang up
how to hang up
why did you hang up
why did they hang up
why would you hang up
are you going to hang up
did you hang up
did you hang up on him
did he end the call
who hung up
he always hang up
my mother said to hang up
I told him to hang up
I was about to hang up
I'm going to hang up my jacket
hang up the coat
hang up the towel please
please hang up the picture
can you hang up the picture
can you help me hang up this picture
I need to hang up the laundry
I want to hang up my clothes
where do I hang up the towel
I don't know how to hang up
I don't know how to hang up the phone
I don't know where to hang up
I don't know if I can hang up
I don't want you to hang up
I don't want to end the call
I don't trust you to hang up
let me hang up my coat
I'll hang up later
I'll hang up
you can hang up later
you can hang up
they can hang up
let's not hang up
let's not end the call
not yet hang up
wait before you end the call
is this the end of the call
at the end of the call
the button says hang up
which key is hang up
where is hang up
what does hang up mean
what is hang up
the big red one is hang up
the phone has a hook to hang up
press the red key to end the call
does this button end the call
the top one, hang up
the left button is hang up
don't stop the call I need help
I am not going to hang up
please stay and don't hang up
hold on don't hang up
no don't hang up
no no don't end the call
nobody should hang up
without hang up
I don't know, don't hang up
I don't know them but don't hang up
I don't know them but do not end the call
I know them don't hang up
I know them, do not hang up
the line is long
stop the water
stop the timer
stop the video
close the door
close the line of the zipper
cut the bread
cut the red wire
disconnect the cable
disconnect it
disconnect the printer
unplug it
drop it in the box
leave it there
quit the app
close the app
kick the ball
get it out of the box
get that off the shelf
get rid of the box
get rid of that
throw it out
I missed the call
answer the call
who is on the call
stop the bus
finish the job
the call is good
I hope they don't end the call
I hope you don't hang up
it tends to end the call
sometimes phones hang up
My phone keeps trying to end the call
the old phone would hang up
please don't let them hang up
please never hang up
try not to hang up
I try to hang up
don't just hang up
don't ever hang up
do not please hang up
don't, please, hang up
you must not hang up
you shouldn't just hang up
I don't want them to hang up
I don't know who can hang up
I don't know what to say when people hang up
I don't know which one is hang up
my kids hang up
my kids hang up the phone
the kids hang up
Dana hang up the coat
robots hang up
he may hang up
he could hang up
she can hang up
he can't just hang up
the clip that hang up
did the call end
""".strip().splitlines()
