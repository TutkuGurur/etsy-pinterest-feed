@echo off
rem Zamanlanmış görev bunu çalıştırır: akışı günceller, çıktıyı logs\run.log dosyasına yazar.
cd /d "%~dp0"
if not exist logs mkdir logs
set PYTHONIOENCODING=utf-8
python etsy_to_pinterest.py >> logs\run.log 2>&1
