# Trades Autopilot

Standalone pilot for US home-service businesses such as plumbers and HVAC. It does two things:

1. **Missed call to booking.** When a call isn't answered, the caller gets a text and books a visit by replying with a number.
2. **Review requests.** When the owner marks a job done, the customer gets the Google review link and a request for an honest review.

It shares no code, database or accounts with any other project. It is one Python program with one SQLite file.

## Try it

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python run.py
```

Open http://localhost:8100/simulator. It tells the story step by step on two phones, for presenting to clients. No real
texts are sent. Add a prospect's name to the address to use it everywhere: `/simulator?for=Cool Air HVAC`. You can also type
on either phone at any point.

Run the tests with `.venv\Scripts\python runtests.py`.

## Online demo

`render.yaml` puts the simulator online on Render's free plan, behind a password. Render generates the password: open the service, then Environment, then `ADMIN_PASSWORD`. After 15 quiet minutes it sleeps, so open it a minute before showing it to someone. Demo data resets each time it sleeps. This setup is for demos only.

## Real texts through Twilio

`render.live.yaml` sets up a second service that uses Twilio. Before carrier approval, texts to US phones are blocked, but
Twilio's **Virtual Phone** (Console > Messaging > Virtual Phone) works without registration. Text the Twilio number from it
to play the customer: you get open times, can book, and get the review request. It can't make calls, so the missed call
itself has to be tested with a real phone once the number is approved.

## What people can text

| Customer | Result |
| --- | --- |
| `1`, `2`, `3` | Books that time |
| `MORE`, or words like "Thursday afternoon" | Shows other times |
| `CHANGE` / `X` | Moves / calls off the visit |
| `STOP` | No more texts. Twilio also treats `CANCEL` this way, so our texts never ask for it |
| Anything else | Passed to the owner |

| Owner | Result |
| --- | --- |
| `DONE 12` or `Y` | Job finished, review request goes out |
| `NO 12` | Visit didn't happen, no review request |
| `DONE 305-555-0123 Maria` | Review request for a job we didn't book |
| `LIST` | Next visits |
| `BLOCK FRI`, `BLOCK FRI 2PM` | No bookings then |

## Go live with a client

1. Host this on a server that is always on, with a disk that survives restarts, and run **one** copy only. Fill in `.env` from `.env.example` with `SMS_PROVIDER=twilio`.
2. Add the business, then register it for A2P 10DLC (see below). Attach the number to the approved campaign. Texts to US numbers are blocked until this is approved.
3. On the Twilio number, set these, all as HTTP POST:
   - A call comes in: `PUBLIC_URL/twilio/voice`
   - Call status changes: `PUBLIC_URL/twilio/call-status`
   - A message comes in: `PUBLIC_URL/twilio/sms`
   - If the number is in a Messaging Service, choose "Defer to sender's webhook" there.
4. Check the business's hours and Google review link in the dashboard.
5. Choose how calls arrive:
   - **Keep their number:** ask their phone company for forwarding *when unanswered and when busy* to the Twilio number. Check that the caller's own number is passed on, not the owner's.
   - **Ring the cell first:** customers call the Twilio number. The owner presses 1 to answer, so voicemail doesn't count as answered.
6. Test with a real cell phone: miss a call, book, text `DONE`, and check the review link opens the right business.
7. Point a monitor at `PUBLIC_URL/health`, and back up the database file daily.

## Carrier registration

The **Registration** page writes the answers for each client from their settings and real texts, and lists what is missing.

- **Automatic text is the default.** The caller hears that a text is coming, and it is sent without asking. Twilio asks for people to agree before the first text, so it may refuse this. Get the lawyer's answer before submitting.
- **The fallback is press 1.** In Settings, choose "Ask the caller to press 1". The answers and public pages always describe the current setting, so register again or update the campaign if you change it.
- **Public pages:** `/p/<business>/privacy`, `/terms` and `/texting` appear once the registration details are filled in. Twilio asks for the terms to be on the same domain as the client's website, so copying them there is safer. Then enter those links in Settings.
- **Whose Twilio account:** for the first pilot, the simplest route is the client's own account, registered as a direct customer. Registering clients under your own account means first getting approved by Twilio as an "ISV Reseller or Partner".
- **Jobs we didn't book:** the client must ask the customer before texting `DONE 305-555-0123 Maria`. The wording is on the `/texting` page.
- **Deletion requests:** open the customer in the dashboard and choose "Erase this customer". An opt-out is kept. Also delete their texts in Twilio and in any backups.

## Limits of the pilot

- It does not read the owner's calendar. Jobs booked elsewhere must be blocked with `BLOCK` or in the dashboard.
- One visit at a time per business, so no multiple crews yet.
- Landlines can't get texts. When Twilio reports that, the owner is told to call back.
- A text whose delivery is uncertain, for example after a timeout, is never resent. The owner is told to call instead.
- Have a US telecom lawyer check the texts and the consent approach before selling this.
