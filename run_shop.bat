@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ========================================
echo    پنل مدیریت فروشگاه جهیزیه لوکس
echo ========================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo خطا: Python روی سیستم نصب نیست.
    echo لطفا Python را از python.org دانلود و نصب کنید.
    pause
    exit /b 1
)

if not exist ".venv" (
    echo در حال ساخت محیط مجازی...
    python -m venv .venv
    if %errorlevel% neq 0 (
        echo خطا درساخت venv. اجرا بدون محیط مجازی...
        goto :install_global
    )
)
call ".venv\Scripts\activate.bat"

:install_global
echo در حال نصب وابستگی‌های اصلی...
python -m pip install Flask WooCommerce urllib3 requests "qrcode[pil]" --quiet --disable-pip-version-check
if %errorlevel% neq 0 (
    echo خطا در نصب وابستگی‌های اصلی.
    pause
    exit /b 1
)

echo در حال نصب وابستگی‌های اختیاری (Celery/Redis)...
python -m pip install celery redis --quiet --disable-pip-version-check 2>nul
rem خطا در نصب celery/redis نادیده گرفته می‌شود - اپ fallback دارد

echo.
echo در حال راه‌اندازی سرور...
python app.py
pause
