#!/bin/zsh
set -e

cd "$(dirname "$0")"
python3 build.py

echo
echo "按任意键关闭..."
read -k 1
