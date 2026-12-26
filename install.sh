#!/usr/bin/env bash
# Install from GitHub: curl -fsSL https://raw.githubusercontent.com/vort1xxx/buh_bot/main/install.sh | sudo bash
set -Eeuo pipefail

REPO_URL="https://github.com/vort1xxx/buh_bot.git"
REPO_BRANCH="main"
INSTALL_DIR="/opt/playerok-analytics"
SERVICE_USER="salesbot"
SERVICE_NAME="playerok-analytics.service"
SERVICE_PATH="/etc/systemd/system/$SERVICE_NAME"
COMMAND_PATH="/usr/local/bin/buh"
SCRIPT_DIR=""
if [[ -n ${BASH_SOURCE[0]:-} ]]; then
    SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
fi
WORK_DIR=""
STOPPED_SERVICE=0

info() { printf '\n[buh] %s\n' "$*"; }
die() { printf '\n[buh] Ошибка: %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'HELP'
Установка buh для Linux с systemd (Debian/Ubuntu, Fedora/Rocky/AlmaLinux).
  sudo bash install.sh           Установить последнюю версию main из GitHub
  sudo bash install.sh --local   Установить текущий локальный checkout
  sudo bash install.sh --help    Показать справку

Первый запуск запросит настройки через терминал. Без терминала заранее
заполните /opt/playerok-analytics/.env. Повторный запуск сохраняет .env и данные.
HELP
}

cleanup() {
    local result=$?
    trap - EXIT
    # Only remove the exact temporary directory created by this installer.
    if [[ -n $WORK_DIR && $WORK_DIR == /tmp/buh-install.* && -d $WORK_DIR && ! -L $WORK_DIR ]]; then
        rm -rf -- "$WORK_DIR"
    fi
    if (( result != 0 )); then
        printf '\n[buh] Установка не завершена. Настройки и база сохранены.\n' >&2
        if (( STOPPED_SERVICE )); then
            printf '[buh] Сервис оставлен остановленным. Исправьте ошибку и повторите установку.\n' >&2
        fi
    fi
    exit "$result"
}

check_host() {
    [[ $(uname -s) == Linux ]] || die "Установщик предназначен для Linux."
    (( EUID == 0 )) || die "Запустите установщик от root: sudo bash install.sh"
    command -v systemctl >/dev/null || die "Нужен Linux с systemd."
    [[ -d /run/systemd/system ]] || die "systemd не запущен (обычный Docker-контейнер не подходит)."
    [[ ! -L $INSTALL_DIR ]] || die "$INSTALL_DIR не должен быть символической ссылкой."
    mkdir -p /run/lock
    exec 9>/run/lock/buh-install.lock
    if command -v flock >/dev/null; then
        flock -n 9 || die "Другой установщик buh уже работает."
    fi
}

install_system_dependencies() {
    info "Устанавливаю системные зависимости"
    if command -v apt-get >/dev/null; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y python3 python3-venv python3-pip python3-dev build-essential libffi-dev \
            git curl ca-certificates util-linux
        if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            apt-get install -y python3.11 python3.11-venv python3.11-dev || \
                die "Нужен Python 3.11+. Используйте Debian 12+/Ubuntu 24.04+ или установите Python 3.11."
        fi
    elif command -v dnf >/dev/null; then
        dnf install -y python3 python3-pip python3-devel gcc libffi-devel git curl ca-certificates \
            shadow-utils util-linux tar
        if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            dnf install -y python3.11 python3.11-pip python3.11-devel || \
                die "Нужен Python 3.11+ в репозиториях вашего дистрибутива."
        fi
    else
        die "Автоматическая установка поддерживает apt-get и dnf."
    fi
    PYTHON=""
    for candidate in python3.11 python3.12 python3.13 python3; do
        if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            PYTHON=$(command -v "$candidate")
            break
        fi
    done
    [[ -n $PYTHON ]] || die "Не найден Python 3.11+."
}

fetch_source() {
    local mode=$1
    if [[ $mode == local ]]; then
        [[ -n $SCRIPT_DIR && -f $SCRIPT_DIR/pyproject.toml ]] || die "--local требует install.sh из checkout проекта."
        SOURCE_DIR=$SCRIPT_DIR
    else
        WORK_DIR=$(mktemp -d /tmp/buh-install.XXXXXXXX)
        info "Загружаю $REPO_URL ($REPO_BRANCH)"
        git clone --depth 1 --branch "$REPO_BRANCH" -- "$REPO_URL" "$WORK_DIR/source"
        SOURCE_DIR="$WORK_DIR/source"
    fi
    for required in pyproject.toml .env.example deploy/configure.py deploy/buh deploy/playerok-analytics.service deploy/buh-vpn.service deploy/update.py deploy/update-run.sh deploy/buh-update.service deploy/buh-update.timer; do
        [[ -f $SOURCE_DIR/$required ]] || die "В исходниках отсутствует $required. Обновите репозиторий."
    done
}

prepare_user() {
    if ! getent group "$SERVICE_USER" >/dev/null; then
        groupadd --system "$SERVICE_USER"
    fi
    if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
        useradd --system --gid "$SERVICE_USER" --home-dir "$INSTALL_DIR" --no-create-home \
            --shell /usr/sbin/nologin "$SERVICE_USER"
    fi
}

install_files() {
    # Stop before replacing Python modules or upgrading the active venv.
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        info "Останавливаю сервис перед обновлением"
        systemctl stop "$SERVICE_NAME"
        STOPPED_SERVICE=1
    fi
    install -d -m 0755 "$INSTALL_DIR"
    if [[ $(cd -- "$SOURCE_DIR" && pwd -P) != "$(cd -- "$INSTALL_DIR" && pwd -P)" ]]; then
        tar -C "$SOURCE_DIR" --exclude='.git' --exclude='.env' --exclude='.venv' \
            --exclude='data' --exclude='logs' --exclude='.reference' --exclude='.pytest_cache' \
            --exclude='vpn' --exclude='bin' --exclude='.updates' --exclude='.release' --exclude='.release-files' \
            --exclude='.ruff_cache' --exclude='__pycache__' --exclude='*.egg-info' -cf - . | \
            tar -C "$INSTALL_DIR" --no-same-owner -xf -
    fi
    for path in "$INSTALL_DIR/.env" "$INSTALL_DIR/data" "$INSTALL_DIR/logs"; do
        [[ ! -L $path ]] || die "Путь $path не должен быть символической ссылкой."
    done
    if [[ -L $INSTALL_DIR/.venv ]]; then
        case "$(readlink -f -- "$INSTALL_DIR/.venv")" in
            "$INSTALL_DIR"/.updates/venv-*) ;;
            *) die "Ссылка .venv должна вести на окружение автообновления внутри .updates." ;;
        esac
    fi
    install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
    # Existing databases/logs might have been created manually by root.
    chown -R -- "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
}

install_python_dependencies() {
    info "Устанавливаю Python-зависимости в .venv"
    if [[ -x $INSTALL_DIR/.venv/bin/python ]]; then
        "$INSTALL_DIR/.venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || \
            die "Существующая .venv использует старый Python. Переместите её и повторите установку."
    else
        "$PYTHON" -m venv "$INSTALL_DIR/.venv"
    fi
    "$INSTALL_DIR/.venv/bin/python" -m pip install --upgrade pip
    # The project pins PlayerokAPI to the tested commit in pyproject.toml.
    "$INSTALL_DIR/.venv/bin/python" -m pip install --upgrade "$INSTALL_DIR"
    info "Подготавливаю сертификаты PlayerokAPI"
    "$INSTALL_DIR/.venv/bin/python" -c 'from salesbot.playerok_assets import ensure_playerok_ca; ensure_playerok_ca()'
    info "Подготавливаю нативную TLS-библиотеку PlayerokAPI"
    "$INSTALL_DIR/.venv/bin/python" -c 'from tls_requests.models.libraries import TLSLibrary; TLSLibrary.load()'
}

configure_bot() {
    local options=()
    if [[ ! -f $INSTALL_DIR/.env ]]; then
        install -m 0600 "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
        options+=(--new)
    fi
    if [[ ! -f $SERVICE_PATH ]]; then
        options+=(--network-setup)
    fi
    info "Проверяю настройки (.env)"
    "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/deploy/configure.py" "$INSTALL_DIR/.env" "${options[@]}"
    chown "root:$SERVICE_USER" "$INSTALL_DIR/.env"
    chmod 0640 "$INSTALL_DIR/.env"
    (
        cd -- "$INSTALL_DIR"
        runuser -u "$SERVICE_USER" -- "$INSTALL_DIR/.venv/bin/python" -m salesbot.main --check
    )
}

create_service() {
    info "Создаю сервис systemd и команду buh"
    install -m 0644 "$INSTALL_DIR/deploy/playerok-analytics.service" "$SERVICE_PATH"
    install -m 0755 "$INSTALL_DIR/deploy/buh" "$COMMAND_PATH"
    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME"
    systemctl restart "$SERVICE_NAME"
    # Catch a process that immediately exits instead of reporting a successful install.
    sleep 2
    systemctl is-active --quiet "$SERVICE_NAME" || die "Сервис не запущен. Подробности: buh log"
    STOPPED_SERVICE=0
}

install_updater() {
    info "Включаю автообновление из GitHub каждые 30 минут"
    [[ ! -L $INSTALL_DIR/.updates ]] || die "Каталог .updates не должен быть ссылкой."
    install -d -m 0755 "$INSTALL_DIR/.updates" /usr/local/lib/buh
    install -m 0644 "$INSTALL_DIR/deploy/update.py" /usr/local/lib/buh/update.py
    install -m 0755 "$INSTALL_DIR/deploy/update-run.sh" /usr/local/lib/buh/update-run.sh
    install -m 0644 "$INSTALL_DIR/deploy/buh-update.service" /etc/systemd/system/buh-update.service
    install -m 0644 "$INSTALL_DIR/deploy/buh-update.timer" /etc/systemd/system/buh-update.timer
    "$INSTALL_DIR/.venv/bin/python" /usr/local/lib/buh/update.py --record "$SOURCE_DIR"
    systemctl daemon-reload
    systemctl enable --now buh-update.timer
}

main() {
    local mode=remote
    case "${1:-}" in
        --help|-h) usage; return ;;
        --local) mode=local ;;
        "") ;;
        *) die "Неизвестный аргумент. Справка: bash install.sh --help" ;;
    esac
    (( $# <= 1 )) || die "Слишком много аргументов."
    umask 022
    trap cleanup EXIT
    check_host
    install_system_dependencies
    fetch_source "$mode"
    prepare_user
    install_files
    install_python_dependencies
    configure_bot
    create_service
    install_updater
    info "Установка завершена. Отправьте /start своему Telegram-боту."
    printf '\n  buh start      — запустить\n  buh stop       — остановить\n  buh restart    — перезапустить\n  buh status     — состояние\n  buh log        — журнал бота (Ctrl+C — выход)\n  buh update     — проверить обновления сейчас\n  buh update-log — журнал обновлений\n  buh api-key    — установить/заменить API-ключ Playerok\n  buh vless      — установить/заменить VLESS\n  buh vless status — статус VLESS\n  buh vless off  — отключить VLESS\n\n'
}

if [[ -z ${BASH_SOURCE[0]:-} || ${BASH_SOURCE[0]} == "$0" ]]; then
    main "$@"
fi
