# AUTO-RUN / LOCAL CHECK — ИНСТРУКЦИЯ

Этот набор нужен, чтобы быстрее запускать проект локально, открывать браузер и прогонять ручную проверку.

## Что входит
- `run_local_check.ps1` — основной PowerShell-скрипт для Windows
- `run_local_check.bat` — быстрый запуск двойным кликом
- `AGENTS.md` — строгие правила для Codex
- `TASK_TEMPLATE.md` — шаблон постановки задачи

## Что делает скрипт
1. Переходит в папку проекта
2. Находит подходящую точку запуска:
   - сначала `run_waitress.py`
   - затем `wsgi.py`
   - затем `bot.py`
3. Запускает сервер на `127.0.0.1:5001` (по умолчанию)
4. Ждёт, пока сервер начнёт отвечать
5. Открывает браузер
6. Показывает полезные URL для ручной проверки

## Базовое использование

### Вариант 1 — двойной клик
Запусти:
- `run_local_check.bat`

### Вариант 2 — PowerShell
```powershell
powershell -ExecutionPolicy Bypass -File .\run_local_check.ps1
```

## Полезные параметры

### Открыть конкретный путь
```powershell
powershell -ExecutionPolicy Bypass -File .\run_local_check.ps1 -OpenPath "/"
```

### Указать свой порт
```powershell
powershell -ExecutionPolicy Bypass -File .\run_local_check.ps1 -Port 5001
```

### Если локальный PostgreSQL недоступен
```powershell
powershell -ExecutionPolicy Bypass -File .\run_local_check.ps1 -ForceSqlite
```

### Не открывать браузер автоматически
```powershell
powershell -ExecutionPolicy Bypass -File .\run_local_check.ps1 -NoBrowser
```

## Рекомендуемый порядок ручной проверки
После запуска проверь:
- главную страницу
- экран турниров
- историю
- “мои игры”
- игровой экран / ставки
- анимации / динамические элементы

## Важно
- Скрипт не знает все внутренние маршруты проекта заранее
- Если у тебя есть конкретный URL для турниров или истории, можно запускать так:
```powershell
powershell -ExecutionPolicy Bypass -File .\run_local_check.ps1 -OpenPath "/нужный_маршрут"
```

## Что лучше сделать у себя
- Положить `AGENTS.md` в корень проекта
- Положить `TASK_TEMPLATE.md` рядом
- Положить `run_local_check.ps1` и `run_local_check.bat` в корень проекта
- Работать через один и тот же шаблон задач
