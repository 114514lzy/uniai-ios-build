#!/bin/bash
# Uni AI — Android 本地构建脚本
# 用法: bash build-android.sh [debug|release]
set -e

MODE="${1:-debug}"

export JAVA_HOME="C:/AndroidToolchain/jdk17"
export ANDROID_HOME="C:/AndroidToolchain/sdk"
export ANDROID_SDK_ROOT="$ANDROID_HOME"
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/platform-tools:$PATH"
export GRADLE_USER_HOME="C:/AndroidToolchain/gradle-home"

SRC="$(cd "$(dirname "$0")" && pwd)"
WORK="/c/UniBuild/mobile"

echo "== 同步源码到 ASCII 路径 =="
mkdir -p /c/UniBuild
rm -rf "$WORK"
cp -r "$SRC" "$WORK"
cd "$WORK"

echo "== 安装依赖 =="
if [ ! -d node_modules ]; then
  npm install --no-audit --no-fund
fi

echo "== 生成 Android 工程 =="
if [ ! -d android ]; then
  npx cap add android
fi
npx cap sync android

echo "== 应用品牌图标与签名配置 =="
if [ -d "$SRC/keystore" ]; then
  mkdir -p "$WORK/keystore"
  cp "$SRC/keystore"/*.keystore "$WORK/keystore/" 2>/dev/null || true
fi
python "$SRC/../tools/patch_android.py" "$(cygpath -w "$WORK/android" 2>/dev/null || echo "$WORK/android")" || echo "补丁跳过"

echo "== Gradle 构建 ($MODE) =="
cd android
chmod +x gradlew

if [ "$MODE" = "release" ]; then
  ./gradlew assembleRelease --no-daemon
  OUT="app/build/outputs/apk/release"
else
  ./gradlew assembleDebug --no-daemon
  OUT="app/build/outputs/apk/debug"
fi

echo "== 产物 =="
ls -lh "$WORK/android/$OUT"/*.apk
