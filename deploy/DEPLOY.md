# Деплой на сервер — jobfinder

Вариант А: доступ по SSH-ключу, отдельный пользователь, без root.

## Что нужно для развёртывания

1. **IP-адрес** сервера.
2. **Имя пользователя** для деплоя (например, `deploy`).
3. **Пара SSH-ключей**, сгенерированная на локальной машине:
   ```powershell
   ssh-keygen -t ed25519 -f $env:USERPROFILE\.ssh\jobfinder_deploy
   ```
   Приватная часть остаётся на локальной машине в `$env:USERPROFILE\.ssh\jobfinder_deploy`.
   Публичную (`jobfinder_deploy.pub`) добавляем на сервер:
   ```bash
   ssh deploy@IP 'mkdir -p ~/.ssh && chmod 700 ~/.ssh'
   # затем вставить содержимое .pub в ~/.ssh/authorized_keys
   ```

## Шаг 1. Создание пользователя на сервере от root

```bash
adduser deploy
usermod -aG sudo deploy
```

Дальше все шаги — от пользователя `deploy`.

## Шаг 2. Базовый hardening (один раз)

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-venv python3-pip git ufw fail2ban
```

SSH только по ключам — проверь `/etc/ssh/sshd_config`:

```
PasswordAuthentication no
PermitRootLogin no
```

```bash
sudo systemctl restart ssh
sudo ufw allow OpenSSH
sudo ufw enable
sudo systemctl enable --now fail2ban
```

⚠️ Перед `ufw enable` убедись, что SSH-порт открыт, иначе потеряешь доступ.

## Шаг 3. Каталог и код

```bash
sudo mkdir -p /opt/jobfinder
sudo chown deploy:deploy /opt/jobfinder
```

Код заливаем с локальной машины (powershell):

```powershell
cd path\to\jobfinder
# .env, .venv, jobfinder.db, __pycache__ не передаём
```

## Шаг 4. Окружение

```bash
cd /opt/jobfinder
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env            # вписать токен и OWNER_ID
chmod 600 .env
```

## Шаг 5. Проверка перед запуском

```bash
.venv/bin/python test_filter.py
.venv/bin/python check_channels.py
```

## Шаг 6. Служба systemd

```bash
sudo cp deploy/jobfinder.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now jobfinder
sudo systemctl status jobfinder
journalctl -u jobfinder -f
```

## Шаг 7. Обновление кода в будущем

```bash
cd /opt/jobfinder
# новый код (git pull или scp)
.venv/bin/pip install -r requirements.txt
sudo systemctl restart jobfinder
```

## Важно про регион сервера

Если сервер в РФ и Telegram API отвечает медленно или обрывается —
бот будет терять соединение. Проверь до запуска:

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://api.telegram.org
```

`200` или `401` (без токена) — нормально. Таймауты — проблема, нужно
пробовать другой регион или провайдера с маршрутом до Telegram.
