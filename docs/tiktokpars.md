# tiktokpars — каналы TikTok и YouTube: список видео, скачивание, текст

Отдельный пакет `src/tiktokpars/` рядом с `src/tgpars/`. Общие с tgpars только
`.venv`, `.env` и `pyproject.toml`. База своя: `data/tiktok.db`, файлы в `data/tiktok/`.

## Самое простое: веб-интерфейс

```bash
.venv/bin/tiktokpars-web          # открыть http://127.0.0.1:8765
```

- Сверху ввести канал: `@khaby.lame` (TikTok), `yt:@veritasium` или любую ссылку
  на канал TikTok/YouTube → «Загрузить».
- Слева — сохранённые каналы, справа — видео с превью, просмотрами, лайками, датой.
- На карточке: **📝 Текст** (субтитры или распознавание речи), **⬇ Скачать** (mp4),
  после скачивания **▶ Смотреть** — видео и текст рядом, кнопки «Копировать» и `.srt`.
- Слева внизу «Текст по ссылке» — любое отдельное видео, даже не из списка.
- **Массовые действия**: галочка в углу превью выбирает видео («Выбрать все» — все
  видимые с учётом поиска) → «📝 Текст» или «⬇ Скачать». Видео обрабатываются по
  очереди одной задачей, прогресс «7 из 30» — в уведомлении; whisper по одному видео
  за раз (TikTok ≈15–20 с на ролик, 30 роликов ≈ 8–10 мин). Сбой одного видео не
  останавливает остальные.
- **Удаление**: галочка в углу превью выбирает видео → «Удалить выбранные»;
  «Удалить канал» забывает канал целиком. Удаляются записи, история статистики и
  файлы (mp4, превью, текст). Кнопки срабатывают со второго нажатия («Точно…?»).
  Удалённое видео вернётся, если снова нажать «Обновить канал».
- Сервер слушает только 127.0.0.1 (снаружи недоступен).

## Командная строка

```bash
.venv/bin/tiktokpars-collect @khaby.lame yt:@veritasium --limit 30   # каналы → БД
.venv/bin/tiktokpars-transcript "<ссылка на видео>" --text           # текст
.venv/bin/tiktokpars-transcript "<ссылка>" --video                   # текст + mp4
.venv/bin/tiktokpars-download "<ссылка>"                             # только mp4
.venv/bin/tiktokpars-export                                          # CSV всех видео
.venv/bin/tiktokpars-compare @khaby.lame                             # ytdlp vs TikTok-Api
```

Глобальный скилл `~/.claude/skills/video-transcript` вызывает эти же команды: в любом
проекте достаточно дать Claude ссылку и попросить текст/пересказ/скачать.

## Поиск и исследования

```bash
.venv/bin/tiktokpars-search youtube "claude code" --days 30 --limit 20    # поиск YouTube
.venv/bin/tiktokpars-search tiktok "claude code" --hashtag claudecode     # нужен TT_MS_TOKEN
.venv/bin/tiktokpars-search urls <ссылки на видео…> --json --transcribe 2 # цифры + тексты
.venv/bin/tiktokpars-research channel @khaby.lame --limit 30 --transcribe 5
.venv/bin/tiktokpars-research topic "claude code" --platform youtube --urls-file links.txt
```

Досье (`data/tiktok/reports/research-*.md`): медиана/среднее просмотров, ER
(лайки+комменты+репосты / просмотры), ритм и время публикаций, длина, хэштеги, выбросы
(≥3× медианы), топ по просмотрам и по ER, тексты топовых видео. Глобальный скилл
`~/.claude/skills/video-research` строит досье и пишет по нему выводы.

Поиск по TikTok без `TT_MS_TOKEN` невозможен бесплатно: у yt-dlp нет поиска, страницы
хэштегов сломаны, DuckDuckGo блокирует после нескольких запросов, Bing пуст, Brave/Mojeek
— капча (проверено 2026-10-22). Поэтому скиллы находят ссылки на TikTok через веб-поиск
Claude (`allowed_domains: tiktok.com`), а tiktokpars достаёт по ним цифры и тексты.
Тот же приём подключён к `/last30days` правилом в `~/.claude/CLAUDE.md` (TikTok в
last30days иначе идёт только через платный ScrapeCreators).

В исследованиях видео без субтитров длиннее 20 минут не распознаются (иначе минуты
whisper на каждое); у YouTube почти всегда есть автосубтитры, так что это редкость.

## Откуда берётся текст

1. Субтитры автора на языке видео или из `TT_SUBTITLE_LANGS` (по умолчанию `ru,en`).
2. Автосубтитры YouTube на языке оригинала (машинный перевод не берётся).
3. Любые другие субтитры автора.
4. Распознавание речи через существующий `~/me/job/prepare/bin/whisper.sh`
   (whisper.cpp, модель `~/.cache/whisper-models/ggml-large-v3.bin`). У TikTok
   субтитров почти не бывает, поэтому там почти всегда этот вариант.
   Отдельные модели Whisper проект не скачивает и не ставит.

`whisper.sh` включает VAD (Silero, `~/.cache/whisper-models/ggml-silero-v6.2.0.bin`):
без него на видео без речи Whisper выдумывает «титры». Оставшиеся известные
фразы-галлюцинации tiktokpars отфильтровывает сам. Видео без речи → пустой текст,
источник `whisper (no speech)`.

Скорость на M4 Pro: YouTube с субтитрами 3–7 с, TikTok 2 мин видео ≈ 15–25 с.
Всё кэшируется в `data/tiktok/transcripts/<platform>/<id>.{txt,srt,json}`.

## Бэкенды списка видео

| | `ytdlp` (yt-dlp) | `tiktokapi` (davidteather/TikTok-Api) |
|---|---|---|
| Платформы | TikTok, YouTube | только TikTok |
| Логин / токен | не нужен | нужен `msToken` из браузера |
| Видео: просмотры, лайки, комменты | да (YouTube: только просмотры) | да |
| Аккаунт: подписчики | YouTube — да, TikTok — нет | да |
| Скачивание mp4 | да (H.264, до 1080p; TikTok H.264 — 720p) | нет |

Проверено 2026-10-22: `ytdlp` работает без настроек. `tiktokapi` без `msToken`
получает пустой ответ в любом режиме — см. ниже. Веб-интерфейс использует `ytdlp`.

### Как включить TikTok-Api

1. Открыть tiktok.com в браузере, залогиниться.
2. DevTools → Application → Cookies → `https://www.tiktok.com` → значение `msToken`.
3. В `.env`: `TT_MS_TOKEN=<значение>`.
4. `.venv/bin/tiktokpars-compare @khaby.lame` — колонка `tiktokapi` должна стать `ok`.

Альтернатива: cookies tiktok.com в файле Netscape («Get cookies.txt LOCALLY») →
`TT_COOKIES_FILE=путь`; его используют оба бэкенда.

## Если перестанет работать

- yt-dlp: `.venv/bin/pip install -U "yt-dlp[default,curl-cffi]"` — TikTok/YouTube часто
  меняют сайт, yt-dlp чинят быстро. Дальше — cookies (`TT_COOKIES_FILE` или
  `TT_COOKIES_FROM_BROWSER=chrome`, macOS спросит доступ к Keychain).
- YouTube: «Sign in to confirm you're not a bot» — это блок по IP, обновление yt-dlp и
  смена player_client не помогают. Причина обычно VPN или облачный IP (на 2026-11-04 —
  WireGuard `oracl-wg`, выход через Oracle Cloud в Цюрихе). Лечится запуском без VPN
  или `TT_PROXY` с домашним IP. Cookies тоже работают, но привязывают запросы к
  Google-аккаунту; Michael решил cookies YouTube не давать (2026-11-04).

## Лента полезного: конвейер

Фоновый воркер сам смотрит выбранные каналы, достаёт текст новых видео и делает по
каждому короткую выжимку («карточку»): главная мысль, 3–5 тезисов, что попробовать,
оценка пользы 0–10. Claude вызывается по подписке (`claude -p`, без API-ключа), в
облегчённом режиме (~600 токенов накладных на вызов вместо ~31 тыс.).

### Этапы

| Этап | Что делает | Модель |
|---|---|---|
| discover | раз в 2 ч перечитывает каналы из «ленты» и ставит новые видео в очередь | — |
| transcribe | текст видео (субтитры или whisper, не длиннее 20 мин речи); без речи → `skipped` «нет речи» | — |
| triage | только для длинных текстов (>3000 символов): стоит ли разбирать | Haiku |
| distill | карточка; похожие карточки склеиваются (bge-m3 локально); оценка ≥7 → в очередь раскопки | Sonnet |
| dig / poc | раскопка и прототип — следующие шаги, пока очередь просто копится | Opus |

Короткий текст (типичный TikTok) идёт сразу в distill, triage помечается
`skipped` «короткий текст». У каждого видео на каждом этапе одна строка в
`pipeline_items` со статусом `queued / running / done / error / removed / skipped`.

**Какие видео «новые».** Только каналы, добавленные в ленту (`watch`). Каналы, которые
появились через research или «Текст по ссылке», не обходятся. Новое видео — то, которого
ещё нет в очереди, увиденное после добавления канала и вышедшее не раньше чем за 2 дня до
этого (у YouTube без дат — среди первых `backlog_n` в списке канала). При добавлении
канала один раз берутся его последние 5 видео (с пониженным приоритетом). Удалённое
видео обратно не возвращается.

**Сбои.** Ошибка видео — до 3 попыток с паузой 10/20 мин, потом `error`. Системный сбой
(не залогинен, неизвестный флаг CLI, сеть, лимит запросов) попытку не тратит, а ставит
полосу на паузу на 10 мин. Видео, на котором воркер падал больше 3 раз, уходит в
`error` «воркер падал на этом видео».

**Дневные лимиты** (по числу вызовов с местной полуночи): distill 150, dig 10, poc 3.
Сверх лимита элемент ждёт до следующей полуночи с причиной «дневной лимит»; ⭐/🧪
(`bypass_limit`) лимит обходят. 0 = без лимита.

### Команды

```bash
.venv/bin/tiktokpars-pipeline watch @khaby.lame          # канал в ленту (--backlog 5)
.venv/bin/tiktokpars-pipeline watch yt:@veritasium
.venv/bin/tiktokpars-pipeline unwatch @khaby.lame        # убрать из ленты
.venv/bin/tiktokpars-pipeline run --once --max 3         # один проход и выход
.venv/bin/tiktokpars-pipeline run --once --stage distill # только этот этап, без discover
.venv/bin/tiktokpars-pipeline enqueue "<ссылка>" --stage transcribe
.venv/bin/tiktokpars-pipeline status                     # очереди, пульс, квота, токены (--json)
.venv/bin/tiktokpars-pipeline daemon                     # работать постоянно (Ctrl+C — стоп)
```

`run --once` ничего не делает, если работает демон (печатает «демон работает»).

**Автозапуск (macOS).** `tiktokpars-pipeline install-agent` ставит LaunchAgent
`~/Library/LaunchAgents/com.tiktokpars.pipeline.plist` (из шаблона
`deploy/com.tiktokpars.pipeline.plist.template`) и запускает его: стартует при входе,
перезапускается при падении, лог — `data/logs/pipeline.log`. Именно LaunchAgent, не
системный демон: логин подписки Claude лежит в Keychain пользователя.
`uninstall-agent` — остановить и удалить. Проверка после установки:
`scripts/check_agent.sh` (ждёт до 3 мин пульс и первую готовую выжимку).

Демон: три потока-«полосы» — `whisper` (transcribe), `fast` (triage, distill), `opus`
(dig, poc), — поэтому долгая раскопка не задерживает карточки. Каждые 30 с пишет пульс,
при старте возвращает в очередь то, что осталось `running` после убийства. Whisper
одновременно идёт только один на весь компьютер (лок `data/tiktok/whisper.lock`, его
берут и веб, и демон).

### Где смотреть токены

Каждый вызов `claude` — одна строка в `llm_calls` (этап, модель, токены, стоимость по
прайсу, ошибка); загрузка подписки (5 ч / неделя) — в `quota_snapshots`. Коротко —
`tiktokpars-pipeline status`. Карточки — таблица `analyses` (`kind = triage | distill`).

### Настройки

Таблица `pipeline_settings` (ключ → значение), читаются на каждом шаге — перезапуск не нужен:

| Ключ | По умолчанию | Что значит |
|---|---|---|
| `dig_threshold` | 7 | оценка, с которой карточка идёт на раскопку |
| `today_limit` | 10 | карточек в «Сегодня» |
| `triage_min_chars` | 3000 | длиннее — сначала отбор Haiku (0 = отбор для всех) |
| `limit_distill` / `limit_dig` / `limit_poc` | 150 / 10 / 3 | вызовов в сутки (0 = без лимита) |
| `discover_every_min` | 120 | как часто перечитывать каждый канал |
| `dedup_threshold` | 0.75 | косинус, с которого карточки считаются одной темой (калибровка: `python -m tiktokpars.scripts.calibrate_dedup`) |

Служебные: `heartbeat` (пульс демона), `last_discover_at`. Профиль интересов, который
идёт в каждый промпт, — `data/tiktok/profile.md` (создаётся с шаблоном при первом запуске).

## Таблицы

- `accounts` / `account_snapshots` — канал (уникален по платформе + имени) и история подписчиков.
- `videos` / `video_snapshots` — видео и история счётчиков по каждому запуску;
  `original_description` хранит первую подпись (правки видны), `media_path`,
  `thumb_path`, `transcript_path` — локальные файлы.
- Конвейер: `watched_channels` (каналы в ленте), `pipeline_items` (очередь),
  `analyses` (карточки), `llm_calls` / `quota_snapshots` (расход), `pipeline_settings`.

Тесты: `.venv/bin/python -m pytest tests/tiktokpars`.
