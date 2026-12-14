@echo off
chcp 65001 >nul
rem ============================================================
rem  LSC 直播切片系统 - 安装包构建入口
rem
rem  本脚本**只做委派**：真正的构建逻辑集中在 build-installer.ps1。
rem  背景（2026-12-10）：此前 .bat 自己实现了一遍构建流程，却漏掉了
rem  prep-bundle 这一步 —— electron-builder 对缺失的 extraResources 只警告
rem  不报错，于是产出的安装包不含嵌入式 Python/依赖，用户侧安装阶段直接
rem  报错装不上。两份逻辑同步靠人记，已在这里收口成一份。
rem
rem  Usage:  build-installer.bat [-SkipPrep] [-NoPause]
rem ============================================================
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-installer.ps1" %*
exit /b %ERRORLEVEL%
