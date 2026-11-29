#!/bin/bash
# Uni AI — iOS 未签名 IPA 构建脚本
# 必须在 macOS 上运行（需要 Xcode 与 CocoaPods）
#
# 用法: bash build-ios.sh
# 产出: mobile/UniAI-unsigned.ipa
#
# 拿到 ipa 后用 Sideloadly / AltStore + 自己的 Apple ID 自签安装，
# 免费账号签发的证书 7 天有效，到期需重签；付费开发者账号为 1 年。
set -e

cd "$(dirname "$0")"

if [[ "$(uname)" != "Darwin" ]]; then
  echo "错误：iOS 构建必须在 macOS 上进行。"
  echo "如果用 Windows/Linux，请改用仓库里的 GitHub Actions 工作流："
  echo "  .github/workflows/build-ios.yml"
  exit 1
fi

command -v xcodebuild >/dev/null || { echo "错误：未找到 Xcode，请先安装。"; exit 1; }
command -v pod >/dev/null || { echo "错误：未找到 CocoaPods，执行 sudo gem install cocoapods。"; exit 1; }

echo "== 安装依赖 =="
if [ ! -d node_modules ]; then
  npm install --no-audit --no-fund
fi

echo "== 生成 iOS 工程 =="
if [ ! -d ios ]; then
  npx cap add ios
fi
npx cap sync ios

echo "== 生成图标与启动图 =="
if [ -d node_modules/@capacitor/assets ]; then
  npx capacitor-assets generate --ios || echo "图标生成跳过，沿用默认"
fi

echo "== CocoaPods =="
cd ios/App
pod install --repo-update

echo "== 编译（不签名） =="
xcodebuild \
  -workspace App.xcworkspace \
  -scheme App \
  -configuration Release \
  -sdk iphoneos \
  -destination 'generic/platform=iOS' \
  -derivedDataPath build \
  CODE_SIGN_IDENTITY="" \
  CODE_SIGNING_REQUIRED=NO \
  CODE_SIGNING_ALLOWED=NO \
  build

APP="build/Build/Products/Release-iphoneos/App.app"
if [ ! -d "$APP" ]; then
  echo "错误：找不到 $APP"
  find build/Build/Products -maxdepth 3 -name "*.app" || true
  exit 1
fi

echo "== 打包 IPA =="
cd ../..
rm -rf Payload
mkdir -p Payload
cp -R "ios/App/$APP" Payload/
zip -qry UniAI-unsigned.ipa Payload
rm -rf Payload

echo ""
echo "完成: $(pwd)/UniAI-unsigned.ipa"
ls -lh UniAI-unsigned.ipa
