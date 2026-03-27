@echo off
setlocal
pyinstaller --noconfirm --onefile --windowed --name LocalLLMGateway app.py
