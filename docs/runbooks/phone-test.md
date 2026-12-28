# Phone test against production

This runbook tells a tester how to test the Android app against production
(https://remotesupport.lgitech.net). A tester needs no LiveKit keys. The
backend makes the LiveKit tokens for each participant.

## What you need

- One Android phone (Android 7 or later).
- One computer with Chrome.
- The test APK:
  https://agents.lgitech.net/agents/ci-remotesupportlivekit/76e7a96a4c3e0df6/files/phone-test/remotesupport-prod.apk
- For test B only: a Google account in the `lgitech.net` domain.

## Two tests

| Test | Phone side | Other side | Sign-in | AI agent |
|------|------------|------------|---------|----------|
| A. Open meeting | App home screen | Chrome | None | No |
| B. Support session | App, "I need help" | A second phone with the app, "I'm support" | `lgitech.net` Google account on the support phone | Yes |

Do test A first. Test A uses no AI agent.

Test B starts the AI agent when the caller agrees to recording. The AI agent
uses LiveKit Cloud inference quota. Get approval from the project owner
before you do test B.

## Install the APK

1. On the phone, open the APK link above.
2. Download the file.
3. Open the file. If Android asks, let the browser install unknown apps.
4. Tap **Install**.
5. If an older "Remote Support" app is on the phone with a different
   signature, uninstall it first.

## Test A: open meeting (phone and browser)

1. On the phone, open **Remote Support**. The home screen is the meeting
   lobby.
2. Type your name.
3. Type a meeting code, for example `team-phonetest-01`. Use only lowercase
   letters, digits and `-` (3 to 64 characters).
4. Tap **Start meeting** (or **Join now**). Allow the camera and the microphone.
5. On the computer, open
   `https://remotesupport.lgitech.net/livekit/?call=team-phonetest-01`
   in Chrome. Use the same code.
6. Type a name and join. Allow the camera and the microphone.
7. Make sure that each side sees and hears the other side.
8. Do not tap **Record** unless you must test recording. Recording uses
   LiveKit Cloud egress quota.
9. Hang up on both sides.

## Test B: support session (two phones)

The browser cannot be the support side for a code from the phone. The web
client joins a support session only by its session ID
(`/livekit/join/<session_id>`). The phone caller shows only a 6-character
code. Thus test B needs two phones.

1. Support phone: open the app. Tap **Remote support session**, then
   **I'm support**.
2. Tap **Continue with Google**. Select your `lgitech.net` account.
   The backend accepts only `lgitech.net` accounts.
3. Caller phone: open the app. Tap **Remote support session**, then
   **I need help**, then **Continue**.
4. The caller phone shows a 6-character code and a QR code.
5. Caller phone: read the consent text. Tap **I agree — start the call**.
   This step starts the AI agent.
6. Support phone: type the code (or tap **Scan QR code**). Tap **Join call**.
7. Make sure that each side sees and hears the other side.
8. End the call on both phones.

## If Google sign-in fails

Google sign-in on Android works only when the SHA-1 of the APK signing key
is registered for `net.lgitech.remotesupport` in Firebase project
`hermes-458420`. The test APK uses the release key. Its SHA-1 is
`57:72:BF:93:7E:F1:D1:C6:80:C0:85:D0:E8:CB:FC:3F:6E:81:52:CC`.

To register it (project owner only):

1. Open https://console.firebase.google.com/project/hermes-458420/settings/general
2. Under **Your apps**, select the Android app `net.lgitech.remotesupport`.
   If it is not there, click **Add app**, then **Android**, and type that
   package name.
3. Click **Add fingerprint**. Paste the SHA-1 above. Click **Save**.
4. Wait 5 minutes. Try the sign-in again. Usually no new APK is necessary.
5. If the sign-in still fails, download the new `google-services.json`, put
   it in `mobile/android/app/`, and build the APK again.

Test A does not use Google sign-in.

## Build the APK

The APK of 2026-12-28 was built from `mobile/` at commit `497382f` with
`flutter build apk --release` (SHA-256 of the APK:
`d1d7d0f2dd6e3fd7f606242eafb7f4e5cbea0f27b90f5ce81b3ed74aa9b2a5df`). The
app uses production by default (`mobile/lib/main.dart`). The release key is
in `mobile/android/remotesupport-release.keystore` with
`mobile/android/key.properties`. Both files are gitignored. Do not commit
them and do not share them.
