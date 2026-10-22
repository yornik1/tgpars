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

## Таблицы

- `accounts` / `account_snapshots` — канал (уникален по платформе + имени) и история подписчиков.
- `videos` / `video_snapshots` — видео и история счётчиков по каждому запуску;
  `original_description` хранит первую подпись (правки видны), `media_path`,
  `thumb_path`, `transcript_path` — локальные файлы.

Тесты: `.venv/bin/python -m pytest tests/tiktokpars`.
