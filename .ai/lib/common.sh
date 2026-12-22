#!/usr/bin/env bash
# lib/common.sh - Core shared environment, path resolution, and logging utilities
set -Eeuo pipefail

# Error trap reporting exact line and failing command
setup_err_trap() {
    trap 'printf "[!] Error on line %d: command \"%s\" exited with status %d\n" "$LINENO" "$BASH_COMMAND" "$?" >&2' ERR
}

# Structured logging functions (directed to stderr for safe command substitution)
log_info()    { printf "[*] %s\n" "$*" >&2; }
log_success() { printf "[✓] %s\n" "$*" >&2; }
log_warn()    { printf "[!] Warning: %s\n" "$*" >&2; }
log_error()   { printf "[!] Error: %s\n" "$*" >&2; }

# Command runner supporting dry-run
DRY_RUN="${DRY_RUN:-false}"
run_cmd() {
    if [[ "${DRY_RUN}" == "true" ]]; then
        printf "[DRY-RUN] Would execute: %s\n" "$*"
        return 0
    fi
    "$@"
}

# Safe regex escape helper (also escapes '/' and '|' for sed address delimiters)
escape_regex() {
    printf '%s\n' "$1" | sed 's#[.[\*^$()+?{|/]#\\&#g'
}

# Normalize a directory path (expand leading ~, resolve relative paths, strip trailing slashes)
normalize_dir_path() {
    local p="$1"
    if [[ "${p}" == "~" ]]; then
        p="${HOME}"
    elif [[ "${p}" == "~/"* ]]; then
        p="${HOME}/${p#~/}"
    fi

    if command -v realpath >/dev/null 2>&1; then
        local resolved
        if resolved="$(realpath -m -- "${p}" 2>/dev/null)" && [[ -n "${resolved}" ]]; then
            printf '%s\n' "${resolved}"
            return 0
        fi
    fi

    if [[ "${p}" != /* ]]; then
        p="$(pwd -P)/${p}"
    fi
    while [[ "${p}" != "/" && "${p}" == */ ]]; do
        p="${p%/}"
    done
    printf '%s\n' "${p}"
}

# Mode helpers
is_in_tree_mode() {
    [[ "${WORKSPACE_MODE:-out-of-tree}" == "in-tree" ]]
}

has_external_memory_git() {
    ! is_in_tree_mode && [[ -d "${EXTERNAL_BASE:-}/.git" ]]
}

# Resolve canonical workspace environment variables
# Storage precedence:
#   1. Explicit --in-tree flag (AI_WORKSPACE_IN_TREE=true): In-tree at CODEBASE_ROOT
#   2. Explicit CLI -s/--storage-dir or -r/--storage-root (CLI_STORAGE_OVERRIDE=true)
#   3. AI_WORKSPACE_DIR env var: Exact per-project storage path (in-tree if equal to CODEBASE_ROOT)
#   4. Existing real .ai/ directory in CODEBASE_ROOT (not a symlink): auto-detect in-tree
#   5. AI_WORKSPACE_ROOT env var: Base root directory (<root>/<project_name>)
#   6. Existing .ai symlink in CODEBASE_ROOT (preserves custom location in non-interactive shells)
#   7. Default fallback: ${HOME}/.ai_workspaces/${PROJECT_NAME}
resolve_workspace_env() {
    local target_arg="${1:-}"

    if [[ -n "${target_arg}" ]]; then
        if [[ ! -d "${target_arg}" ]]; then
            log_error "Target directory '${target_arg}' does not exist."
            return 1
        fi
        CODEBASE_ROOT="$(cd -- "${target_arg}" && (git rev-parse --show-toplevel 2>/dev/null || pwd -P))"
    else
        CODEBASE_ROOT="${TARGET_CODEBASE:-$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)}"
    fi

    PROJECT_NAME="$(basename -- "${CODEBASE_ROOT}")"
    WORKSPACE_MODE="out-of-tree"

    local norm_codebase
    norm_codebase="$(normalize_dir_path "${CODEBASE_ROOT}")"

    if [[ "${AI_WORKSPACE_IN_TREE:-false}" == "true" ]]; then
        EXTERNAL_BASE="${CODEBASE_ROOT}"
        WORKSPACE_MODE="in-tree"
    elif [[ "${CLI_STORAGE_OVERRIDE:-false}" == "true" ]]; then
        if [[ -n "${AI_WORKSPACE_DIR:-}" ]]; then
            EXTERNAL_BASE="$(normalize_dir_path "${AI_WORKSPACE_DIR}")"
        elif [[ -n "${AI_WORKSPACE_ROOT:-}" ]]; then
            local norm_root
            norm_root="$(normalize_dir_path "${AI_WORKSPACE_ROOT}")"
            EXTERNAL_BASE="${norm_root%/}/${PROJECT_NAME}"
        else
            EXTERNAL_BASE="${HOME}/.ai_workspaces/${PROJECT_NAME}"
        fi
        if [[ "$(normalize_dir_path "${EXTERNAL_BASE}")" == "${norm_codebase}" ]]; then
            WORKSPACE_MODE="in-tree"
        fi
    elif [[ -n "${AI_WORKSPACE_DIR:-}" ]]; then
        EXTERNAL_BASE="$(normalize_dir_path "${AI_WORKSPACE_DIR}")"
        if [[ "${EXTERNAL_BASE}" == "${norm_codebase}" ]]; then
            WORKSPACE_MODE="in-tree"
        fi
    elif [[ -d "${CODEBASE_ROOT}/.ai" && ! -L "${CODEBASE_ROOT}/.ai" ]]; then
        EXTERNAL_BASE="${CODEBASE_ROOT}"
        WORKSPACE_MODE="in-tree"
    elif [[ -n "${AI_WORKSPACE_ROOT:-}" ]]; then
        local norm_root
        norm_root="$(normalize_dir_path "${AI_WORKSPACE_ROOT}")"
        EXTERNAL_BASE="${norm_root%/}/${PROJECT_NAME}"
    elif [[ -L "${CODEBASE_ROOT}/.ai" ]]; then
        local resolved_ai
        resolved_ai="$(readlink -f -- "${CODEBASE_ROOT}/.ai" 2>/dev/null || true)"
        if [[ -n "${resolved_ai}" && -d "${resolved_ai}" && "$(basename -- "${resolved_ai}")" == ".ai" ]]; then
            EXTERNAL_BASE="$(dirname -- "${resolved_ai}")"
        else
            EXTERNAL_BASE="${HOME}/.ai_workspaces/${PROJECT_NAME}"
        fi
    else
        EXTERNAL_BASE="${HOME}/.ai_workspaces/${PROJECT_NAME}"
    fi

    AI_DIR="${EXTERNAL_BASE}/.ai"
    DOMAINS_DIR="${AI_DIR}/domains"
    INDEX_FILE="${AI_DIR}/index.md"
    CONVENTIONS_FILE="${AI_DIR}/conventions.md"
    LESSONS_FILE="${AI_DIR}/lessons_learned.md"

    export CODEBASE_ROOT PROJECT_NAME WORKSPACE_MODE EXTERNAL_BASE AI_DIR DOMAINS_DIR INDEX_FILE CONVENTIONS_FILE LESSONS_FILE
    return 0
}
