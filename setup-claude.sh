#!/usr/bin/env bash
set -euo pipefail

# This script handles Claude preferences, CLAUDE.md, and Gemini configuration setup.
# Claude hooks and agents are now provided by the claude-plugin/
# Install with: claude plugin install ~/dotfiles/claude-plugin --scope user

# Source setup utilities
DOTFILESDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export SETUP_ROOT="$DOTFILESDIR"
source "$DOTFILESDIR/setup/core/utils.sh"

# Colors are already defined in init.sh (sourced by utils.sh)

# Ensure showClearContextOnPlanAccept and the auto default permission mode are
# set in Claude settings. defaultMode "auto" only takes effect from user or
# managed settings, so it goes here rather than in a project or a plugin.
CLAUDE_SETTINGS_FILE="$HOME/.claude/settings.json"
CLAUDE_SETTINGS_PATCH='.showClearContextOnPlanAccept = true | .permissions.defaultMode = "auto"'
mkdir -p "$HOME/.claude"
if [[ -f "$CLAUDE_SETTINGS_FILE" ]]; then
    jq "$CLAUDE_SETTINGS_PATCH" "$CLAUDE_SETTINGS_FILE" > "$CLAUDE_SETTINGS_FILE.tmp"
    mv "$CLAUDE_SETTINGS_FILE.tmp" "$CLAUDE_SETTINGS_FILE"
else
    jq -n "$CLAUDE_SETTINGS_PATCH" > "$CLAUDE_SETTINGS_FILE"
fi
print_status "Set showClearContextOnPlanAccept and auto default mode in Claude settings"

# Setup Gemini configuration
print_status "Setting up Gemini configuration"
GEMINI_SETTINGS_FILE="$HOME/.gemini/settings.json"
PLUGIN_HOOKS_FILE="$DOTFILESDIR/claude-plugin/hooks/hooks.json"

if [[ -f "$PLUGIN_HOOKS_FILE" ]]; then
    mkdir -p "$HOME/.gemini"
    # Transform PostToolUse -> AfterTool, expand ${CLAUDE_PLUGIN_ROOT} to absolute path,
    # and rename tool matchers for Gemini
    TRANSFORMED_HOOKS=$(jq --arg PLUGINDIR "$DOTFILESDIR/claude-plugin" '
        .hooks.AfterTool = .hooks.PostToolUse |
        del(.hooks.PostToolUse) |
        walk(if type == "string" then
            gsub("\\$\\{CLAUDE_PLUGIN_ROOT\\}"; $PLUGINDIR) |
            gsub("Write"; "write_file") |
            gsub("Edit"; "replace")
        else . end)
    ' "$PLUGIN_HOOKS_FILE")

    if [[ -f "$GEMINI_SETTINGS_FILE" ]]; then
        print_status "Merging Gemini hooks into existing settings"
        echo "$TRANSFORMED_HOOKS" | jq -s '.[0] * .[1]' "$GEMINI_SETTINGS_FILE" - > "$GEMINI_SETTINGS_FILE.tmp"
        mv "$GEMINI_SETTINGS_FILE.tmp" "$GEMINI_SETTINGS_FILE"
    else
        print_status "Creating new Gemini settings file with hooks"
        echo "$TRANSFORMED_HOOKS" | jq '. + {"model": "gemini"}' > "$GEMINI_SETTINGS_FILE"
    fi
else
    print_warning "$PLUGIN_HOOKS_FILE not found, skipping Gemini hooks setup"
fi

# Setup agents for Gemini (Claude agents are provided by the plugin)
PLUGIN_AGENTS_DIR="$DOTFILESDIR/claude-plugin/agents"
copy_agent_files "$PLUGIN_AGENTS_DIR" "$HOME/.gemini/agents" "Gemini"

# Setup skills for Gemini
PLUGIN_SKILLS_DIR="$DOTFILESDIR/claude-plugin/skills"
if [[ -d "$PLUGIN_SKILLS_DIR" ]]; then
    print_status "Setting up Gemini skills"
    GEMINI_SKILLS_DIR="$HOME/.gemini/skills"
    # Names of the skills this script installed, so a skill removed from the plugin is removed here too,
    # while skills added to Gemini by hand are never touched.
    GEMINI_SKILLS_MANIFEST="$GEMINI_SKILLS_DIR/.dotfiles-managed-skills"
    mkdir -p "$GEMINI_SKILLS_DIR"
    if [[ -f "$GEMINI_SKILLS_MANIFEST" ]]; then
        while IFS= read -r skill; do
            [[ -n "$skill" && "$skill" != */* && "$skill" != .* ]] || continue
            if [[ ! -d "$PLUGIN_SKILLS_DIR/$skill" && -e "$GEMINI_SKILLS_DIR/$skill" ]]; then
                rm -rf "${GEMINI_SKILLS_DIR:?}/$skill"
                print_status "Removed Gemini skill no longer in the plugin: $skill"
            fi
        done < "$GEMINI_SKILLS_MANIFEST"
    fi
    : > "$GEMINI_SKILLS_MANIFEST.tmp"
    for src in "$PLUGIN_SKILLS_DIR"/*/; do
        src="${src%/}"
        skill="$(basename "$src")"
        # Replace the whole skill, so files deleted from it in the plugin do not linger
        rm -rf "${GEMINI_SKILLS_DIR:?}/$skill"
        cp -R "$src" "$GEMINI_SKILLS_DIR/$skill"
        echo "$skill" >> "$GEMINI_SKILLS_MANIFEST.tmp"
    done
    mv "$GEMINI_SKILLS_MANIFEST.tmp" "$GEMINI_SKILLS_MANIFEST"
    print_success "Gemini skills setup complete"
else
    print_warning "$PLUGIN_SKILLS_DIR not found, skipping Gemini skills setup"
fi

# Link Claude rules, so edits and pulls apply without rerunning this script
link_claude_rules "$DOTFILESDIR/.claude/rules" "$HOME/.claude/rules"

# Transform Gemini agents to remove color:, model:, quote descriptions, and add max_turns
GEMINI_AGENTS_DIR="$HOME/.gemini/agents"
if [[ -d "$GEMINI_AGENTS_DIR" ]]; then
    print_status "Transforming Gemini agents"
    # Use gsed on macOS for GNU sed compatibility
    SED="sed"
    if [[ "$(uname)" == "Darwin" ]]; then
        SED="gsed"
    fi

    find "$GEMINI_AGENTS_DIR" -name "*.md" -type f | while read -r agent_file; do
        # Remove color: line
        "$SED" -i '/^color:/d' "$agent_file"
        # Remove model: line
        "$SED" -i '/^model:/d' "$agent_file"
        # Remove memory: line (not part of Gemini's agent schema)
        "$SED" -i '/^memory:/d' "$agent_file"
        # Quote description: value if not already quoted and not a YAML block scalar (> or |)
        "$SED" -i 's|^description: \([^"|>].*\)$|description: "\1"|' "$agent_file"
        # Add max_turns: 30 after name: line (safe single-line anchor; inserting
        # after description: would break folded/literal block scalars). Skip if present.
        if ! grep -q '^max_turns:' "$agent_file"; then
            "$SED" -i '/^name:/a\max_turns: 30' "$agent_file"
        fi
    done
fi

# Setup global CLAUDE.md: import the shared file instead of copying it, so a pull is enough to sync
CLAUDE_MD_SHARED="$DOTFILESDIR/claude/global.md"
if [[ -f "$CLAUDE_MD_SHARED" ]]; then
    CLAUDE_MD_IMPORT="$(mktemp)"
    # Claude Code needs spaces in import paths backslash-escaped
    printf '@%s\n' "${CLAUDE_MD_SHARED// /\\ }" > "$CLAUDE_MD_IMPORT"
    update_managed_section "$HOME/.claude/CLAUDE.md" "$CLAUDE_MD_IMPORT"
    rm -f "$CLAUDE_MD_IMPORT"
else
    print_warning "$CLAUDE_MD_SHARED not found, skipping CLAUDE.md setup"
fi

# Setup gemini.md
GEMINI_MD_DOTFILES="$DOTFILESDIR/.gemini/gemini.md.dotfiles"
GEMINI_MD_TARGET="$HOME/.gemini/GEMINI.md"
if [[ -f "$GEMINI_MD_DOTFILES" ]]; then
    update_managed_section "$GEMINI_MD_TARGET" "$GEMINI_MD_DOTFILES"
else
    print_warning "$GEMINI_MD_DOTFILES not found, skipping gemini.md setup"
fi

print_success "Claude and Gemini configuration setup complete"
