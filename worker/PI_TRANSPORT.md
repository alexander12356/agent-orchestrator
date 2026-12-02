# Pi → Unity Worker (v1)

Worker по умолчанию использует прежний `/ws/worker`. Для отдельного Pi Worker
передайте `--pi-command-json '["pi"]'` и `--unity <Unity Editor>`. На Windows
с npm shim используйте JSON argv с `node` и абсолютным путём к CLI (см.
[`pi_adapter/README.md`](../pi_adapter/README.md)). `--server` по-прежнему
указывает на базовый URL Worker, например `ws://localhost:8000/ws/worker`;
в Pi-режиме к нему добавляется `/pi-v1` и требуется субпротокол `pi-unity.v1`.
Используйте доверенный репозиторий, отдельный `--worktrees` и локальный Pi-профиль.
Не запускайте legacy и Pi для одной ветки параллельно. Git должен поддерживать
`rev-parse --path-format=absolute`. Для существующей удалённой ветки выполнение
начинается с её вершины; для новой — с `origin/main`. Несовпадающая или грязная
рабочая копия не сбрасывается автоматически.

Серверный инструмент [маршрута Pi](../pi_adapter/WORKFLOW.md) вызывает `app.pi_worker_transport.pi_worker_transport.run`
с `run_id=uuid4().hex` (стабильный ID операции), `task_id`, `branch_name`,
`approved_plan` и `review_notes`. Маршрут закрепляется за задачей и не запускает legacy dispatcher.
Новый маршрут требует capability `X-Pi-Worker-Guard: 1`: проверяются
репозиторий fetch/push, ожидаемая база и lease ветки. Обновите локальный
Worker перед opt-in.
Сервер создаёт `request_id`, посылает `PI_UNITY_ASSIGN` с `version=1` и принимает
`PI_UNITY_ROSTER`/`PI_UNITY_RESULT` только по тому же сокету и при полном
совпадении `version`, `run_id`, `request_id`, `task_id`. Снимки ростера доступны
в `active_agents[run_id]` до результата/разрыва/отмены ожидания; это непостоянное
состояние, а не журнал событий. Промежуточные быстрые снимки могут объединяться.

`completed` возвращает `sha`, `summary`, `unity` только после успешных Unity
batchmode и `git push`. Это не запуск EditMode/PlayMode-тестов. `failed` —
терминальная ошибка до push; она может оставить локальные изменения. Draft PR
не создаётся. `PiWorkerUnavailable` означает, что запрос не отправлен.
Разрыв, таймаут ответа и неоднозначный push дают `PiWorkerUncertain`, не успех.
При отмене/таймауте сервер не обещает отменить локальную работу и ждёт
терминальный ответ или разрыв, прежде чем освободить слот. Протокол не делает
автоматический retry или replay результата.

Для сверки на том же хосте Worker сохраните `<worktrees>/.pi-runs/<run_id>.json`,
Unity log рядом с ним, состояние worktree и фактическую вершину удалённой ветки.
`started` не гарантирует отсутствие локальных изменений; `pushing` содержит SHA,
но не доказывает, что удалённая ветка обновилась. Проверяйте remote независимо.
Запись с тем же `run_id` блокирует повтор на этом Worker после рестарта. Не
создавайте новую операцию с новым ID и не меняйте Worker до ручной сверки.
Журнал локальный, не распределённый; transport рассчитан на один процесс
backend, один Pi-совместимый сокет и одну активную операцию. Автоматической
сверки или межхостовой дедупликации нет.

`GET /api/health`: `worker_online` по-прежнему означает подключение legacy;
`pi_worker_online` означает отдельное подключение Pi с capability Guard,
требуемой маршрутом. Online означает подключение, а не свободу слота.

## Additive v2 capabilities (question/progress)

Новый Pi Worker передаёт заголовок `X-Pi-Worker-Capabilities: question,progress`.
Сервер принимает только корректные токены, игнорирует неизвестные и не
включает возможности для legacy v1 Worker. Если Worker объявил capability,
сервер добавляет в `PI_UNITY_ASSIGN` поле `accept` с включёнными токенами;
без него Worker не шлёт `PI_UNITY_QUESTION`/`PI_UNITY_PROGRESS`.

`PI_UNITY_PROGRESS` — нефинальное структурированное событие `{phase, message?}`
(фаза из фиксированного набора, сообщение ограничено длиной).
`PI_UNITY_QUESTION` — финальный ответ Unity Pi с блокирующим вопросом: те же
identity-поля (`version`, `run_id`, `request_id`, `task_id`), ограниченный список
`questions` и опциональная безопасная ссылка `link` (github.com tree URL, без
локального пути, diff или секрета). После него Unity/commit/push не выполняются;
Worker сохраняет локальный checkpoint `pi_question` и ждёт `PI_UNITY_ACK`.
Сервер в v2-маршруте сначала durable-сохраняет терминальный ответ, затем
подтверждает его ACK и только после этого освобождает слот. ACK не шлётся
старым v1 Worker без durable-обратного вызова.

После ответа в YouGile сервер публикует только сами вопросы, строит/сохраняет
immutable approved-bundle ревизию и ставит ту же задачу на validated wire resume:
`PI_UNITY_ASSIGN` содержит `prior_run` и `prior_request_id`. Worker продолжает
тот же `run_id`, проверяя локальный `pi_question` checkpoint (task/repo/ref/base/
HEAD/worktree fingerprint/lease) и не создаёт worktree заново. Mismatch, второй
блокирующий вопрос или неизвестный исход останавливают задачу на операторе без
повторного dispatch с нуля.

## Additive v2 capability `timeout_checkpointed`

Worker дополнительно объявляет capability `timeout_checkpointed` и, только если
`PI_UNITY_ASSIGN.accept` её содержит, может вернуть отдельный терминальный
`PI_UNITY_RESULT` со `status="timeout_checkpointed"` (не обычный
`reason="timeout"`). Перед этим он обязан доказательно подтвердить, что прежнее
дерево процессов Pi, включая потомков, остановлено, и записать локальный
checkpoint `pi_timeout` (те же identity/ref/base/HEAD/fingerprint/lease, что и у
`pi_question`). Если подтверждение невозможно — Worker fail closed и шлёт
обычный `failed`/`timeout`, не фабрикуя checkpoint.

Windows-реализация
`UnityWorker.confirm_pi_process_tree_stopped(path, run_id=..., request_id=...)`
опирается на per-run Job Object, который создаётся до запуска Pi и присваивается
недоверенному процессу ещё до исполнения его кода (breakaway запрещён). Гейт
возвращает proof-словарь только после того, как ОС подтверждает
`ActiveProcesses == 0` для этого exact-попытки; proof (`job_name`, `run_id`,
`request_id`) сохраняется в `pi_timeout` checkpoint как `process_tree` и
проверяется при Continue, без stale-bool и без сканирования имён/предков.
На POSIX/WSL гейт использует записанную идентичность попытки
(`process`: pid/pgid/sid/starttime) и `/proc`: живых членов группы он добивает
`SIGKILL`, а при отсутствии/переиспользовании идентичности fail-closed. Сервер при получении этого статуса durable-сохраняет резервацию,
привязывает её к prior `request_id` и отдаёт кнопку Continue ровно один раз:
следующий `PI_UNITY_ASSIGN` использует тот же `run_id`, новый `request_id` и
`prior_run`/`prior_request_id`; Worker атомарно consume'ит `pi_timeout` и не
replay'ит его автоматически.
