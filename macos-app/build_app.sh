#!/usr/bin/env bash
set -euo pipefail

# 一键编译并打包原生 macOS 客户端：/Applications/StoriesInWX.app（中文显示名：微信记忆）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_PATH="/Applications/StoriesInWX.app"

echo "==> 1/4 检查并生成高清图标 AppIcon.icns"
if [ ! -f "$SCRIPT_DIR/AppIcon.icns" ]; then
  swift "$SCRIPT_DIR/generate_icon.swift" "$SCRIPT_DIR/AppIcon_1024.png"
  rm -rf "$SCRIPT_DIR/AppIcon.iconset"
  mkdir -p "$SCRIPT_DIR/AppIcon.iconset"
  for sz in 16 32 128 256 512; do
    sips -z "$sz" "$sz" "$SCRIPT_DIR/AppIcon_1024.png" --out "$SCRIPT_DIR/AppIcon.iconset/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "$sz2" "$sz2" "$SCRIPT_DIR/AppIcon_1024.png" --out "$SCRIPT_DIR/AppIcon.iconset/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$SCRIPT_DIR/AppIcon.iconset" -o "$SCRIPT_DIR/AppIcon.icns"
fi

echo "==> 2/4 编译原生 Apple Silicon Swift 应用二进制"
BUILD_BIN="$SCRIPT_DIR/StoriesInWX"
swiftc -O \
  -target arm64-apple-macosx13.0 \
  -framework AppKit \
  -framework WebKit \
  "$SCRIPT_DIR/main.swift" \
  -o "$BUILD_BIN"

echo "==> 3/4 组装 .app 应用包至 $APP_PATH"
rm -rf "$APP_PATH"
mkdir -p "$APP_PATH/Contents/MacOS" "$APP_PATH/Contents/Resources/zh_CN.lproj"
cp "$BUILD_BIN" "$APP_PATH/Contents/MacOS/StoriesInWX"
chmod +x "$APP_PATH/Contents/MacOS/StoriesInWX"
cp "$SCRIPT_DIR/AppIcon.icns" "$APP_PATH/Contents/Resources/AppIcon.icns"

cat > "$APP_PATH/Contents/Resources/zh_CN.lproj/InfoPlist.strings" <<'EOF'
CFBundleDisplayName = "微信记忆";
CFBundleName = "微信记忆";
EOF

cat > "$APP_PATH/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>微信记忆</string>
  <key>CFBundleExecutable</key>
  <string>StoriesInWX</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.storiesinwx.macapp</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>微信记忆</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>5.4.0</string>
  <key>CFBundleVersion</key>
  <string>20261205</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
  <key>SIWXProjectDir</key>
  <string>$PROJECT_DIR</string>
</dict>
</plist>
EOF

echo "==> 4/4 为新编译的本地应用执行标准本地签名"
codesign --force --deep --sign - "$APP_PATH"
codesign --verify --deep --strict "$APP_PATH"
echo "✅ 打包完成：$APP_PATH"
