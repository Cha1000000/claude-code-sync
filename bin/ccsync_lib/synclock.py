"""Замок на работу с хранилищем: не два sync сразу.

`git pull --rebase --autostash` и `git add/commit/push` меняют `.git` целиком,
поэтому два процесса синхронизации одновременно недопустимы: один получит
`index.lock`, второй уйдёт в полу-состояние, и коммит молча не создастся.

Замок — `flock(2)` на файле внутри `.git` хранилища. В отличие от «создать
файл, если его нет», ядро снимает его само при смерти процесса: протухших
замков не бывает, а гонки «снял чужой и создал свой» — тоже.

Файл лежит в `.git`, а не в каталоге конфигурации: `.git` не отслеживается
git'ом, поэтому замок не попадает ни в `git status`, ни в коммиты, ни в
снимок машины. Копия хранилища для `--dry-run` запирается отдельно — это
временный каталог, он всё равно выбрасывается.

Ждать или нет решает вызывающий: у хука времени мало, у человека — сколько
угодно.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

SYNC_LOCK_NAME = "ccsync-sync.lock"

# Windows не знает flock; там остаётся прежнее поведение — без замка.
try:
	import fcntl
except ImportError:  # pragma: no cover - Windows
	fcntl = None  # type: ignore[assignment]


class SyncBusy(RuntimeError):
	"""Хранилище занято другой синхронизацией."""


class SyncLock:
	"""Держать замок, пока жив объект. Использовать как контекстный менеджер."""

	def __init__(self, vault_root: Path, *, timeout: float = 0.0) -> None:
		vault_root = Path(vault_root)
		# У рабочего дерева git-worktree `.git` — файл; тогда кладём замок рядом.
		git_dir = vault_root / ".git"
		self.path = (git_dir if git_dir.is_dir() else vault_root) / SYNC_LOCK_NAME
		self.timeout = max(0.0, timeout)
		self._handle: int | None = None

	def __enter__(self) -> "SyncLock":
		if fcntl is None:
			return self
		self.path.parent.mkdir(parents=True, exist_ok=True)
		# Открываем, не обрезая: содержимое — только для диагностики.
		handle = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
		deadline = time.monotonic() + self.timeout
		while True:
			try:
				fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
				break
			except OSError:
				if time.monotonic() >= deadline:
					os.close(handle)
					raise SyncBusy(f"хранилище занято: {self.path}")
				time.sleep(0.5)
		try:
			os.ftruncate(handle, 0)
			os.write(handle, str(os.getpid()).encode())
		except OSError:
			pass
		self._handle = handle
		return self

	def __exit__(self, *exc_info: object) -> None:
		if self._handle is None:
			return
		try:
			fcntl.flock(self._handle, fcntl.LOCK_UN)
		finally:
			os.close(self._handle)
			self._handle = None

	# Переживает ли замок выход из блока — нет. Отдельного release не нужно:
	# закрытие дескриптора снимает flock и на аварийном выходе.
