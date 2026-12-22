#!/usr/bin/env bash
# lib/workspace_provisioner.sh - Internal Seam: Workspace provisioning & dual-repo management
set -Eeuo pipefail

# Return 0 if source_root is the vendored .ai/ directory inside the target workspace
_is_vendored_source_root() {
    local source_root="$1"
    local norm_src norm_ai
    norm_src="$(normalize_dir_path "${source_root}")"
    norm_ai="$(normalize_dir_path "${AI_DIR}")"
    [[ "${norm_src}" == "${norm_ai}" ]]
}

# Return 0 if source_root is any deployed '.ai' directory rather than the ai-workspace tool repo
_is_deployed_ai_source_root() {
    local source_root="$1"
    local norm_src
    norm_src="$(normalize_dir_path "${source_root}")"
    [[ "$(basename -- "${norm_src}")" == ".ai" ]]
}

# Write deterministic ai-workspace version marker (source git short SHA or 'local')
_write_workspace_version() {
    local source_root="$1"
    local version_val="local"
    if command -v git >/dev/null 2>&1 && git -C "${source_root}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local sha
        sha="$(git -C "${source_root}" rev-parse --short HEAD 2>/dev/null || true)"
        [[ -n "${sha}" ]] && version_val="${sha}"
    fi
    if [[ "${DRY_RUN}" == "true" ]]; then
        log_info "[DRY-RUN] Would write workspace version '${version_val}' to ${AI_DIR}/.version"
    else
        printf "%s\n" "${version_val}" > "${AI_DIR}/.version"
    fi
}

provision_workspace() {
    local source_root="$1"
    local is_vendored=false
    if _is_vendored_source_root "${source_root}"; then
        is_vendored=true
    fi

    log_info "Target codebase root: ${CODEBASE_ROOT}"
    if is_in_tree_mode; then
        log_info "Storage mode: in-tree (${AI_DIR})"
        if [[ -L "${CODEBASE_ROOT}/.ai" ]]; then
            log_error "Existing out-of-tree symlink detected at '${CODEBASE_ROOT}/.ai'."
            log_error "Run 'ai-workspace migrate --in-tree \"${CODEBASE_ROOT}\"' to safely convert it to in-tree mode."
            return 1
        fi
    else
        log_info "Target external storage: ${EXTERNAL_BASE}"
        if [[ -n "${AI_WORKSPACE_DIR:-}" && ! -d "${AI_DIR}" && -d "${EXTERNAL_BASE}/${PROJECT_NAME}/.ai" ]]; then
            log_error "Detected existing project workspace at '${EXTERNAL_BASE}/${PROJECT_NAME}/.ai'."
            log_error "AI_WORKSPACE_DIR expects an exact per-project path. For a shared parent folder, unset AI_WORKSPACE_DIR and use:"
            log_error "  export AI_WORKSPACE_ROOT=\"${EXTERNAL_BASE}\""
            return 1
        fi
    fi
    if [[ "${DRY_RUN}" == "true" ]]; then
        log_warn "Running in DRY-RUN mode. No changes will be applied."
    fi

    # 1. Create workspace directories
    run_cmd mkdir -p "${AI_DIR}/domains"
    run_cmd mkdir -p "${AI_DIR}/scripts"
    run_cmd mkdir -p "${AI_DIR}/lib"

    # Clean up legacy .agent or .agents in external storage ONLY (never delete host repo directories)
    if ! is_in_tree_mode; then
        if [[ -d "${EXTERNAL_BASE}/.agent" || -L "${EXTERNAL_BASE}/.agent" ]]; then
            run_cmd rm -rf "${EXTERNAL_BASE}/.agent"
        fi
        if [[ -d "${EXTERNAL_BASE}/.agents" || -L "${EXTERNAL_BASE}/.agents" ]]; then
            run_cmd rm -rf "${EXTERNAL_BASE}/.agents"
        fi
    fi

    # 2. Initialize independent Git repository (out-of-tree mode only)
    if ! is_in_tree_mode && command -v git >/dev/null 2>&1 && [[ ! -d "${EXTERNAL_BASE}/.git" ]]; then
        if [[ "${DRY_RUN}" == "true" ]]; then
            log_info "[DRY-RUN] Would initialize Git repository at ${EXTERNAL_BASE}"
        else
            git -C "${EXTERNAL_BASE}" init -q
            local cb_init_branch=""
            if declare -F kb_codebase_branch >/dev/null 2>&1; then
                cb_init_branch="$(kb_codebase_branch)"
            elif git -C "${CODEBASE_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
                cb_init_branch="$(git -C "${CODEBASE_ROOT}" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
            fi
            if [[ -n "${cb_init_branch}" ]]; then
                git -C "${EXTERNAL_BASE}" symbolic-ref HEAD "refs/heads/${cb_init_branch}" 2>/dev/null || true
            fi
            if ! git -C "${EXTERNAL_BASE}" config user.email >/dev/null 2>&1; then
                git -C "${EXTERNAL_BASE}" config user.email "ai-workspace@local"
                git -C "${EXTERNAL_BASE}" config user.name "AI Workspace"
            fi
            log_info "Initialized independent Git repository at ${EXTERNAL_BASE}${cb_init_branch:+ (branch: ${cb_init_branch})}"
        fi
    fi

    # 3. Deploy routing table
    if [[ ! -f "${INDEX_FILE}" ]]; then
        if [[ -f "${source_root}/templates/index.md" ]]; then
            run_cmd cp "${source_root}/templates/index.md" "${INDEX_FILE}"
            log_info "Deployed routing table to ${INDEX_FILE}"
        else
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would create default routing table at ${INDEX_FILE}"
            else
                printf "# Codebase Knowledge Routing Table (Tier 1)\n\n> **Agent Instruction:** Read this table FIRST before searching the source code. Only load the specific domain markdown file needed.\n\n| Domain / Module | Keywords & Symptoms | Knowledge File | Status |\n| :--- | :--- | :--- | :--- |\n| \`template_example\` | Reference sample and structure for domain knowledge | \`.ai/domains/_template.md\` | \`[TEMPLATE]\` |\n| \`conventions\` | Project coding standards, memory ownership & locking conventions | \`.ai/conventions.md\` | \`[ACTIVE]\` |\n" > "${INDEX_FILE}"
            fi
        fi
    fi

    # Deploy lessons learned
    if [[ ! -f "${LESSONS_FILE}" ]]; then
        if [[ -f "${source_root}/templates/lessons_learned.md" ]]; then
            run_cmd cp "${source_root}/templates/lessons_learned.md" "${LESSONS_FILE}"
            log_info "Deployed lessons learned template to ${LESSONS_FILE}"
        else
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would create default lessons learned template at ${LESSONS_FILE}"
            else
                printf "# Runtime Lessons Learned & Anti-Patterns\n\nThis document tracks discrepancies discovered between static code analysis and actual runtime behavior, debugging traps, and unexpected edge cases.\n" > "${LESSONS_FILE}"
            fi
        fi
    fi

    # Deploy conventions
    if [[ ! -f "${CONVENTIONS_FILE}" ]]; then
        if [[ -f "${source_root}/templates/conventions.md" ]]; then
            run_cmd cp "${source_root}/templates/conventions.md" "${CONVENTIONS_FILE}"
            log_info "Deployed conventions template to ${CONVENTIONS_FILE}"
        fi
    fi

    # Deploy default domain template
    if [[ ! -f "${AI_DIR}/domains/_template.md" ]]; then
        if [[ -f "${source_root}/templates/_template.md" ]]; then
            run_cmd cp "${source_root}/templates/_template.md" "${AI_DIR}/domains/_template.md"
            log_info "Deployed domain template to ${AI_DIR}/domains/_template.md"
        fi
    fi

    # 4. Deploy AGENTS.md
    if is_in_tree_mode; then
        # Never overwrite an existing project AGENTS.md in in-tree mode
        if [[ ! -e "${CODEBASE_ROOT}/AGENTS.md" && ! -L "${CODEBASE_ROOT}/AGENTS.md" ]]; then
            if [[ -f "${source_root}/AGENTS.md" && "${source_root}/AGENTS.md" != "${CODEBASE_ROOT}/AGENTS.md" ]]; then
                run_cmd cp "${source_root}/AGENTS.md" "${CODEBASE_ROOT}/AGENTS.md"
                log_info "Deployed standard AGENTS.md to ${CODEBASE_ROOT}/AGENTS.md"
            fi
        fi
    else
        if [[ ! -f "${EXTERNAL_BASE}/AGENTS.md" ]]; then
            if [[ -f "${source_root}/AGENTS.md" && "${source_root}/AGENTS.md" != "${EXTERNAL_BASE}/AGENTS.md" ]]; then
                run_cmd cp "${source_root}/AGENTS.md" "${EXTERNAL_BASE}/AGENTS.md"
                log_info "Deployed standard AGENTS.md to external workspace."
            elif [[ -f "${CODEBASE_ROOT}/AGENTS.md" && ! -L "${CODEBASE_ROOT}/AGENTS.md" ]]; then
                run_cmd cp "${CODEBASE_ROOT}/AGENTS.md" "${EXTERNAL_BASE}/AGENTS.md"
                log_info "Migrated codebase AGENTS.md to external workspace."
            fi
        fi
    fi

    # 5. Deploy scripts, libs, master binary (and self-contained hooks/skills/version for in-tree)
    if [[ "${is_vendored}" == "false" ]]; then
        if [[ -d "${source_root}/scripts" && ! "${source_root}/scripts" -ef "${AI_DIR}/scripts" ]]; then
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would copy scripts to ${AI_DIR}/scripts/"
            else
                cp -r "${source_root}/scripts/"* "${AI_DIR}/scripts/" 2>/dev/null || true
                chmod +x "${AI_DIR}/scripts/"*.sh 2>/dev/null || true
                log_info "Copied scripts to ${AI_DIR}/scripts/"
            fi
        fi

        if [[ -d "${source_root}/lib" && ! "${source_root}/lib" -ef "${AI_DIR}/lib" ]]; then
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would copy lib modules to ${AI_DIR}/lib/"
            else
                cp -r "${source_root}/lib/"* "${AI_DIR}/lib/" 2>/dev/null || true
                log_info "Copied lib modules to ${AI_DIR}/lib/"
            fi
        fi

        if [[ -f "${source_root}/ai-workspace" && ! "${source_root}/ai-workspace" -ef "${AI_DIR}/ai-workspace" ]]; then
            run_cmd cp "${source_root}/ai-workspace" "${AI_DIR}/ai-workspace"
            [[ "${DRY_RUN}" == "false" ]] && chmod +x "${AI_DIR}/ai-workspace"
        fi
    fi

    if is_in_tree_mode && [[ "${is_vendored}" == "false" ]] && ! _is_deployed_ai_source_root "${source_root}"; then
        if [[ -d "${source_root}/templates/hooks" && ! "${source_root}/templates/hooks" -ef "${AI_DIR}/templates/hooks" ]]; then
            run_cmd mkdir -p "${AI_DIR}/templates/hooks"
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would bundle hook templates to ${AI_DIR}/templates/hooks/"
            else
                cp -r "${source_root}/templates/hooks/"* "${AI_DIR}/templates/hooks/" 2>/dev/null || true
                chmod +x "${AI_DIR}/templates/hooks/"* 2>/dev/null || true
                log_info "Bundled hook templates to ${AI_DIR}/templates/hooks/"
            fi
        fi
        if [[ -d "${source_root}/skills" && ! "${source_root}/skills" -ef "${AI_DIR}/skills" ]]; then
            run_cmd mkdir -p "${AI_DIR}/skills"
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would bundle agent skills to ${AI_DIR}/skills/"
            else
                cp -r "${source_root}/skills/"* "${AI_DIR}/skills/" 2>/dev/null || true
                log_info "Bundled agent skills to ${AI_DIR}/skills/"
            fi
        fi
        _write_workspace_version "${source_root}"
    fi

    # 6. Deploy agent skills to ~/.agents/skills and CLI binary to ~/.local/bin (Global Scope)
    local global_skills_dir="${HOME}/.agents/skills"
    run_cmd mkdir -p "${global_skills_dir}"

    if [[ -d "${source_root}/skills" ]]; then
        for skill_path in "${source_root}/skills/"*; do
            if [[ -d "${skill_path}" ]]; then
                local skill_name
                skill_name="$(basename -- "${skill_path}")"
                local skill_target="${global_skills_dir}/${skill_name}"
                if [[ "${is_vendored}" == "true" ]] || _is_deployed_ai_source_root "${source_root}"; then
                    # Vendored/deployed project run: copy only if global skill is missing or broken symlink
                    if [[ ! -e "${skill_target}" ]]; then
                        [[ -L "${skill_target}" ]] && run_cmd rm -f "${skill_target}"
                        run_cmd cp -R "${skill_path}" "${skill_target}"
                        log_info "Installed skill '${skill_name}' to ${skill_target}"
                    fi
                else
                    # Replace a previously copied regular directory cleanly before symlinking
                    if [[ -d "${skill_target}" && ! -L "${skill_target}" ]]; then
                        run_cmd rm -rf "${skill_target}"
                    fi
                    run_cmd ln -sfn "${skill_path}" "${skill_target}"
                    log_info "Linked skill '${skill_name}' to ${skill_target}"
                fi
            fi
        done
    fi

    if [[ "${is_vendored}" == "false" ]] && ! _is_deployed_ai_source_root "${source_root}" && [[ -f "${source_root}/ai-workspace" ]]; then
        local global_bin_dir="${HOME}/.local/bin"
        run_cmd mkdir -p "${global_bin_dir}"
        run_cmd ln -sfn "${source_root}/ai-workspace" "${global_bin_dir}/ai-workspace"
        log_info "Linked global CLI binary to ${global_bin_dir}/ai-workspace"
    fi

    # Initial commit in external Git (out-of-tree mode only)
    if command -v git >/dev/null 2>&1 && has_external_memory_git && [[ "${DRY_RUN}" == "false" ]]; then
        git -C "${EXTERNAL_BASE}" add -A
        git -C "${EXTERNAL_BASE}" commit -q -m "Initial workspace setup for ${PROJECT_NAME}" || true
    fi

    # 7. Symlink external workspace into codebase (out-of-tree mode only)
    if ! is_in_tree_mode; then
        for item in ".ai" "AGENTS.md"; do
            local target="${CODEBASE_ROOT}/${item}"
            local source="${EXTERNAL_BASE}/${item}"

            if [[ -e "${target}" && ! -L "${target}" && "${target}" != "${source}" && "${CODEBASE_ROOT}" != "${source_root}" ]]; then
                run_cmd mv "${target}" "${target}.bak.$(date +%s)"
            fi

            if [[ "${target}" != "${source}" ]]; then
                run_cmd ln -sfn "${source}" "${target}"
            fi
        done

        # Clean up legacy .agents or .agent symlinks in target codebase
        for item in ".agents" ".agent"; do
            local legacy_link="${CODEBASE_ROOT}/${item}"
            if [[ -L "${legacy_link}" ]]; then
                local link_dest
                link_dest="$(readlink "${legacy_link}" || true)"
                if [[ "${link_dest}" == *"${EXTERNAL_BASE}"* || "${link_dest}" == *".agents"* ]]; then
                    run_cmd rm -f "${legacy_link}"
                    log_info "Removed legacy symlink ${legacy_link}"
                fi
            fi
        done
        log_info "Linked .ai and AGENTS.md into codebase at ${CODEBASE_ROOT}"
    fi

    # 8. Configure .git/info/exclude (out-of-tree only) and Git hooks (supports standard repos, worktrees, submodules, and repo)
    if command -v git >/dev/null 2>&1 && git -C "${CODEBASE_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local git_common_dir
        git_common_dir="$(cd -- "${CODEBASE_ROOT}" && git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || (cd -- "${CODEBASE_ROOT}" && cd -- "$(git rev-parse --git-common-dir 2>/dev/null || git rev-parse --git-dir)" && pwd -P))"

        if ! is_in_tree_mode; then
            local exclude_file="${git_common_dir}/info/exclude"
            run_cmd mkdir -p "$(dirname -- "${exclude_file}")"
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would add symlinks to ${exclude_file}"
            else
                for item in "/.ai" "/AGENTS.md"; do
                    if ! grep -Fqx "${item}" "${exclude_file}" 2>/dev/null; then
                        printf "%s\n" "${item}" >> "${exclude_file}"
                    fi
                done
                log_info "Added symlinks to ${exclude_file}"
            fi
        fi

        # 9. Configure Git hooks idempotently (preserve existing hooks)
        local hooks_dir="${git_common_dir}/hooks"
        run_cmd mkdir -p "${hooks_dir}"

        local -a hook_list=("pre-commit" "post-merge" "post-checkout")
        if is_in_tree_mode; then
            hook_list=("pre-commit" "post-merge")
        fi

        for hook_name in "${hook_list[@]}"; do
            local hook_src="${source_root}/templates/hooks/${hook_name}"
            local hook_dst="${hooks_dir}/${hook_name}"
            [[ ! -f "${hook_src}" ]] && continue

            local hook_marker="sync_ai_kb.sh"
            if [[ "${hook_name}" == "post-checkout" ]]; then
                hook_marker="branch --check"
            fi

            if [[ ! -f "${hook_dst}" ]]; then
                run_cmd cp "${hook_src}" "${hook_dst}"
                [[ "${DRY_RUN}" == "false" ]] && chmod +x "${hook_dst}"
            elif ! grep -Fq "${hook_marker}" "${hook_dst}" 2>/dev/null; then
                if [[ "${DRY_RUN}" == "true" ]]; then
                    log_info "[DRY-RUN] Would append ai-workspace hook block to existing ${hook_dst}"
                else
                    printf "\n# --- ai-workspace hook integration (%s) ---\n" "${hook_name}" >> "${hook_dst}"
                    grep -Ev '^(#!/|set -e)' "${hook_src}" >> "${hook_dst}"
                    chmod +x "${hook_dst}"
                fi
            elif [[ "${hook_name}" != "post-checkout" ]] && ! grep -Fq "AI_WORKSPACE_ROOT" "${hook_dst}" 2>/dev/null; then
                # Upgrade legacy ai-workspace hook to support AI_WORKSPACE_ROOT and symlink resolution
                if [[ "${DRY_RUN}" == "true" ]]; then
                    log_info "[DRY-RUN] Would upgrade legacy ai-workspace hook block in ${hook_dst}"
                else
                    if [[ "$(wc -l < "${hook_dst}")" -le 7 ]] && grep -Fq 'AI_SYNC_SCRIPT="${AI_WORKSPACE_DIR:-${HOME}/.ai_workspaces/' "${hook_dst}"; then
                        cp "${hook_src}" "${hook_dst}"
                    else
                        sed -i 's|AI_SYNC_SCRIPT="${AI_WORKSPACE_DIR:-${HOME}/.ai_workspaces/|AI_SYNC_SCRIPT="${AI_WORKSPACE_DIR:-${AI_WORKSPACE_ROOT:-${HOME}/.ai_workspaces}/|g' "${hook_dst}"
                    fi
                    chmod +x "${hook_dst}"
                fi
            fi
        done
        if [[ "${DRY_RUN}" == "false" ]]; then
            log_info "Configured Git hooks (${hook_list[*]}) in ${hooks_dir}"
        fi
    fi

    if is_in_tree_mode; then
        log_success "Installation complete! In-tree AI workspace is ready at ${AI_DIR} (stage and commit '.ai/' with git)."
    else
        log_success "Installation complete! Out-of-tree AI workspace is ready for: ${PROJECT_NAME}"
    fi
}

# Locate existing out-of-tree external storage directory for out-of-tree -> in-tree migration
_resolve_out_of_tree_source() {
    local norm_cb
    norm_cb="$(normalize_dir_path "${CODEBASE_ROOT}")"

    # 1. Existing .ai symlink in CODEBASE_ROOT
    if [[ -L "${CODEBASE_ROOT}/.ai" ]]; then
        local resolved_ai
        resolved_ai="$(readlink -f -- "${CODEBASE_ROOT}/.ai" 2>/dev/null || true)"
        if [[ -n "${resolved_ai}" && -d "${resolved_ai}" && "$(basename -- "${resolved_ai}")" == ".ai" ]]; then
            local cand
            cand="$(normalize_dir_path "$(dirname -- "${resolved_ai}")")"
            if [[ "${cand}" != "${norm_cb}" ]]; then
                printf '%s\n' "${cand}"
                return 0
            fi
        fi
    fi

    # 2. Explicit AI_WORKSPACE_DIR (if distinct from CODEBASE_ROOT)
    if [[ -n "${AI_WORKSPACE_DIR:-}" ]]; then
        local cand
        cand="$(normalize_dir_path "${AI_WORKSPACE_DIR}")"
        if [[ "${cand}" != "${norm_cb}" && -d "${cand}/.ai" ]]; then
            printf '%s\n' "${cand}"
            return 0
        fi
    fi

    # 3. AI_WORKSPACE_ROOT/<PROJECT_NAME>
    if [[ -n "${AI_WORKSPACE_ROOT:-}" ]]; then
        local norm_root cand
        norm_root="$(normalize_dir_path "${AI_WORKSPACE_ROOT}")"
        cand="${norm_root%/}/${PROJECT_NAME}"
        if [[ "${cand}" != "${norm_cb}" && -d "${cand}/.ai" ]]; then
            printf '%s\n' "${cand}"
            return 0
        fi
    fi

    # 4. Default ~/.ai_workspaces/<PROJECT_NAME>
    local default_cand
    default_cand="$(normalize_dir_path "${HOME}/.ai_workspaces/${PROJECT_NAME}")"
    if [[ "${default_cand}" != "${norm_cb}" && -d "${default_cand}/.ai" ]]; then
        printf '%s\n' "${default_cand}"
        return 0
    fi

    return 0
}

# Remove exact line entries from a Git exclude file while preserving all other lines
_remove_exclude_entries() {
    local exclude_file="$1"
    shift
    local -a targets=("$@")
    [[ ! -f "${exclude_file}" || ${#targets[@]} -eq 0 ]] && return 0

    local tmp_excl
    tmp_excl="$(mktemp)"
    local removed=false

    while IFS= read -r line || [[ -n "${line}" ]]; do
        local skip=false
        for t in "${targets[@]}"; do
            if [[ "${line}" == "${t}" ]]; then
                skip=true
                removed=true
                break
            fi
        done
        if [[ "${skip}" == "false" ]]; then
            printf "%s\n" "${line}" >> "${tmp_excl}"
        fi
    done < "${exclude_file}"

    if [[ "${removed}" == "true" ]]; then
        cat "${tmp_excl}" > "${exclude_file}"
        log_info "Removed in-tree entries (${targets[*]}) from ${exclude_file}"
    fi
    rm -f "${tmp_excl}"
}

# Migrate an existing legacy AI workspace to the latest engine, schema, and layout without losing domain knowledge
# Also converts an existing out-of-tree workspace into in-tree mode when invoked with --in-tree.
migrate_workspace() {
    local source_root="$1"
    local converted_from=""

    log_info "Starting AI Workspace migration for: ${PROJECT_NAME}"
    log_info "Target codebase root: ${CODEBASE_ROOT}"
    if is_in_tree_mode; then
        log_info "Storage mode: in-tree (${AI_DIR})"
    else
        log_info "Target external storage: ${EXTERNAL_BASE}"
    fi

    # Out-of-Tree -> In-Tree conversion path
    if is_in_tree_mode && [[ ! -d "${CODEBASE_ROOT}/.ai" || -L "${CODEBASE_ROOT}/.ai" ]]; then
        # Refuse running out-of-tree -> in-tree conversion from a deployed .ai/ binary (lacks hook/skill templates & would reference deprecated source)
        if _is_deployed_ai_source_root "${source_root}" || [[ ! -d "${source_root}/templates/hooks" ]]; then
            log_error "Cannot convert out-of-tree workspace to in-tree using a deployed '.ai/ai-workspace' binary (${source_root})."
            log_error "Run the installed global 'ai-workspace migrate --in-tree \"${CODEBASE_ROOT}\"' command instead."
            return 1
        fi

        local old_ext
        old_ext="$(_resolve_out_of_tree_source)"
        if [[ -z "${old_ext}" ]]; then
            if [[ -L "${CODEBASE_ROOT}/.ai" ]]; then
                if [[ ! -e "${CODEBASE_ROOT}/.ai" ]]; then
                    log_warn "Detected broken '.ai' symlink at ${CODEBASE_ROOT}/.ai. Removing it before fresh in-tree provisioning."
                    if [[ "${DRY_RUN}" == "true" ]]; then
                        log_info "[DRY-RUN] Would remove broken symlink ${CODEBASE_ROOT}/.ai and provision a fresh in-tree workspace"
                        return 0
                    fi
                    rm -f "${CODEBASE_ROOT}/.ai"
                else
                    log_error "Existing symlink '${CODEBASE_ROOT}/.ai' does not point to an ai-workspace '.ai' directory. Remove it manually before running 'migrate --in-tree'."
                    return 1
                fi
            fi
            log_warn "No existing out-of-tree workspace found for '${PROJECT_NAME}'. Running fresh in-tree provision instead."
            provision_workspace "${source_root}"
            return 0
        fi

        local old_ext_real
        old_ext_real="$(readlink -f -- "${old_ext}" 2>/dev/null || printf '%s' "${old_ext}")"

        converted_from="${old_ext}"
        log_info "Converting out-of-tree workspace (${old_ext}) -> in-tree (${CODEBASE_ROOT}/.ai)"

        if [[ "${DRY_RUN}" == "true" ]]; then
            log_warn "Running in DRY-RUN mode. No changes will be applied."
            [[ -L "${CODEBASE_ROOT}/.ai" ]] && log_info "[DRY-RUN] Would remove symlink ${CODEBASE_ROOT}/.ai"
            log_info "[DRY-RUN] Would copy knowledge data from ${old_ext}/.ai/ into ${CODEBASE_ROOT}/.ai/"
            if [[ -L "${CODEBASE_ROOT}/AGENTS.md" ]]; then
                local agents_target
                agents_target="$(readlink -f -- "${CODEBASE_ROOT}/AGENTS.md" 2>/dev/null || true)"
                if [[ -n "${agents_target}" && "${agents_target}" == "${old_ext_real}"/* && -f "${old_ext}/AGENTS.md" ]]; then
                    log_info "[DRY-RUN] Would replace AGENTS.md symlink with real file copied from ${old_ext}/AGENTS.md"
                fi
            elif [[ ! -e "${CODEBASE_ROOT}/AGENTS.md" && -f "${old_ext}/AGENTS.md" ]]; then
                log_info "[DRY-RUN] Would copy existing AGENTS.md from ${old_ext}/AGENTS.md into ${CODEBASE_ROOT}/AGENTS.md"
            fi
            if command -v git >/dev/null 2>&1 && git -C "${CODEBASE_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
                local git_common_dir
                git_common_dir="$(cd -- "${CODEBASE_ROOT}" && git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || (cd -- "${CODEBASE_ROOT}" && cd -- "$(git rev-parse --git-common-dir 2>/dev/null || git rev-parse --git-dir)" && pwd -P))"
                log_info "[DRY-RUN] Would remove '/.ai' and '/AGENTS.md' from ${git_common_dir}/info/exclude"
            fi
            log_info "[DRY-RUN] Would upgrade bundled CLI, templates/hooks, skills, .version, and Git hooks in ${CODEBASE_ROOT}/.ai"
            log_info "[DRY-RUN] Original external storage would remain untouched at ${old_ext} as backup"
            return 0
        fi

        # 1. Remove .ai symlink (preserving external target) and copy contents into real .ai/ directory
        if [[ -L "${CODEBASE_ROOT}/.ai" ]]; then
            rm -f "${CODEBASE_ROOT}/.ai"
        fi
        mkdir -p "${CODEBASE_ROOT}/.ai"
        cp -a "${old_ext}/.ai/." "${CODEBASE_ROOT}/.ai/"
        log_info "Copied workspace data from ${old_ext}/.ai/ to ${CODEBASE_ROOT}/.ai/"

        # 2. Materialize AGENTS.md if symlinked to old_ext or missing in host repo; preserve regular files untouched
        if [[ -L "${CODEBASE_ROOT}/AGENTS.md" ]]; then
            local agents_target
            agents_target="$(readlink -f -- "${CODEBASE_ROOT}/AGENTS.md" 2>/dev/null || true)"
            if [[ -n "${agents_target}" && "${agents_target}" == "${old_ext_real}"/* && -f "${old_ext}/AGENTS.md" ]]; then
                rm -f "${CODEBASE_ROOT}/AGENTS.md"
                cp "${old_ext}/AGENTS.md" "${CODEBASE_ROOT}/AGENTS.md"
                log_info "Materialized AGENTS.md from ${old_ext}/AGENTS.md into ${CODEBASE_ROOT}/AGENTS.md"
            fi
        elif [[ ! -e "${CODEBASE_ROOT}/AGENTS.md" && -f "${old_ext}/AGENTS.md" ]]; then
            cp "${old_ext}/AGENTS.md" "${CODEBASE_ROOT}/AGENTS.md"
            log_info "Recovered AGENTS.md from ${old_ext}/AGENTS.md into ${CODEBASE_ROOT}/AGENTS.md"
        fi

        # 3. Remove /.ai and /AGENTS.md from .git/info/exclude so Git tracks them cleanly
        if command -v git >/dev/null 2>&1 && git -C "${CODEBASE_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            local git_common_dir
            git_common_dir="$(cd -- "${CODEBASE_ROOT}" && git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || (cd -- "${CODEBASE_ROOT}" && cd -- "$(git rev-parse --git-common-dir 2>/dev/null || git rev-parse --git-dir)" && pwd -P))"
            _remove_exclude_entries "${git_common_dir}/info/exclude" "/.ai" "/AGENTS.md"
        fi
    fi

    if ! is_in_tree_mode && [[ -n "${AI_WORKSPACE_DIR:-}" && ! -d "${AI_DIR}" && -d "${EXTERNAL_BASE}/${PROJECT_NAME}/.ai" ]]; then
        log_error "Detected existing project workspace at '${EXTERNAL_BASE}/${PROJECT_NAME}/.ai'."
        log_error "AI_WORKSPACE_DIR expects an exact per-project path. For a shared parent folder, unset AI_WORKSPACE_DIR and use:"
        log_error "  export AI_WORKSPACE_ROOT=\"${EXTERNAL_BASE}\""
        return 1
    fi

    if [[ ! -d "${AI_DIR}" ]]; then
        log_warn "No existing workspace found at ${AI_DIR}. Running fresh provision instead."
        provision_workspace "${source_root}"
        return 0
    fi

    # 1. Preserve any uncommitted WIP in the external Git repository before upgrading (out-of-tree only)
    if command -v git >/dev/null 2>&1 && has_external_memory_git; then
        if ! git -C "${EXTERNAL_BASE}" config user.email >/dev/null 2>&1; then
            git -C "${EXTERNAL_BASE}" config user.email "ai-workspace@local"
            git -C "${EXTERNAL_BASE}" config user.name "AI Workspace"
        fi
        if [[ -n "$(git -C "${EXTERNAL_BASE}" status --porcelain 2>/dev/null)" ]]; then
            if [[ "${DRY_RUN}" == "true" ]]; then
                log_info "[DRY-RUN] Would commit pending WIP changes in ${EXTERNAL_BASE} before migration"
            else
                git -C "${EXTERNAL_BASE}" add -A
                git -C "${EXTERNAL_BASE}" commit -q -m "chore(kb): save pending knowledge WIP prior to workspace migration" || true
                log_info "Saved uncommitted knowledge changes in ${EXTERNAL_BASE}"
            fi
        fi
    fi

    # 2. Normalize legacy '**Status:**' headers in domain files to canonical '**Overall Status:**'
    if [[ -d "${DOMAINS_DIR}" ]]; then
        local normalized_cnt=0
        while IFS= read -r md_file; do
            [[ -z "${md_file}" || ! -f "${md_file}" ]] && continue
            if grep -Eq '^\*\*Status:\*\*' "${md_file}" && ! grep -Eq '^\*\*Overall Status:\*\*' "${md_file}"; then
                if [[ "${DRY_RUN}" == "true" ]]; then
                    log_info "[DRY-RUN] Would normalize '**Status:**' -> '**Overall Status:**' in ${md_file}"
                else
                    sed --follow-symlinks -i -E 's/^\*\*Status:\*\*/**Overall Status:**/' "${md_file}"
                fi
                normalized_cnt=$((normalized_cnt + 1))
            fi
        done < <(find "${DOMAINS_DIR}" -type f -name "*.md")
        if [[ "${normalized_cnt}" -gt 0 ]]; then
            log_info "Normalized status header in ${normalized_cnt} domain file(s)."
        fi
    fi

    # 3. Upgrade _template.md (and AGENTS.md in out-of-tree mode only; never overwrite host AGENTS.md in in-tree mode)
    if [[ -f "${source_root}/templates/_template.md" ]]; then
        run_cmd mkdir -p "${DOMAINS_DIR}"
        run_cmd cp "${source_root}/templates/_template.md" "${DOMAINS_DIR}/_template.md"
    fi
    if ! is_in_tree_mode && [[ -f "${source_root}/AGENTS.md" && "${source_root}/AGENTS.md" != "${EXTERNAL_BASE}/AGENTS.md" ]]; then
        run_cmd cp "${source_root}/AGENTS.md" "${EXTERNAL_BASE}/AGENTS.md"
        log_info "Upgraded AGENTS.md to latest canonical specification."
    fi

    # 4. Clean up legacy duplicate artifacts inside .ai/ root (never delete host .agent/.agents in in-tree mode)
    local -a legacy_artifacts=(
        "${AI_DIR}/docs"
        "${AI_DIR}/hooks"
        "${AI_DIR}/README.md"
        "${AI_DIR}/_template.md"
    )
    if ! is_in_tree_mode; then
        legacy_artifacts+=(
            "${EXTERNAL_BASE}/.agent"
            "${EXTERNAL_BASE}/.agents"
        )
    fi
    for artifact in "${legacy_artifacts[@]}"; do
        if [[ -e "${artifact}" || -L "${artifact}" ]]; then
            run_cmd rm -rf "${artifact}"
            log_info "Cleaned legacy artifact: ${artifact}"
        fi
    done

    # 5. Re-run provision_workspace to upgrade CLI binary, lib/*.sh, scripts/*.sh, bundled templates/skills, and Git hooks
    provision_workspace "${source_root}"

    # 6. Reindex and refresh drifted symbol coordinates across all domains
    registry_reindex
    local refreshed_cnt
    refreshed_cnt="$(registry_refresh_coords "")"
    if [[ "${refreshed_cnt}" -gt 0 ]]; then
        log_info "Refreshed drifted symbol coordinates in ${refreshed_cnt} domain(s)."
    fi

    # 7. Commit all migration upgrades cleanly to external knowledge Git repository (out-of-tree only)
    if command -v git >/dev/null 2>&1 && has_external_memory_git && [[ "${DRY_RUN}" == "false" ]]; then
        if [[ -n "$(git -C "${EXTERNAL_BASE}" status --porcelain 2>/dev/null)" ]]; then
            git -C "${EXTERNAL_BASE}" add -A
            git -C "${EXTERNAL_BASE}" commit -q -m "chore: migrate AI workspace to latest engine and schema" || true
            log_info "Committed migration upgrades to external knowledge Git repository."
        fi
    fi

    log_success "Migration complete for: ${PROJECT_NAME}"
    if is_in_tree_mode && [[ "${DRY_RUN}" == "false" ]]; then
        if [[ -n "${converted_from}" ]]; then
            log_info "Original external storage preserved as backup at: ${converted_from}"
        fi
        log_info "Next: inspect changes with 'git status' and commit '.ai/' (and 'AGENTS.md') to your project repository."
    fi
    registry_print_status
}
