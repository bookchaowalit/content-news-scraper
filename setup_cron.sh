#!/usr/bin/env bash
# Install a domain-owned RSS collector for book-news-scraping.
# This does not remove the compatibility scheduler in book-job-scraping.
#
# Usage:
#   SOLO_DATA_LAKE_ROOT=/path/to/solo-data-lake \
#   SOLO_BOOK_DEV_ROOT=/path/to/book-dev \
#   SOLO_EMPIRE_DATA_LAKE_URI=/absolute/path/to/lake bash setup_cron.sh plan
#   bash setup_cron.sh install
#   bash setup_cron.sh remove
#   bash setup_cron.sh status

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
CRON_TAG="# book-news-scraping-feeds"
LOCK_FILE="${PROJECT_DIR}/data/news-feeds.lock"
LOG_FILE="${PROJECT_DIR}/data/logs/cron.log"

# The collector owns source access, while the data-lake runtime owns the
# lake replay and health gate. Locate it only through SOLO_DATA_LAKE_ROOT.
LAKE_RUNTIME_ROOT="${SOLO_DATA_LAKE_ROOT:-}"
CONTROL_PLANE_RUNNER="${LAKE_RUNTIME_ROOT:+${LAKE_RUNTIME_ROOT}/infra/scripts/data_lake/run_news_capture.py}"
PYTHON_WRAPPER="${LAKE_RUNTIME_ROOT:+${LAKE_RUNTIME_ROOT}/infra/scripts/setup/run-python3.sh}"

shell_quote() {
    printf '%q' "$1"
}

require_control_plane() {
    if [ -z "${LAKE_RUNTIME_ROOT}" ] || [ ! -f "${CONTROL_PLANE_RUNNER}" ]; then
        echo "Set SOLO_DATA_LAKE_ROOT to a data-lake checkout (news control-plane runner not found)" >&2
        return 1
    fi
    if [ ! -f "${PYTHON_WRAPPER}" ]; then
        echo "Cannot find data-lake Python wrapper: ${PYTHON_WRAPPER}" >&2
        return 1
    fi
    LAKE_RUNTIME_ROOT="$(cd -- "${LAKE_RUNTIME_ROOT}" && pwd)"
    CONTROL_PLANE_RUNNER="${LAKE_RUNTIME_ROOT}/infra/scripts/data_lake/run_news_capture.py"
    PYTHON_WRAPPER="${LAKE_RUNTIME_ROOT}/infra/scripts/setup/run-python3.sh"
}

require_python_runtime() {
    require_control_plane
    if ! "${PYTHON_WRAPPER}" -c "import duckdb, feedparser, pyarrow" >/dev/null 2>&1; then
        echo "Refusing cron install: data-lake Python runtime is missing data-lake/feedparser dependencies" >&2
        return 1
    fi
}

require_lake_for_install() {
    local lake_uri="${SOLO_EMPIRE_DATA_LAKE_URI:-}"
    if [ -z "${lake_uri}" ]; then
        echo "Refusing cron install: set SOLO_EMPIRE_DATA_LAKE_URI to a writable shared lake" >&2
        return 1
    fi
    # Object-store URIs are validated by the data-lake runtime. Local paths
    # must already exist and be writable; installation never creates a new
    # unreviewed lake boundary.
    case "${lake_uri}" in
        *://*) return 0 ;;
    esac
    if [ ! -d "${lake_uri}" ] || [ ! -w "${lake_uri}" ]; then
        echo "Refusing cron install: lake path is missing or not writable: ${lake_uri}" >&2
        return 1
    fi
}

cron_entry() {
    local lake_uri="$1"
    local book_dev_root="$2"
    require_control_plane
    printf '15 */2 * * * cd %s && SOLO_BOOK_DEV_ROOT=%s %s %s --lake-uri %s --lock-path %s --limit 50 --attempts 2 --collector-timeout-seconds 120 --json >> %s 2>&1 %s\n' \
        "$(shell_quote "${LAKE_RUNTIME_ROOT}")" \
        "$(shell_quote "${book_dev_root}")" \
        "$(shell_quote "${PYTHON_WRAPPER}")" \
        "$(shell_quote "${CONTROL_PLANE_RUNNER}")" \
        "$(shell_quote "${lake_uri}")" \
        "$(shell_quote "${LOCK_FILE}")" \
        "$(shell_quote "${LOG_FILE}")" \
        "${CRON_TAG}"
}

install_cron() {
    require_python_runtime
    require_lake_for_install
    if [ -z "${SOLO_BOOK_DEV_ROOT:-}" ] || [ ! -d "${SOLO_BOOK_DEV_ROOT}/github/bookchaowalit" ]; then
        echo "Refusing cron install: set SOLO_BOOK_DEV_ROOT to the folder containing github/bookchaowalit" >&2
        return 1
    fi
    local book_dev_root entry
    book_dev_root="$(cd -- "${SOLO_BOOK_DEV_ROOT}" && pwd)"
    entry="$(cron_entry "${SOLO_EMPIRE_DATA_LAKE_URI}" "${book_dev_root}")"
    mkdir -p "${PROJECT_DIR}/data/logs" "${PROJECT_DIR}/data/exported"
    {
        crontab -l 2>/dev/null | grep -Fv -- "${CRON_TAG}" || true
        printf '%s\n' "${entry}"
    } | crontab -
    echo "Cron installed every 2 hours at minute 15"
    echo "Control plane: ${CONTROL_PLANE_RUNNER}"
    echo "Lake: ${SOLO_EMPIRE_DATA_LAKE_URI}"
    echo "Log: ${LOG_FILE}"
}

show_plan() {
    require_control_plane
    local lake_uri="${SOLO_EMPIRE_DATA_LAKE_URI:-SET_SOLO_EMPIRE_DATA_LAKE_URI}"
    echo "Scheduler plan (not installed)"
    echo "Schedule: every 2 hours at minute 15"
    echo "Lake: ${lake_uri}"
    echo "Command:"
    cron_entry "${lake_uri}" "${SOLO_BOOK_DEV_ROOT:-SET_SOLO_BOOK_DEV_ROOT}"
}

remove_cron_silent() {
    crontab -l 2>/dev/null | grep -v "${CRON_TAG}" | crontab - 2>/dev/null || true
}

remove_cron() {
    remove_cron_silent
    echo "Cron removed"
}

show_status() {
    if crontab -l 2>/dev/null | grep -q "${CRON_TAG}"; then
        crontab -l | grep "${CRON_TAG}"
        echo "Status: ACTIVE"
    else
        echo "Status: NOT INSTALLED"
    fi
}

# With no action, print the read-only plan. Installation remains explicit.
case "${1:-plan}" in
    plan) show_plan ;;
    install) install_cron ;;
    remove) remove_cron ;;
    status) show_status ;;
    *)
        echo "Usage: $0 {plan|install|remove|status}"
        exit 1
        ;;
esac
