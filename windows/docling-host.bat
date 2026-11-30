@echo off
rem The Docling reader for DocFlow (Word, Excel, PowerPoint, HTML, Outlook files): installs on first run, then starts.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0docling-host.ps1" %*
