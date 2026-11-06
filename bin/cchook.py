#!/usr/bin/env python3
"""Единая точка входа для хуков Claude Code — одинаковая на всех ОС.

Раньше хуки были shell-однострочниками:

    (timeout 120 python3 ~/claude-code-sync/bin/ccsync.py push session --quiet >/dev/null 2>&1 &) || true

В нативной Windows от этой строки не работает ничего: `~` не раскрывается,
`python3` называется иначе, `2>/dev/null` и `|| true` — синтаксис sh, а `timeout`
там вообще утилита паузы. Поэтому таймаут, фоновый запуск и подавление ошибок
переехали сюда, в Python, а в settings.json остаётся простой вызов:

    <интерпретатор> <хранилище>/bin/cchook.py session-start

Хук никогда не мешает работать: любая ошибка гасится, код возврата всегда 0.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN_DIR))

CCSYNC = BIN_DIR / "ccsync.py"
SESSION_CONTEXT = BIN_DIR / "session-context.py"

# Действие → (аргументы ccsync, таймаут в секундах, запускать ли в фоне)
#
# session-end тоже в фоне: Claude Code держит SessionEnd в общем бюджете
# (жёсткий потолок 60 с, значение "timeout" из settings его не поднимает),
# а push большой сессии дольше. В фоне push переживает выход и потолок.
# От двух синхронизаций сразу защищает замок внутри ccsync (synclock).
ACTIONS = {
	"session-start": (["pull", "--quiet", "--no-autobind"], 25, False),
	"session-end": (["push", "all", "--quiet"], 180, True),
	"stop": (["push", "session", "--debounce", "300", "--quiet"], 120, True),
}


def python_executable() -> str:
	"""Интерпретатор, которым запускать дочерние процессы."""
	return sys.executable or "python3"


def read_payload() -> tuple[str, dict]:
	"""Прочитать JSON, который Claude Code передаёт хуку на stdin.

	Возвращает и исходный текст, и разобранный словарь: текст нужен, чтобы
	передать payload дальше стороннему скрипту-хуку (тот читает свой stdin сам),
	а словарь — чтобы достать session_id.
	"""
	if sys.stdin is None or sys.stdin.isatty():
		return "", {}
	try:
		raw = sys.stdin.read()
	except Exception:
		return "", {}
	if not raw.strip():
		return raw, {}
	try:
		data = json.loads(raw)
	except (json.JSONDecodeError, ValueError):
		return raw, {}
	return raw, data if isinstance(data, dict) else {}


def run_quiet(args: list[str], timeout: int, payload: str = "") -> None:
	"""Выполнить и проглотить любой исход: хук не имеет права ломать сессию."""
	try:
		subprocess.run(
			args,
			timeout=timeout,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			input=payload,
			text=True,
		)
	except Exception:
		pass


def run_detached(args: list[str]) -> None:
	"""Запустить в фоне, не дожидаясь: аналог `( … & )`, но кроссплатформенно."""
	kwargs: dict = {
		"stdout": subprocess.DEVNULL,
		"stderr": subprocess.DEVNULL,
		"stdin": subprocess.DEVNULL,
	}
	if os.name == "nt":
		# Не открывать консольное окно и отвязать от процесса-родителя.
		kwargs["creationflags"] = (
			getattr(subprocess, "CREATE_NO_WINDOW", 0)
			| getattr(subprocess, "DETACHED_PROCESS", 0)
		)
	else:
		kwargs["start_new_session"] = True
	try:
		subprocess.Popen(args, **kwargs)
	except Exception:
		pass


def emit_session_context(payload: dict) -> None:
	"""Напечатать блок «на какой ты машине» — он попадает Клоду в контекст.

	Id открываемой сессии нужен, чтобы предупредить, если у неё на другой
	машине остались неотправленные записи: тогда здесь открыта устаревшая копия.
	"""
	command = [python_executable(), str(SESSION_CONTEXT)]
	session_id = str(payload.get("session_id") or "").strip()
	if session_id:
		command += ["--session", session_id]
	try:
		result = subprocess.run(
			command,
			timeout=20,
			capture_output=True,
			text=True,
			encoding="utf-8",
			errors="replace",
		)
		if result.stdout:
			sys.stdout.write(result.stdout)
	except Exception:
		pass


def engine_update_running() -> bool:
	"""Идёт ли обновление движка: файлы bin/ в этот момент меняются, трогать их нельзя."""
	try:
		from ccsync_lib import engine, identity

		return engine.is_locked(identity.claude_config_dir())
	except Exception:
		return False


def sweep_forgotten(*, skip_current: bool) -> None:
	"""Удалить локальные транскрипты забытых сессий. Молча — как и всё в хуке."""
	try:
		from ccsync_lib import identity, ignore

		ignore.sweep_local(identity.claude_config_dir(), skip_current=skip_current)
	except Exception:
		pass


def run_push_in_background(action: str, session_id: str = "") -> int:
	"""Тело фонового push: дождаться свободного хранилища и отработать.

	Замок берёт сам ccsync (synclock) — здесь только ожидание, чтобы не
	потерять push, если соседний процесс ещё не закончил.
	"""
	if action not in ACTIONS:
		return 0
	args, timeout, _ = ACTIONS[action]
	command = [python_executable(), str(CCSYNC), *args]
	if session_id and args and args[0] == "push":
		command += ["--session", session_id]
	run_quiet(command, timeout)
	return 0


def main(argv: list[str]) -> int:
	if os.name == "nt":
		# Консоль Windows по умолчанию не в UTF-8, а в выводе кириллица.
		for stream in (sys.stdout, sys.stderr):
			try:
				stream.reconfigure(encoding="utf-8", errors="replace")
			except Exception:
				pass

	action = argv[1] if len(argv) > 1 else ""

	# Внутренний режим фонового push. session_id передаём явно: без него
	# ccsync возьмёт самый свежий транскрипт проекта и при двух открытых
	# сессиях может отправить чужую.
	if action == "--push-in-background":
		return run_push_in_background(argv[2] if len(argv) > 2 else "",
									   argv[3] if len(argv) > 3 else "")

	raw_payload, payload = read_payload()

	# Запуски из виджета DMS Agent (Джарвис) в хранилище не едут — ни в приватной
	# папке агента, ни в проектах, куда его направили настройкой Working directory.
	# Плагин ставит DMS_AGENT=1 всем своим вызовам claude.
	if action in ACTIONS and os.environ.get("DMS_AGENT"):
		return 0

	# Универсальный режим: тихо запустить сторонний python-скрипт-хук.
	# Нужен, чтобы чужие хуки не приходилось писать shell-однострочниками
	# вида `python3 … 2>/dev/null || true`, которые в Windows не работают.
	# Payload передаём дальше: такие скрипты читают его из своего stdin.
	if action == "run":
		script = argv[2] if len(argv) > 2 else ""
		if script and Path(script).exists():
			run_quiet([python_executable(), script, *argv[3:]], 60, raw_payload)
		return 0

	if action not in ACTIONS:
		# Неизвестное действие — молча выходим: хук не место для ругани.
		return 0

	if engine_update_running():
		# Обновление движка заменяет bin/ — синхронизацию пропускаем, догонит
		# следующий хук. Контекст сессии выдаём как обычно: он ничего не пишет.
		if action == "session-start":
			emit_session_context(payload)
		return 0

	args, timeout, detached = ACTIONS[action]
	command = [python_executable(), str(CCSYNC), *args]
	# Id сессии из payload точнее, чем «самый свежий транскрипт в каталоге»:
	# при двух сессиях в одном проекте иначе можно отправить чужую.
	session_id = str(payload.get("session_id") or "").strip()
	if session_id and args and args[0] == "push":
		command += ["--session", session_id]
	if detached:
		# Замок берёт и держит уже сам фоновый процесс: родитель к моменту
		# освобождения может умереть, а замок с чужим PID станет мусором.
		run_detached([python_executable(), str(Path(__file__).resolve()),
					  "--push-in-background", action, session_id])
	else:
		run_quiet(command, timeout)

	if action == "session-end":
		# Сессия закрыта — можно убрать транскрипты, которые ждали её конца.
		# Делаем синхронно (это быстро): push уже ушёл в фон, а сам хук
		# возвращается сразу.
		sweep_forgotten(skip_current=False)
	if action == "session-start":
		# Добиваем случай, когда сессию прибили жёстко и SessionEnd не отработал.
		sweep_forgotten(skip_current=True)
		# Не чаще раза в сутки спросит у публичного репозитория, нет ли нового
		# выпуска движка; сам себя ограничивает и молчит при любой неудаче.
		run_detached([python_executable(), str(CCSYNC), "--quiet", "engine", "check"])
		emit_session_context(payload)
	return 0


if __name__ == "__main__":
	raise SystemExit(main(sys.argv))
