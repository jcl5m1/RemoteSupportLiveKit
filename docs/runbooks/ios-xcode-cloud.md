# iOS build and TestFlight on Xcode Cloud

Work item #2405. This runbook tells how the Flutter app in `mobile/` builds
for iOS on Xcode Cloud and goes to TestFlight. The agents work on Linux
(gx10). They have no Mac. Xcode Cloud does the build on Apple's Macs.

Status (2026-12-28): the repo is ready for Xcode Cloud. The Apple and
Firebase setup is not done. Some steps need the user (section "Steps for
the user").

## App facts

| Item | Value |
|------|-------|
| Bundle ID | `net.lgitech.remotesupport` (the same as the Android application ID) |
| Display name | Remote Support |
| Apple team | `V8GWHMBU83` (the same team as Placeframe Nav) |
| Signing | Automatic. Xcode Cloud manages the certificates and profiles. |
| Minimum iOS | 15.0 (Podfile, project, `AppFrameworkInfo.plist`) |
| iOS plugins | CocoaPods (`mobile/ios/Podfile`). Swift Package Manager is off in `pubspec.yaml`. |
| Flutter | 3.47.9 (the same as `scripts/testenv/flutter.sh`) |
| Xcode Cloud project path | `mobile/ios/Runner.xcworkspace` |
| Scheme | `Runner` |
| Firebase project | `hermes-458420` (Google sign-in for the support role) |

## What is done (in the repo)

- `mobile/ios/ci_scripts/ci_post_clone.sh`. Xcode Cloud runs this script
  after the clone. Xcode Cloud finds it only in `ci_scripts/` next to
  `Runner.xcworkspace`. The script does these steps:
  1. It installs Flutter 3.47.9 (`git clone --depth 1`).
  2. It runs `flutter precache --ios`, `flutter pub get` and
     `flutter build ios --config-only --release --no-codesign`.
  3. It writes `Runner/GoogleService-Info.plist` and
     `Flutter/Firebase.xcconfig` from the secret workflow variable
     `GOOGLE_SERVICE_INFO_PLIST_B64`. It stops if the plist has a different
     bundle ID. If the variable is not set, the build continues without
     Google sign-in.
  4. It runs `pod install` (it installs CocoaPods with Homebrew if
     necessary).
- `Flutter/Debug.xcconfig` and `Flutter/Release.xcconfig` include the Pods
  configuration and the optional `Firebase.xcconfig`.
- `Info.plist`:
  - A second URL scheme `$(GOOGLE_REVERSED_CLIENT_ID)` for the Google
    sign-in callback. The value comes from `Firebase.xcconfig`.
  - `ITSAppUsesNonExemptEncryption = false`. The app uses only standard
    encryption (HTTPS, WebRTC DTLS and SRTP). TestFlight then does not ask
    the export compliance question for each build.
- The Runner target has a build phase "Copy GoogleService-Info.plist". It
  copies the plist into the app when the file exists. Thus a build without
  the file does not fail.
- `DEVELOPMENT_TEAM = V8GWHMBU83` on the Runner target.
- `mobile/ios/.gitignore` ignores `Runner/GoogleService-Info.plist` and
  `Flutter/Firebase.xcconfig`.

## Firebase config: how it is kept

The Android file `mobile/android/app/google-services.json` is not in git.
The root `.gitignore` ignores `google-services.json`,
`GoogleService-Info.plist` and `firebase_options.dart`. The files are not
secret, but the repo is public, and the project keeps the Firebase layout
out of it (see `docs/09-implementation-plan.md`).

iOS uses the same rule. `GoogleService-Info.plist` is not in git. Xcode
Cloud gets it from the secret workflow variable
`GOOGLE_SERVICE_INFO_PLIST_B64` (base64 of the file). For a build on a Mac,
put the file in `mobile/ios/Runner/` by hand.

The Firebase project `hermes-458420` has no iOS app now. The Android
`google-services.json` has only the Android client. An agent tried to add
the iOS app with the Firebase Management API. The gcloud login on gx10
(`johnny@lgitech.net`) has expired, so the agent could not do it.

## What the App Store Connect API can do

The agent read the App Store Connect OpenAPI specification (version 4.6.1).

| Resource | Operations | Result |
|----------|------------|--------|
| `/v1/bundleIds` | GET, POST | An agent can register the bundle ID. |
| `/v1/apps` | GET only | An agent cannot make the app record. Use App Store Connect on the web. |
| `/v1/ciProducts` | GET, DELETE only | An agent cannot make the Xcode Cloud product. |
| `/v1/ciWorkflows` | POST, PATCH, DELETE | An agent can make and change workflows after the product exists. |
| `/v1/ciBuildRuns` | POST | An agent can start builds. |

Thus Xcode on a Mac is necessary one time. The first Xcode Cloud workflow
makes the Xcode Cloud product and connects the GitHub repository. The
Placeframe project found the same (placeframe-nav-app README, "iOS on
Xcode Cloud"). After that, the agents use the App Store Connect API from
Linux. The Placeframe tool `ops/xcode_cloud.py` (repo placeframe-nav) does
this with a team API key ("App Manager"). The key is on 28palomas in
`~/.config/placeframe/asc_api.json` (it points to the `.p8` file). The key
is not on gx10.

A path with no Mac at all: a GitHub Actions macOS runner (free for public
repositories) can archive the app and upload it to TestFlight with an App
Store Connect API key. That needs the key in GitHub secrets. This runbook
does not use that path. Use it only if the user cannot use a Mac.

## Steps for the user

Do the steps in this order. Steps 1 to 3 need only a web browser.

### Step 1. Add the iOS app to Firebase (browser)

1. Open https://console.firebase.google.com/project/hermes-458420/settings/general
2. In "Your apps", click "Add app", then "iOS+".
3. Apple bundle ID: `net.lgitech.remotesupport`. App nickname: `Remote
   Support iOS`. App Store ID: leave empty.
4. Click "Register app". Download `GoogleService-Info.plist`.
5. Skip the SDK steps (the Flutter plugins do them).
6. Give the file to the agent: copy it to gx10 as
   `~/github/jcl5m1/RemoteSupportLiveKit/mobile/ios/Runner/GoogleService-Info.plist`.
   The file is gitignored. The agent does not commit it.

Other choice: run `~/google-cloud-sdk/bin/gcloud auth login` on gx10 as
`johnny@lgitech.net`. Then the agent adds the iOS app and gets the file
with the Firebase Management API.

### Step 2. Register the bundle ID (browser)

The agent can do this step with the Placeframe API key, if the Placeframe
agent allows it. Else:

1. Open https://developer.apple.com/account/resources/identifiers/list
2. Click "+", select "App IDs", then "App".
3. Description: `Remote Support`. Bundle ID: "Explicit",
   `net.lgitech.remotesupport`.
4. Capabilities: none are necessary now. Click "Continue", then
   "Register".

### Step 3. Make the app record in App Store Connect (browser)

1. Open https://appstoreconnect.apple.com/apps
2. Click "+", then "New App".
3. Platform: iOS. Name: `Remote Support` (if Apple says the name is used,
   try `LGI Remote Support`). Primary language: English (U.S.).
   Bundle ID: `net.lgitech.remotesupport`. SKU: `remotesupport-ios`.
   User access: Full Access.
4. Click "Create".

### Step 4. Make the first Xcode Cloud workflow (Mac, one time, about 30 minutes)

This step needs the MacBook Air with Xcode and Flutter.

1. In Terminal:
   ```
   git clone https://github.com/jcl5m1/RemoteSupportLiveKit.git
   cd RemoteSupportLiveKit/mobile
   flutter pub get
   cd ios && pod install
   open Runner.xcworkspace
   ```
   If Flutter is not on the Mac: install it from
   https://docs.flutter.dev/get-started/install/macos (version 3.47.9).
   If Xcode shows "Failed to analyze workspace", see the Placeframe note:
   run `git config --global --add safe.directory <the folder>` for the
   checkout and the Flutter SDK, then open the workspace again.
2. In Xcode, select the Runner target, "Signing & Capabilities". Make sure
   that "Automatically manage signing" is on and the team is `V8GWHMBU83`.
3. Click Product > Xcode Cloud > Create Workflow. Select the app "Runner".
4. Edit the workflow:
   - Name: `TestFlight`.
   - Start conditions: remove "Branch changes". Add "Tag changes", tag
     prefix `ios-v`. (A build then starts only when an agent pushes a tag
     `ios-v<YYMMDD_HHMMSS>` that the user approved. This keeps the free
     compute hours.)
   - Environment: Xcode "Latest Release". Add the environment variable
     `GOOGLE_SERVICE_INFO_PLIST_B64`. Select "Secret". The value is the
     output of `base64 -i GoogleService-Info.plist` (one line).
   - Actions: "Archive", platform iOS, deployment preparation
     "TestFlight (Internal Testing Only)".
   - Post-actions: "TestFlight Internal Testing", add your internal tester
     group.
5. Click "Next". Xcode asks to grant access to the GitHub repository.
   Install the Xcode Cloud GitHub app for `jcl5m1/RemoteSupportLiveKit`
   only.
6. Xcode asks to start a first build. You can start it. It uses the
   included Xcode Cloud hours. Or click "Close" and tell the agent.
7. Do not commit changes on the Mac. If Xcode changed files in the
   project, tell the agent which files.

### Step 5. Tell the agent

Send a message to `ci-remotesupportlivekit@gx10-645d` (work item #2405)
when steps 1 to 4 are done. Then the agent does the next steps.

## Next steps for the agent (after the user steps)

1. Check the workflow with the App Store Connect API (`/v1/ciProducts`,
   `/v1/ciWorkflows`). Set it to tags `ios-v*` if necessary.
2. Push a tag `ios-v<YYMMDD_HHMMSS>` (with the user's approval) and watch
   the build. Fix failures in `ci_post_clone.sh` or the project.
3. Read Apple's email after the first upload. Apple can ask for more
   purpose strings (ITMS-90683) because it scans the plugin code. Add them
   to `Info.plist`.
4. Add the build to TestFlight internal testing. Report the build number.

## Known open items

- Universal links: `Runner/Runner.entitlements` has the placeholder domain
  `support.example.com` and an app group. The project does not use the
  entitlements file now (no `CODE_SIGN_ENTITLEMENTS`). Connect it when
  the real link domain is known. The App ID then needs the "Associated
  Domains" capability.
- `UIBackgroundModes` has `voip`. Internal TestFlight does not need App
  Review. External testing and the App Store do. App Review can reject
  `voip` without CallKit.
- Google sign-in on iOS uses the iOS OAuth client that Firebase makes in
  step 1. The sign-in is limited to the `lgitech.net` domain in the app.
- Cost: Xcode Cloud has 25 compute hours each month in the Apple Developer
  Program. One Flutter build takes about 15 to 25 minutes. Do not start a
  build for each push.
