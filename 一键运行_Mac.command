#!/bin/bash
cd "$(dirname "$0")"
echo "===================================================="
echo "  红利低波专属择时看板 (515450 + 159307) 一键运行"
echo "===================================================="
echo ""

if ! command -v python3 &> /dev/null; then
    echo "[错误] 未检测到 python3，请先前往 https://www.python.org/downloads/ 安装 Python 3.10+"
    read -p "按回车键退出..."
    exit 1
fi

echo "[1/3] 检查并安装依赖库（首次运行约需 1-2 分钟，使用清华镜像加速）..."
python3 -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --quiet

echo "[2/3] 正在联网抓取最新前复权行情、国债与股息率并计算评分..."
python3 main.py

if [ $? -eq 0 ]; then
    echo "[3/3] 正在浏览器中打开你的专属 Bento 卡片网页..."
    open "docs/index.html"
fi

echo ""
read -p "运行完毕，按回车键关闭窗口..."
