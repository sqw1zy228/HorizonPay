"""Змінити пароль прихованої панелі. Запускати на сервері: python3 set_password.py
Після зміни перезапустіть server.py."""
import getpass, sys
from pathlib import Path

from gate import write_config

CONFIG = Path(__file__).resolve().parent / "panel.secret.json"


def main():
    password = getpass.getpass("Новий пароль (від 12 символів): ")
    if len(password) < 12:
        sys.exit("Пароль закороткий.")
    if password != getpass.getpass("Ще раз: "):
        sys.exit("Паролі не збігаються.")
    write_config(CONFIG, password)
    print("Готово. Перезапустіть server.py.")


if __name__ == "__main__":
    main()
