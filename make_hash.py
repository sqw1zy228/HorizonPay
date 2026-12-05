"""Створює хеш пароля панелі для змінної PANEL_HASH. Запуск: python3 make_hash.py
Працює на будь-якому комп'ютері з Python 3. Сам пароль нікуди не зберігається і не друкується."""
import getpass, hashlib, secrets, sys


def main():
    password = getpass.getpass("Пароль панелі (від 12 символів): ")
    if len(password) < 12:
        sys.exit("Пароль закороткий.")
    if password != getpass.getpass("Ще раз: "):
        sys.exit("Паролі не збігаються.")
    salt = secrets.token_bytes(24)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**27)
    print("\nВставте це значення в Render, змінна PANEL_HASH:\n")
    print(salt.hex() + ":" + digest.hex())


if __name__ == "__main__":
    main()
