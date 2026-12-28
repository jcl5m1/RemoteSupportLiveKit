#!/bin/sh
# Xcode Cloud post-clone script for the Flutter app in mobile/ (#2405).
#
# Xcode Cloud runs this script after it clones the repo and before it
# resolves packages and builds. It follows Flutter's Xcode Cloud guide
# (https://docs.flutter.dev/deployment/cd#xcode-cloud):
#   1. Install Flutter (pinned; same version as scripts/testenv/flutter.sh).
#   2. flutter precache --ios, flutter pub get and
#      flutter build ios --config-only (writes Generated.xcconfig).
#   3. Write GoogleService-Info.plist and Firebase.xcconfig from the secret
#      environment variable GOOGLE_SERVICE_INFO_PLIST_B64 (the Firebase iOS
#      config is gitignored, the same as google-services.json for Android).
#   4. pod install (the plugins come from CocoaPods: pubspec.yaml turns
#      Swift Package Manager off, so no Package.resolved is necessary).
#
# Xcode Cloud workflow environment variables:
#   GOOGLE_SERVICE_INFO_PLIST_B64  secret; base64 of GoogleService-Info.plist
#                                  from Firebase project hermes-458420.
#   FLUTTER_VERSION                optional; overrides the pinned version.
#
# See docs/runbooks/ios-xcode-cloud.md.
set -eu

FLUTTER_VERSION=${FLUTTER_VERSION:-3.47.9}
REPO=${CI_PRIMARY_REPOSITORY_PATH:-$(cd "$(dirname "$0")/../../.." && pwd)}
MOBILE="$REPO/mobile"
IOS="$MOBILE/ios"

echo "== Install Flutter $FLUTTER_VERSION"
if [ ! -x "$HOME/flutter/bin/flutter" ]; then
  git clone https://github.com/flutter/flutter.git --depth 1 -b "$FLUTTER_VERSION" "$HOME/flutter"
fi
export PATH="$PATH:$HOME/flutter/bin"
flutter --version

echo "== Flutter precache and pub get"
cd "$MOBILE"
flutter precache --ios
flutter pub get
# Release settings and the build number in Generated.xcconfig. Xcode Cloud
# also writes its own build number (CI_BUILD_NUMBER) into the archive.
flutter build ios --config-only --release --no-codesign --build-number="${CI_BUILD_NUMBER:-1}"

echo "== Firebase iOS config"
if [ -n "${GOOGLE_SERVICE_INFO_PLIST_B64:-}" ]; then
  printf '%s' "$GOOGLE_SERVICE_INFO_PLIST_B64" | base64 --decode > "$IOS/Runner/GoogleService-Info.plist"
  plutil -lint "$IOS/Runner/GoogleService-Info.plist"
  bundle=$(/usr/libexec/PlistBuddy -c 'Print :BUNDLE_ID' "$IOS/Runner/GoogleService-Info.plist")
  if [ "$bundle" != "net.lgitech.remotesupport" ]; then
    echo "error: GoogleService-Info.plist is for bundle id '$bundle', not net.lgitech.remotesupport" >&2
    exit 1
  fi
  reversed=$(/usr/libexec/PlistBuddy -c 'Print :REVERSED_CLIENT_ID' "$IOS/Runner/GoogleService-Info.plist")
  # Info.plist uses $(GOOGLE_REVERSED_CLIENT_ID) as the Google sign-in URL scheme.
  printf 'GOOGLE_REVERSED_CLIENT_ID = %s\n' "$reversed" > "$IOS/Flutter/Firebase.xcconfig"
  echo "GoogleService-Info.plist and Firebase.xcconfig written"
else
  echo "warning: GOOGLE_SERVICE_INFO_PLIST_B64 is not set. The build continues, but Google sign-in (support role) does not work in this build."
fi

echo "== pod install"
export HOMEBREW_NO_AUTO_UPDATE=1
if ! command -v pod >/dev/null 2>&1; then
  brew install cocoapods
fi
cd "$IOS"
pod install

exit 0
