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

## Воронка

| Этап | Роль (модель) | Команда |
|---|---|---|
| Список роликов и даты | без модели | `claimcheck list <url>` |
| Подбор роликов, с которых начать | planner (sonnet) | `claimcheck plan yt:@Cryptofriends` |
| Выделение тейков, новость отделяется от позиции автора | reader (haiku) | `claimcheck extract yt:<id>` |
| Важность, сомнительность, до 12 главных тейков | planner (sonnet) | `claimcheck rank yt:<id>` |
| Проверка одного тейка, минимум одна открытая страница-источник | checker (haiku) | `claimcheck check <id>` |

Очередь: `claimcheck jobs`, `cancel <job-id>`, `pause`, `resume`. В вебе то же самое в полосе «Фон».

## Состояние на 13.11.2026

Прогнано вживую: два стрима Cryptofriends (`yt:TxaEs32JnuM`, `yt:n_q8pLlrgdk`), подбор роликов,
оценка важности одного стрима, пять проверок. Этапы запускались командами; путь через очередь
и автозапуск следующего этапа (list → plan, extract → rank) покрыт только тестами.
Исходы дешёвой проверки никто не сверял с источниками вручную.
