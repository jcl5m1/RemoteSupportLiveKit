# Phone test against production

This runbook tells a tester how to test the Android app against production
(https://remotesupport.lgitech.net). A tester needs no LiveKit keys. The
backend makes the LiveKit tokens for each participant.

## What you need

- One Android phone (Android 7 or later) with a 64-bit ARM CPU
  (arm64-v8a). All current phones have one. Phones that run only 32-bit
  code (armeabi-v7a) are not supported: there is no APK for them.
- One computer with Chrome.
- The APK. Get it from the GitHub Releases page (see "Android builds"
  below):
  - Release build (the app for the code on production):
    https://github.com/jcl5m1/RemoteSupportLiveKit/releases/latest/download/remotesupport.apk
  - Latest build (the newest app code on main):
    https://github.com/jcl5m1/RemoteSupportLiveKit/releases/download/android-latest/remotesupport-latest.apk
  - These APKs are for phones (arm64-v8a). For the Android emulator
    (x86_64), use `remotesupport-x86_64.apk` (release) or
    `remotesupport-latest-x86_64.apk` (android-latest).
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

1. On the phone, open one of the APK links above.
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
7. The caller hears the name of the supporter and, without sign-in, "Not verified".
   Make sure that each side sees and hears the other side.
8. Do not tap **Record** unless you must test recording. Recording uses
   LiveKit Cloud egress quota.
9. Hang up on both sides.

## Test B: support session (two phones)

The support side can also be a browser: open `/livekit/?join=` and type a name and
the code. Then skip steps 1 and 2.

1. Support phone: open the app. Tap **Remote support session**, then
   **I'm support**.
2. Type your name. The sign-in is optional. To test it, tap **Sign in with
   Google** and select your `lgitech.net` account.
3. Caller phone: open the app. Tap **Remote support session**, then
   **I need help**. Type a name. Tap **Continue**.
4. The caller phone shows a 6-character code and a QR code.
5. Caller phone: read the consent text. Tap **Agree and join**.
   This step starts the AI agent.
6. Support phone: type the code (or tap **Scan QR code**). Tap **Join call**.
   The QR scanner uses the ML Kit barcode model from Google Play services.
   Play services downloads the model after the install. Until then the
   scanner finds no code. Then type the code.
7. Make sure that each side sees and hears the other side.
8. Say "Hang up" on the caller phone. The call ends on both sides.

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

## Android builds

All builds are on https://github.com/jcl5m1/RemoteSupportLiveKit/releases.
The workflow `.github/workflows/android-build.yml` makes them (#2409).

| Name | What it is | Stable link |
|------|------------|-------------|
| Release build | The build of the commit on production. GitHub shows it as "Latest". | https://github.com/jcl5m1/RemoteSupportLiveKit/releases/latest |
| Latest build | The newest build from main. Prerelease `android-latest`. | https://github.com/jcl5m1/RemoteSupportLiveKit/releases/tag/android-latest |
| Each build | Prerelease `android-YYMMDD_HHMMSS` (build time in UTC). | The Releases page |

- Each push to main that changes `mobile/` starts a build. The build makes
  the prerelease `android-YYMMDD_HHMMSS` and moves `android-latest` to it.
- Each build has one APK per ABI (#2478):

  | Asset | Asset on `android-latest` | ABI | For |
  |-------|---------------------------|-----|-----|
  | `remotesupport.apk` | `remotesupport-latest.apk` | arm64-v8a | Phones |
  | `remotesupport-x86_64.apk` | `remotesupport-latest-x86_64.apk` | x86_64 | Android emulator |

  There is no armeabi-v7a APK and no universal APK. The universal APK was
  112 MB.
- The release notes give the commit, the signing key, and the size,
  versionCode and SHA-256 of each APK. The app version name is
  `YYMMDD_HHMMSS`.
- The versionCode is the build time in minutes since 1970 plus an ABI
  offset from Flutter: arm64-v8a +2000, x86_64 +4000. Thus each new APK
  installs over an older build, also over the older universal APKs.
- Size: the native libraries in the APK are compressed. Android extracts
  them at install time, so the installed app is larger than the APK. The
  Dart code is obfuscated. The workflow keeps the Dart symbols as the
  artifact `android-debug-symbols-<version>` (90 days) for
  `flutter symbolize`.
- `scripts/deploy-backend-gcp.sh backend` writes the deployed commit to
  `deployed-backend.txt` in the deploy folder on the VM. Then it starts the
  workflow with `release=true` for that commit. The build of the same
  `mobile/` tree becomes the release. If that tree has no build, the
  workflow builds it first.
- To mark a release by hand:
  `gh workflow run android-build.yml -f commit=<sha> -f release=true`.
- The workflow keeps the newest 10 prereleases. It never deletes the release.
- All APKs use production by default (`mobile/lib/main.dart`).

### Signing

The workflow reads the release key from the secrets of the GitHub
environment `android-release`. Only main can use this environment.

| Secret | Value |
|--------|-------|
| `ANDROID_KEYSTORE_B64` | base64 of `remotesupport-release.keystore` |
| `ANDROID_KEYSTORE_PASSWORD` | `storePassword` from `key.properties` |
| `ANDROID_KEY_ALIAS` | `keyAlias` from `key.properties` |
| `ANDROID_KEY_PASSWORD` | `keyPassword` from `key.properties` |
| `GOOGLE_SERVICES_JSON_B64` | base64 of `mobile/android/app/google-services.json` |

If the key secrets are not set, the APK is debug-signed. The release notes
then say "debug-signed". Android cannot update a release-signed app with a
debug-signed APK. Uninstall the app first. If `GOOGLE_SERVICES_JSON_B64` is
not set, the build uses a placeholder Firebase config, and Google sign-in
does not work. The release notes say this too.

The release key is in `mobile/android/remotesupport-release.keystore` with
`mobile/android/key.properties` on gx10. Both files are gitignored. Do not
commit them and do not share them.
