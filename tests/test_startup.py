"""Запуск без токена: понятная подсказка, а не длинная ошибка aiogram."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("token", ["", "опечатка-в-токене"])
def test_bad_token_gives_clear_message(token):
    """Пустой или кривой BOT_TOKEN — выход с подсказкой про .env.example."""
    env = {**os.environ, "BOT_TOKEN": token}  # переменная окружения главнее файла .env
    result = subprocess.run(
        [sys.executable, "-c", "import main"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60, check=False,
    )

    assert result.returncode == 1
    assert "BOT_TOKEN не задан или в нём опечатка" in result.stderr
    assert "Traceback" not in result.stderr
