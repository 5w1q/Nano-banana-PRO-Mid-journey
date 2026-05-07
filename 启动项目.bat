@echo off
chcp 65001
echo ==============================================
echo          启动 Nano-banana-PRO-Mid journey
echo ==============================================
echo.

:: 启动后端 (修复路径空格)
start "后端服务" cmd /k "cd /d ""g:\Nano-banana-PRO-Mid journey\backend"" && .venv\Scripts\activate.bat && uvicorn app.main:app --reload --host 0.0.0.0 --port 8001"

:: 启动前端
start "前端服务" cmd /k "cd /d ""g:\Nano-banana-PRO-Mid journey\frontend"" && npm run dev"

:: 启动异步Celery
start "异步任务" cmd /k "cd /d ""g:\Nano-banana-PRO-Mid journey\backend"" && .venv\Scripts\activate.bat && celery -A app.workers.celery_app worker --loglevel=INFO --concurrency=8"

echo 启动完成！3个服务已并行运行
echo 后端地址：http://localhost:8001
echo.
pause