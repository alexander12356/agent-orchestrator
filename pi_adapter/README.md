# Адаптер Pi RPC

Самостоятельный Python-модуль без сторонних зависимостей. Импортируйте `pi_adapter`
из корня репозитория как на сервере, так и на машине Unity Worker (корень должен
быть в `PYTHONPATH`, если точка входа находится в подкаталоге). Адаптер не выбирает
этапы, не меняет dispatcher и не создаёт PR.

```python
from pi_adapter import PiConfig, run_pi

config = PiConfig(
    command=("pi",),
    aliases={"balanced": "openai-codex/gpt-6.2-sol",
             "review": "openai-codex/gpt-6.2-astra"},
    default_alias="balanced",
)
result = await run_pi(checkout, prompt, config=config, on_active_agents=publish_roster)
```

- Указывайте проверенный checkout и доверенную конфигурацию Pi. Команду
  передавайте как argv, без shell. На Windows при установке через `.cmd` задайте
  `command=("node", str(pi_cli_js))`, где `pi_cli_js` — абсолютный путь к CLI
  установленного пакета (в Pi 1.7.0 поле `bin.pi` указывает на
  `dist/bundle/cli.js`). Модельные настройки и авторизация остаются на хосте Pi;
  альтернативный профиль можно указать штатным `--agent-dir` в `command`.
  Не используйте доверие к произвольным checkout; здесь нет sandbox. Диалоги RPC
  отменяются, а не подтверждаются автоматически.
- Один вызов по умолчанию запускает `--mode rpc --no-session` в переданном checkout и
  не оставляет сессию. `persist_session=True` сохраняет её, а `session_id` продолжает
  ту же сессию через `--session`. В обоих случаях адаптер сначала читает `get_state`,
  затем отправляет prompt через stdin. После `agent_settled` адаптер читает финальное
  сообщение через `get_messages`; промежуточные ответы и reasoning не входят
  в `text`. Обработанный расширением prompt имеет `disposition="handled"` и
  не ждёт settlement. Ошибки модели и abort отражаются в `stop_reason` и `error`;
  сбои RPC/процесса и таймауты — `PiError`. Диагностика Pi может содержать данные
  задачи: не публикуйте текст исключения без проверки. При завершении stdin
  закрывается; при зависании адаптер убивает процесс Pi. На POSIX при
  `new_session=True` Pi запускается в отдельной сессии (`start_new_session`), и
  адаптер `SIGKILL` останавливает всю группу процессов, включая осиротевшие
  tool-процессы. На Windows жёсткую изоляцию по-прежнему обеспечивает
  supervisor/Job Object.
- `new_session=True` (POSIX) запускает Pi в собственной сессии: его pid становится
  также pgid/sid. `on_process_start(pid, pgid)` вызывается сразу после spawn
  (на Windows и при `new_session=False` — `pgid=None`). `on_session(session_id)` вызывается, когда
  `persist_session=True` и адаптер валидировал `sessionId`/`sessionFile`. Сессии
  хранятся штатно в `~/.pi/agent/sessions/`; `--session-dir` адаптер не передаёт.
- `on_active_agents` получает полные снимки активного реестра по мере чтения RPC
  до результата. `on_subagents` дополнительно получает накопительные снимки
  субагентов (статус, эффективные model/thinking и собственный расход токенов)
  с ревизией, исключающей дубли/устаревшие снимки. Callback’и синхронные и не
  должны блокировать. `active_agents=None` означает, что источник не объявился;
  пустой кортеж означает, что активных агентов нет. Мост использует документацию
  `@tintinweb/pi-subagents` 0.26.3: `subagents:ready`,
  `subagents:started/usage/completed/failed` на `pi.events` →
  `ctx.ui.setStatus` → `extension_ui_request`. Это не встроенный RPC Pi для
  субагентов. Расширение должно быть включено в профиле Pi; мост можно отключить
  через `subagent_status=False`. Снимки не продлевают жизнь сессии: если в момент
  settlement ещё есть фоновые агенты, вызывающий код не должен считать их работу
  завершённой. Продолжительные сессии и управление фоновыми агентами — не часть
  этого API.
- `.pi/agents/` содержит project definitions для `@tintinweb/pi-subagents`,
  которые обнаруживаются в checkout этого репозитория. Для другого checkout
  профили необходимо установить отдельно. Роли `auditor` (v1) и read-only
  `reviewer` (v2) — отдельные агенты: `auditor` продолжает независимый аудит
  прежнего маршрута, а `reviewer` рецензирует план v2 и не перепланирует.
  Модели ролей взяты из локальных определений; `default_alias` относится к
  родительскому процессу и не заменяет модели ролей. Из профилей не
  наследуются навыки, расширения и контекст родительского разговора. Это не
  ограничивает права процесса ОС.

Проверка без обращения к модели: `python -m pytest -q pi_adapter/tests`.
