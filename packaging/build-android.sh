#!/bin/sh
# Run from the repository root with Android SDK 35 and build-tools 36.0.0.
set -eu
tools="$ANDROID_HOME/build-tools/36.0.0"
platform="$ANDROID_HOME/platforms/android-35/android.jar"
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
mkdir -p "$work/res/drawable" "$work/assets" "$work/classes" "$work/dex" dist
cp packaging/icon.xml "$work/res/drawable/"
cp trip_assistant/local.html "$work/assets/"
"$tools/aapt2" compile --dir "$work/res" -o "$work/resources.zip"
"$tools/aapt2" link -I "$platform" --manifest packaging/AndroidManifest.xml \
    -A "$work/assets" -o "$work/app.apk" "$work/resources.zip"
javac --release 8 -classpath "$platform" -d "$work/classes" packaging/MainActivity.java
"$tools/d8" --min-api 26 --lib "$platform" --output "$work/dex" "$work/classes/io/github/yanhualengluo/trip/"*.class
(cd "$work/dex" && zip -q "$work/app.apk" classes.dex)
"$tools/zipalign" -f 4 "$work/app.apk" "$work/aligned.apk"
"$tools/apksigner" sign --ks "$TRIP_KEYSTORE" --ks-pass file:"$TRIP_PASSWORD_FILE" \
    --out dist/TripAssistant.apk "$work/aligned.apk"
"$tools/apksigner" verify --verbose dist/TripAssistant.apk
