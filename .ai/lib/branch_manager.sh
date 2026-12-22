#!/usr/bin/env bash
# lib/branch_manager.sh - Internal Seam: Manual branch management & passive drift checks for external AI memory repo
set -Eeuo pipefail

# Verify git and external memory repository are available
kb_ensure_git_repo() {
    if is_in_tree_mode; then
        log_error "Workspace is in in-tree mode (.ai/ is tracked directly by the project Git repository). Use standard 'git' commands instead."
        return 1
    fi
    if ! command -v git >/dev/null 2>&1; then
        log_error "Git is required for memory branch operations."
        return 1
    fi
    if [[ ! -d "${EXTERNAL_BASE}/.git" ]]; then
        log_error "External memory Git repository not found at '${EXTERNAL_BASE}'. Run 'ai-workspace init' first."
        return 1
    fi
    return 0
}

# Check whether CODEBASE_ROOT is inside a Git work tree
kb_codebase_is_git() {
    command -v git >/dev/null 2>&1 && git -C "${CODEBASE_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1
}

# Return active named branch of CODEBASE_ROOT (empty on detached HEAD or non-Git directory)
# Uses symbolic-ref so unborn branches (0 commits) resolve cleanly.
kb_codebase_branch() {
    if ! kb_codebase_is_git; then
        return 0
    fi
    git -C "${CODEBASE_ROOT}" symbolic-ref --quiet --short HEAD 2>/dev/null || true
}

# Return active named branch of EXTERNAL_BASE (empty on detached HEAD or non-Git directory)
kb_memory_branch() {
    if ! command -v git >/dev/null 2>&1 || [[ ! -d "${EXTERNAL_BASE}/.git" ]]; then
        return 0
    fi
    git -C "${EXTERNAL_BASE}" symbolic-ref --quiet --short HEAD 2>/dev/null || true
}

# Return count of dirty (staged, unstaged, or untracked) entries in EXTERNAL_BASE
kb_memory_dirty_count() {
    if ! command -v git >/dev/null 2>&1 || [[ ! -d "${EXTERNAL_BASE}/.git" ]]; then
        printf "0\n"
        return 0
    fi
    local porcelain
    porcelain="$(git -C "${EXTERNAL_BASE}" status --porcelain 2>/dev/null || true)"
    if [[ -z "${porcelain}" ]]; then
        printf "0\n"
    else
        printf "%s\n" "${porcelain}" | wc -l | tr -d ' '
    fi
}

# Return 0 if EXTERNAL_BASE has any uncommitted or untracked changes, 1 if clean
kb_memory_is_dirty() {
    local cnt
    cnt="$(kb_memory_dirty_count)"
    [[ "${cnt}" -gt 0 ]]
}

# Return 0 if a local branch exists in EXTERNAL_BASE
kb_branch_exists() {
    local branch="$1"
    [[ -n "${branch}" && -d "${EXTERNAL_BASE}/.git" ]] && \
        git -C "${EXTERNAL_BASE}" show-ref --verify --quiet "refs/heads/${branch}" 2>/dev/null
}

# Print concise branch alignment and dirty-state summary
kb_branch_status_summary() {
    local cb_branch mem_branch dirty_cnt
    cb_branch="$(kb_codebase_branch)"

    local cb_label="${cb_branch}"
    if [[ -z "${cb_label}" ]]; then
        if kb_codebase_is_git; then
            cb_label="(detached HEAD)"
        else
            cb_label="(not a git repo)"
        fi
    fi

    if is_in_tree_mode; then
        log_info "Git branch: ${cb_label} (in-tree: .ai/ tracks this branch directly)"
        return 0
    fi

    mem_branch="$(kb_memory_branch)"
    dirty_cnt="$(kb_memory_dirty_count)"

    local mem_label="${mem_branch}"
    if [[ -z "${mem_label}" ]]; then
        if [[ -d "${EXTERNAL_BASE}/.git" ]]; then
            mem_label="(detached HEAD)"
        else
            mem_label="(not initialized)"
        fi
    fi

    local alignment="[MISMATCH]"
    if ! kb_codebase_is_git || [[ ! -d "${EXTERNAL_BASE}/.git" ]]; then
        alignment="[N/A]"
    elif [[ -z "${cb_branch}" || -z "${mem_branch}" ]]; then
        alignment="[DETACHED]"
    elif [[ "${cb_branch}" == "${mem_branch}" ]]; then
        alignment="[MATCH]"
    fi

    log_info "Codebase branch: ${cb_label} | Memory branch: ${mem_label} ${alignment}"

    if [[ "${dirty_cnt}" -gt 0 ]]; then
        log_warn "Memory repository has ${dirty_cnt} uncommitted change(s). Save with: ai-workspace save -m \"<message>\""
    fi

    if [[ "${alignment}" == "[MISMATCH]" && -n "${cb_branch}" ]]; then
        if kb_branch_exists "${cb_branch}"; then
            log_warn "Matching memory branch '${cb_branch}' exists. Switch with: ai-workspace checkout"
        else
            log_warn "No memory branch '${cb_branch}' exists yet. Create one with: ai-workspace checkout -b [--from <base>]"
        fi
    fi
}

# Display branch alignment summary and list all local memory branches
kb_branch_list() {
    if is_in_tree_mode; then
        kb_branch_status_summary
        printf "\nWorkspace is in in-tree mode (%s): '.ai/' follows the project repository's Git branches directly.\n" "${AI_DIR}"
        return 0
    fi
    kb_ensure_git_repo || return 1
    kb_branch_status_summary

    printf "\nMemory branches (%s):\n" "${EXTERNAL_BASE}"
    git -C "${EXTERNAL_BASE}" branch --list
}

# Switch to an existing memory branch or create a new one (-b / create_flag=true)
kb_branch_checkout() {
    local create_flag="${1:-false}"
    local target_branch="${2:-}"
    local from_base="${3:-}"

    kb_ensure_git_repo || return 1

    if [[ -z "${target_branch}" ]]; then
        target_branch="$(kb_codebase_branch)"
        if [[ -z "${target_branch}" ]]; then
            log_error "Codebase is in detached HEAD or not a Git repository. Specify a branch explicitly: ai-workspace checkout <branch>"
            return 1
        fi
    fi

    if ! git check-ref-format --branch "${target_branch}" >/dev/null 2>&1; then
        log_error "Invalid Git branch name: '${target_branch}'"
        return 1
    fi

    local mem_branch
    mem_branch="$(kb_memory_branch)"

    if [[ "${create_flag}" == "false" && -z "${from_base}" && "${mem_branch}" == "${target_branch}" ]]; then
        log_info "Memory repository is already on branch '${target_branch}'."
        return 0
    fi

    if kb_memory_is_dirty; then
        local dirty_cnt
        dirty_cnt="$(kb_memory_dirty_count)"
        log_error "Memory repository has ${dirty_cnt} uncommitted change(s) on branch '${mem_branch:-HEAD}'. Refusing to switch branches."
        log_info "Commit your pending knowledge changes first: ai-workspace save -m \"<message>\""
        return 1
    fi

    if [[ "${create_flag}" == "true" ]]; then
        if kb_branch_exists "${target_branch}"; then
            log_error "Memory branch '${target_branch}' already exists. Use 'ai-workspace checkout ${target_branch}' to switch to it."
            return 1
        fi

        if [[ -n "${from_base}" ]]; then
            if ! git -C "${EXTERNAL_BASE}" rev-parse --verify --quiet "${from_base}^{commit}" >/dev/null 2>&1; then
                log_error "Base reference '${from_base}' does not exist in memory repository."
                return 1
            fi
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would create and switch memory branch '${target_branch}' from '${from_base}'"
                return 0
            fi
            git -C "${EXTERNAL_BASE}" checkout -q -b "${target_branch}" "${from_base}"
            log_success "Created and switched memory branch to '${target_branch}' (from '${from_base}')."
        else
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would create and switch memory branch '${target_branch}' from '${mem_branch:-HEAD}'"
                return 0
            fi
            git -C "${EXTERNAL_BASE}" checkout -q -b "${target_branch}"
            log_success "Created and switched memory branch to '${target_branch}' (from '${mem_branch:-HEAD}')."
        fi
    else
        if [[ -n "${from_base}" ]]; then
            log_error "Option '--from' requires '-b' to create a new memory branch."
            return 1
        fi
        if ! kb_branch_exists "${target_branch}"; then
            log_error "Memory branch '${target_branch}' does not exist."
            log_info "Create it inheriting current knowledge with: ai-workspace checkout -b ${target_branch} [--from <base_branch>]"
            return 1
        fi
        if [[ "${DRY_RUN}" == "true" ]]; then
            log_info "[DRY-RUN] Would switch memory branch from '${mem_branch:-HEAD}' to '${target_branch}'"
            return 0
        fi
        git -C "${EXTERNAL_BASE}" checkout -q "${target_branch}"
        log_success "Switched memory branch to '${target_branch}'."
    fi
}

# Delete an obsolete local branch in EXTERNAL_BASE
kb_branch_delete() {
    local force_flag="${1:-false}"
    local target_branch="${2:-}"

    kb_ensure_git_repo || return 1

    if [[ -z "${target_branch}" ]]; then
        log_error "Usage: ai-workspace branch delete [-D|--force] <branch_name>"
        return 1
    fi

    local mem_branch
    mem_branch="$(kb_memory_branch)"
    if [[ "${target_branch}" == "${mem_branch}" ]]; then
        log_error "Cannot delete currently active memory branch '${target_branch}'. Switch to another branch first."
        return 1
    fi

    if ! kb_branch_exists "${target_branch}"; then
        log_error "Memory branch '${target_branch}' does not exist."
        return 1
    fi

    local del_flag="-d"
    [[ "${force_flag}" == "true" ]] && del_flag="-D"

    if [[ "${DRY_RUN}" == "true" ]]; then
        log_info "[DRY-RUN] Would delete memory branch '${target_branch}' (${del_flag})"
        return 0
    fi

    if ! git -C "${EXTERNAL_BASE}" branch "${del_flag}" "${target_branch}" >/dev/null 2>&1; then
        log_error "Memory branch '${target_branch}' is not fully merged. Re-run with '-D' to force delete."
        return 1
    fi
    log_success "Deleted memory branch '${target_branch}'."
}

# Stage and commit manual knowledge edits in EXTERNAL_BASE
kb_save_changes() {
    local custom_msg="${1:-}"
    shift || true
    local -a raw_paths=("$@")

    kb_ensure_git_repo || return 1

    local mem_branch today commit_msg
    mem_branch="$(kb_memory_branch)"
    today="$(date +%Y-%m-%d)"
    if [[ -n "${custom_msg}" ]]; then
        commit_msg="${custom_msg}"
    else
        commit_msg="chore(kb): save knowledge snapshot on branch '${mem_branch:-HEAD}' (${today})"
    fi

    local -a rel_paths=()
    for p in "${raw_paths[@]}"; do
        [[ -z "${p}" ]] && continue
        local norm="${p#./}"
        if [[ "${norm}" == "${EXTERNAL_BASE}/"* ]]; then
            norm="${norm#"${EXTERNAL_BASE}/"}"
        elif [[ "${norm}" == "${CODEBASE_ROOT}/"* ]]; then
            norm="${norm#"${CODEBASE_ROOT}/"}"
        fi
        rel_paths+=("${norm}")
    done

    local status_preview=""
    if [[ ${#rel_paths[@]} -gt 0 ]]; then
        status_preview="$(git -C "${EXTERNAL_BASE}" status --short -- "${rel_paths[@]}" 2>/dev/null || true)"
    else
        status_preview="$(git -C "${EXTERNAL_BASE}" status --short 2>/dev/null || true)"
    fi

    if [[ -z "${status_preview}" ]]; then
        log_info "No uncommitted changes in memory repository."
        return 0
    fi

    if [[ "${DRY_RUN}" == "true" ]]; then
        log_info "[DRY-RUN] Pending memory changes on branch '${mem_branch:-HEAD}':"
        printf "%s\n" "${status_preview}"
        log_info "[DRY-RUN] Would commit with message: ${commit_msg}"
        return 0
    fi

    if ! git -C "${EXTERNAL_BASE}" config user.email >/dev/null 2>&1; then
        git -C "${EXTERNAL_BASE}" config user.email "ai-workspace@local"
        git -C "${EXTERNAL_BASE}" config user.name "AI Workspace"
    fi

    if [[ ${#rel_paths[@]} -gt 0 ]]; then
        git -C "${EXTERNAL_BASE}" add -- "${rel_paths[@]}"
    else
        git -C "${EXTERNAL_BASE}" add -A
    fi

    if git -C "${EXTERNAL_BASE}" diff --cached --quiet 2>/dev/null; then
        log_info "No uncommitted changes staged for commit."
        return 0
    fi

    git -C "${EXTERNAL_BASE}" commit -q -m "${commit_msg}"
    log_success "Saved memory snapshot on branch '${mem_branch:-HEAD}': ${commit_msg}"
}

# Passive, read-only branch alignment check intended for Git post-checkout hook.
# Always returns 0 and never mutates EXTERNAL_BASE.
kb_branch_check_hook() {
    local branch_flag="${1:-1}"

    if is_in_tree_mode; then
        return 0
    fi

    # Ignore file-level checkouts (git checkout -- <file> passes flag 0)
    if [[ "${branch_flag}" != "1" ]]; then
        return 0
    fi

    if ! command -v git >/dev/null 2>&1 || [[ ! -d "${EXTERNAL_BASE}/.git" ]] || ! kb_codebase_is_git; then
        return 0
    fi

    local cb_branch mem_branch
    cb_branch="$(kb_codebase_branch)"
    mem_branch="$(kb_memory_branch)"

    if [[ -z "${cb_branch}" ]]; then
        log_warn "Codebase is in detached HEAD; .ai memory remains on branch '${mem_branch:-HEAD}'."
        return 0
    fi

    if [[ "${cb_branch}" == "${mem_branch}" ]]; then
        return 0
    fi

    local dirty_cnt
    dirty_cnt="$(kb_memory_dirty_count)"

    log_warn "Branch mismatch: codebase is on '${cb_branch}', but .ai memory is on '${mem_branch:-HEAD}'."
    if kb_branch_exists "${cb_branch}"; then
        if [[ "${dirty_cnt}" -gt 0 ]]; then
            log_info "Memory branch '${cb_branch}' exists, but '${mem_branch:-HEAD}' has ${dirty_cnt} uncommitted change(s)."
            log_info "Next: ai-workspace save -m \"<message>\" && ai-workspace checkout"
        else
            log_info "Matching memory branch '${cb_branch}' exists. Switch with: ai-workspace checkout"
        fi
    else
        log_info "No memory branch '${cb_branch}' exists yet; keeping '${mem_branch:-HEAD}' untouched."
        if [[ "${dirty_cnt}" -gt 0 ]]; then
            log_info "To fork a dedicated memory branch: ai-workspace save -m \"<message>\" && ai-workspace checkout -b [--from <base>]"
        else
            log_info "To fork a dedicated memory branch: ai-workspace checkout -b [--from <base>]"
        fi
    fi

    return 0
}
