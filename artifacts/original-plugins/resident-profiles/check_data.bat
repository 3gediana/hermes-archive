@echo off
if exist "<DATA_ROOT>" (
    dir "<DATA_ROOT>" /b
) else (
    echo No files
)
