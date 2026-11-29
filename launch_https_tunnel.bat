@echo off
title Sweet Box HTTPS Tunnel
echo Starting public HTTPS tunnel to http://localhost:8000 ...
cloudflared tunnel --url http://localhost:8000
pause