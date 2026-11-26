#!/bin/bash
# ============================================================
# Video AI Analyzer - 安装脚本 (Linux & macOS)
# ============================================================
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OS="$(uname -s)"

echo "============================================"
echo "  Video AI Analyzer - 安装"
echo "  系统: $OS"
echo "============================================"
echo ""

# ---------- 1. 安装 ffmpeg ----------
echo "[1/5] 检查 ffmpeg..."

if command -v ffmpeg &> /dev/null; then
    echo "  ✅ ffmpeg: $(ffmpeg -version 2>&1 | head -1)"
else
    echo "  ⚠️  ffmpeg 未安装，正在安装..."
    case "$OS" in
        Linux)
            if command -v apt &> /dev/null; then
                sudo apt update && sudo apt install -y ffmpeg
            elif command -v dnf &> /dev/null; then
                sudo dnf install -y ffmpeg-free
            elif command -v pacman &> /dev/null; then
                sudo pacman -S --noconfirm ffmpeg
            else
                echo "  ❌ 请手动安装 ffmpeg"; exit 1
            fi
            ;;
        Darwin)
            if command -v brew &> /dev/null; then
                brew install ffmpeg
            else
                echo "  ❌ 请先安装 Homebrew (https://brew.sh)，然后运行: brew install ffmpeg"; exit 1
            fi
            ;;
    esac
fi

# ---------- 2. Python 虚拟环境 ----------
echo ""
echo "[2/5] 创建 Python 虚拟环境..."
cd "$SCRIPT_DIR"
python3 -m venv venv
source venv/bin/activate
echo "  ✅ venv 路径: $SCRIPT_DIR/venv"

# ---------- 3. 安装依赖 ----------
echo ""
echo "[3/5] 安装 Python 依赖..."
pip install --upgrade pip -q
pip install -r requirements.txt -q
echo "  ✅ 依赖安装完成"

# ---------- 4. 创建目录 ----------
echo ""
echo "[4/5] 创建数据目录..."
mkdir -p data/uploads
echo "  ✅ data/uploads/"

# ---------- 5. 注册服务 ----------
echo ""
echo "[5/5] 注册系统服务..."
VENV_PYTHON="$SCRIPT_DIR/venv/bin/python"
VENV_UVICORN="$SCRIPT_DIR/venv/bin/uvicorn"

case "$OS" in
    Linux)
        # --- systemd ---
        SERVICE_FILE="/etc/systemd/system/video-analyzer.service"
        echo "  系统: Linux (systemd)"

        # 更新 service 文件中的路径
        sed -i "s|/home/xhj/桌面/video-analyzer|$SCRIPT_DIR|g" "$SCRIPT_DIR/video-analyzer.service"
        sed -i "s|User=xhj|User=$(whoami)|g" "$SCRIPT_DIR/video-analyzer.service"
        sed -i "s|Group=xhj|Group=$(whoami)|g" "$SCRIPT_DIR/video-analyzer.service"

        echo ""
        echo "  请手动执行以下命令注册服务:"
        echo ""
        echo "    sudo cp $SCRIPT_DIR/video-analyzer.service $SERVICE_FILE"
        echo "    sudo systemctl daemon-reload"
        echo "    sudo systemctl enable video-analyzer"
        echo "    sudo systemctl start video-analyzer"
        echo ""
        echo "  管理命令:"
        echo "    sudo systemctl status video-analyzer"
        echo "    sudo systemctl restart video-analyzer"
        echo "    sudo journalctl -u video-analyzer -f"
        ;;

    Darwin)
        # --- launchd ---
        PLIST_FILE="$HOME/Library/LaunchAgents/com.video-analyzer.plist"
        echo "  系统: macOS (launchd)"

        cat > "$SCRIPT_DIR/com.video-analyzer.plist" << PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.video-analyzer</string>
    <key>ProgramArguments</key>
    <array>
        <string>$VENV_UVICORN</string>
        <string>backend.main:app</string>
        <string>--host</string>
        <string>0.0.0.0</string>
        <string>--port</string>
        <string>5000</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$SCRIPT_DIR</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$SCRIPT_DIR/venv/bin:/usr/local/bin:/usr/bin:/bin</string>
        <key>VIDEO_ANALYZER_CONFIG</key>
        <string>$SCRIPT_DIR/config.yaml</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$SCRIPT_DIR/data/video-analyzer.log</string>
    <key>StandardErrorPath</key>
    <string>$SCRIPT_DIR/data/video-analyzer.log</string>
</dict>
</plist>
PLISTEOF
        echo "  ✅ 已生成: com.video-analyzer.plist"

        echo ""
        echo "  请手动执行以下命令注册服务:"
        echo ""
        echo "    cp $SCRIPT_DIR/com.video-analyzer.plist $PLIST_FILE"
        echo "    launchctl load $PLIST_FILE"
        echo ""
        echo "  管理命令:"
        echo "    launchctl list | grep video-analyzer    # 查看状态"
        echo "    launchctl unload $PLIST_FILE            # 停止"
        echo "    launchctl load $PLIST_FILE              # 启动"
        echo "    tail -f $SCRIPT_DIR/data/video-analyzer.log  # 日志"
        ;;
esac

echo ""
echo "============================================"
echo "  安装完成！"
echo ""
echo "  开发模式(前台运行):"
echo "    cd $SCRIPT_DIR"
echo "    source venv/bin/activate"
echo "    uvicorn backend.main:app --host 0.0.0.0 --port 5000 --reload"
echo ""
echo "  浏览器: http://localhost:5000"
echo "============================================"
