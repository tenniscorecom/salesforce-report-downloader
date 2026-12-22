@echo off
rem 認証情報 (client_secret / パスワード / トークン) を Windows DPAPI で暗号化して保存する。
rem comken は PC に配られている PYTHONPATH から読む。ここでは何も準備しない。

python -m comken cred gui
exit /b %ERRORLEVEL%
