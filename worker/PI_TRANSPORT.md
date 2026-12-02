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
автоматический retry или replay результата. Операторская остановка в `submitted`
идёт отдельным кадром `PI_UNITY_STOP` (см. ниже): слот освобождается только после
`stopped_checkpointed` с полной корреляцией, durable-записи и ACK. Отправленный
STOP и разрыв сокета до валидного терминала остановку **не доказывают**: Continue
не обещается, резервация не снимается, исход сверяется вручную по журналу и
remote.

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

## Additive v2 capability `stop_checkpointed`

Возможность «Остановить → Продолжить» на этапе реализации Pi v2. Это
дополнение к `pi-unity.v1`: `version`, имя субпротокола и формат существующих
кадров не меняются, старый Worker без capability новых кадров не получает.

### Capability и `accept`

Worker объявляет `stop_checkpointed` в `X-Pi-Worker-Capabilities` (текущий
воркер: `question,progress,timeout_checkpointed,stop_checkpointed,cleanup`).
Сервер включает токен в `accept` конкретного `PI_UNITY_ASSIGN`; разрешение на
Stop берётся **из `accept` этого назначения**, а не из заголовка живого
соединения. Без токена в `accept` сервер не отправляет `PI_UNITY_STOP`, а
`PI_UNITY_RESULT` со `status="stopped_checkpointed"` не принимает.

Continue согласует `accept` заново: новый `PI_UNITY_ASSIGN` продолжения несёт
новый `request_id`, `prior_run`/`prior_request_id` прежней попытки и свой
список `accept`. При Continue `run_id` переиспользуется, поэтому одного
совпадения `run_id` для адресации кадра недостаточно.

### Кадр `PI_UNITY_STOP`

| Поле | Значение |
|---|---|
| `type` | `PI_UNITY_STOP` |
| `version` | `1` |
| `run_id` | `run_id` текущего назначения (32 hex) |
| `request_id` | `request_id` текущего назначения (32 hex) |
| `task_id` | `task_id` текущего назначения |

Поля берутся из `PI_UNITY_ASSIGN` попытки дословно: сервер собирает кадр из
корреляции уже отправленного назначения и отправляет его **только по сокету
этой попытки** и **только после возврата отправки ASSIGN** — STOP не обгоняет
ASSIGN. На попытку уходит максимум один кадр; повторный запрос Stop отдаёт уже
сохранённый исход отправки, второй кадр не отправляется.

Исход отправки (`PiWorkerTransport.stop`) различает три случая:
`STOP_SENT` — кадр ушёл; `STOP_ALREADY_COMPLETED` — попытка уже приняла
терминальный ответ и не останавливается повторно; `STOP_UNCERTAIN` — нет
активной попытки с этими ID, нет `stop_checkpointed` в `accept` назначения,
ASSIGN ещё не подтверждён, сокет недоступен или отправка бросила исключение.
Неопределённая отправка не освобождает слот.

### Приём STOP воркером

Для каждой попытки создаётся отдельное состояние Stop (`PiAttemptStop`) из
`accept` этого ASSIGN. Воркер принимает кадр только когда:

- для текущей попытки открыт Stop и `stop_checkpointed` был в её `accept`;
- кадр валиден по `valid_stop` и совпадает по **полной** корреляции
  `version`+`run_id`+`request_id`+`task_id` (значение и тип) с текущим
  назначением и ещё не запрашивался.

Повторный, чужой, запоздалый кадр (в том числе тот же `run_id` со старым
`request_id`), кадр без согласованной capability и кадр после закрытия окна Pi
игнорируются молча: ответ на них не отправляется, вторая остановка не
запускается.

У попытки один владелец терминального исхода. Stop конкурирует со штатным
завершением Pi, вопросом и deadline; если победил уже полученный результат Pi,
сохраняется его обычный исход. Stop отменяет только задачу `run_pi`, давая
раннеру выполнить собственный мягкий shutdown (тот же путь, что soft-deadline),
и не отменяет задачу назначения. Владелец исхода дожидается shutdown, получает
proof дерева процессов до `_end_pi_containment` и отправляет **один** терминал.
После штатного выхода из Pi (окно закрыто) STOP не прерывает Unity, commit и
push и не превращает их результат в `stopped_checkpointed`.

### Терминалы Stop

Порядок для принятого Stop: shutdown раннера → proof дерева → запись журнала с
`pi_session` → один `PI_UNITY_RESULT`. Новый терминал несёт только корреляцию и
статус: без `reason`, `error`, сессии, proof, локальных путей и диагностики, и
не маркируется как timeout.

| `status` | Условие | Дополнительные поля |
|---|---|---|
| `stopped_checkpointed` | есть валидная persisted `pi_session`; дерево процессов попытки доказательно остановлено; журнал `.pi-runs/<run_id>.json` записан со `status="pi_stopped"` | нет |
| `failed` | нет сохранённой сессии — известный непродолжаемый исход | `reason:"unknown"`, `error:"Pi Unity stop has no persisted session"` |
| `uncertain` | дерево не подтверждено | `reason:"unknown"`, `error:"Pi Unity stop was not confirmed"` |
| `uncertain` | журнал не удалось записать (в том числе невалидный терминал) | `reason:"unknown"`, `error:"Pi Unity stop checkpoint could not be saved"` |

Журнал остановки `.pi-runs/<run_id>.json` содержит `status="pi_stopped"`,
`pi_session` и `checkpoint` с `phase="pi_stopped"`: identity (task/run/request),
`branch_name`, repo/ref/base/HEAD, `lease`, fingerprint сохранённого worktree и
`process_tree` с proof для точных `run_id`/`request_id`. `checkpoint.phase`
отличает остановку от `pi_timeout`. Возобновление идёт общим путём
`pi_timeout`/`pi_stopped`: `assign_pi_resume` проверяет сессию, proof, точные
prior IDs, checkout, fingerprint и lease, однократно consume'ит чекпоинт и
перезапускает Pi с тем же `session_id` в том же worktree, без
`prepare_pi_worktree`.

### Сервер: приём терминала, ACK и слот

Сервер принимает `stopped_checkpointed` только если для этой попытки заранее
запрошен Stop (durable-флаг `stop_requested`), `stop_checkpointed` был в
`accept` назначения и совпали сокет и полная корреляция
`version`+`run_id`+`request_id`+`task_id`. Невалидный, неожиданный (без Stop),
повторный или пришедший с чужого сокета терминал игнорируется: состояние не
меняется, слот не освобождается. Разрыв сокета терминалом не считается.

Для валидного подтверждения сервер durable-сохраняет `phase="stopped"`,
`held_from="submitted_stopped"`, `worker_checkpoint_kind="stop"` и причину
`operator_stop`, очищает pending, отправляет `PI_UNITY_ACK` **после**
durable-записи и только затем освобождает транспортный слот. Запись об
операторской остановке и уведомление формируются один раз и не через
timeout-ветку. Если гонку выиграл другой терминал, pending тоже снимается, но
исход не переписывается и уведомления об успешном Stop нет.

**Физический слот и привязка Continue различаются.** При подтверждённом Stop
эксклюзивная резервация (`durable_reserve`) снимается и слот после ACK
освобождается — другая задача может занять воркер, пока оператор решает, —
но durable-привязка к прежним `run_id`/`request_id` остаётся в строке задачи.
Явный Continue продолжает ту же попытку: новый `PI_UNITY_ASSIGN` с тем же
`run_id`, новым `request_id`, `prior_run`/`prior_request_id` прежней попытки.
Worktree подтверждённой остановки защищён от очистки: прямой cleanup для
`stopped/submitted_stopped` отклоняется.

При **неподтверждённом** исходе — `STOP_UNCERTAIN` (сбой отправки), разрыв до
валидного терминала, рестарт backend в pending — Continue не обещается,
автоматического рестарта нет, эксклюзивная резервация не снимается преждевременно,
а задача уходит оператору на ручную сверку по журналу `.pi-runs/<run_id>.json` и
remote. Поздний терминал не перезаписывает уже сверенную или новую попытку.

Управление (`/pi/control`, действие Stop) в `submitted` для назначения с
согласованной capability: после проверки control-checkpoint и актуальности
строки сервер сохраняет `stop_requested` и отправляет STOP, фаза остаётся
`submitted`, слот удерживается, job не отменяется. Ответ — HTTP 200,
`action="stop"`, `status="stop_requested"`; повтор с актуальным токеном даёт тот
же 200 без второй отправки, устаревший токен — 409 без кадра. 200 означает
«запрос принят», а не «процессы остановлены». Прежние ответы 202 для `dispatch`
и других действий не меняются; Worker без `stop_checkpointed` Stop не получает.

### Граница остановки

Stop останавливает раннер Pi (мягкий shutdown, как soft-deadline), а не Unity,
commit или push. Pi завершается между шагами: локальные изменения остаются в
worktree, публикация не выполняется и не отменяется задним числом.

### Примеры кадров

ASSIGN с согласованной capability (фрагмент):

```json
{"type": "PI_UNITY_ASSIGN", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42,
 "branch_name": "Agent-Orchestrator/task-42", "accept": ["progress", "question", "stop_checkpointed", "timeout_checkpointed"]}
```

STOP по этой попытке:

```json
{"type": "PI_UNITY_STOP", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42}
```

Подтверждённая остановка:

```json
{"type": "PI_UNITY_RESULT", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42,
 "status": "stopped_checkpointed"}
```

Отказы:

```json
{"type": "PI_UNITY_RESULT", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42,
 "status": "failed", "reason": "unknown", "error": "Pi Unity stop has no persisted session"}
```

```json
{"type": "PI_UNITY_RESULT", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42,
 "status": "uncertain", "reason": "unknown", "error": "Pi Unity stop was not confirmed"}
```

```json
{"type": "PI_UNITY_RESULT", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42,
 "status": "uncertain", "reason": "unknown", "error": "Pi Unity stop checkpoint could not be saved"}
```

ACK сервера после durable-записи (та же корреляция):

```json
{"type": "PI_UNITY_ACK", "version": 1, "run_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
 "request_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0", "task_id": 42}
```
