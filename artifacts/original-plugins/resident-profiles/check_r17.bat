@echo off
if exist "<DATA_ROOT>" (
    echo EXISTS
) else (
    echo NOT_FOUND
)
