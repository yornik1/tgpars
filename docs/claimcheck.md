# claimcheck — тейки блогера и их проверка

Прототип. Архитектура и план: `architecture.md` в корне репозитория.

## Запуск

```bash
.venv/bin/python -m claimcheck.web --port 8794 --worker
```

Открыть http://127.0.0.1:8794. Порт 8794 закреплён за claimcheck, другой не использовать.
`--worker` запускает в том же процессе обработчик очереди; без него страница только показывает данные.

Модели вызываются через консольный `claude` по подписке. Если он разлогинен
(`claude auth status` → `loggedIn: false`), выделение тейков и проверка падают с ошибкой авторизации.

## Командная строка

```bash
.venv/bin/claimcheck list "https://www.youtube.com/@Cryptofriends/streams" --limit 10
.venv/bin/claimcheck extract yt:<id> [--max-chunks 1]
.venv/bin/claimcheck check <claim-id>
.venv/bin/claimcheck status
```

## Где что лежит

- База: `data/claimcheck.db` (отдельно от `tiktok.db`). Схема: `src/claimcheck/models.py`.
- Роли моделей и дневные лимиты: `src/claimcheck/config.toml`.
- Субтитры берутся из кэша tiktokpars: `data/tiktok/transcripts/youtube/`.

## Что не проверено на 13.11.2026

Выделение тейков и проверка фактов ни разу не запускались на настоящей модели:
консольный `claude` был разлогинен. Проверены список стримов, тесты (33) и интерфейс на тестовых данных.
