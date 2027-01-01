#!/bin/sh
# treg CLI installer  -  curl -fsSL {BASE}/install.sh | sh
# Installs the `treg` command and points it at this server ({BASE}).
set -e

BASE="{BASE}"

# Optional token for a one-shot, fully-authed setup:
#   curl -fsSL {BASE}/install.sh | sh -s -- --token <key>      (or: TREG_TOKEN=<key> … | sh)
# With it, this installs the CLI + skill AND signs in + registers the MCP server into every supported
# agent, header-authed — no browser. The key bakes in the team, so nothing else is needed. Without a
# token, it installs the CLI + skill and prints the sign-in step (the original behavior, unchanged).
#
# `--code <code>` does the same with a one-time setup code. Only the binary CLI takes one, so that is
# installed whatever its share; if it cannot be, the Python CLI is, and prints the sign-in step.
#
# Only the treg skill installs by default. The registry's other skills are opt-in, named with
#   curl -fsSL {BASE}/install.sh | sh -s -- --skills lead-signals,recruit      (or: --skills all)
#
# An affiliate partner's code is left for the first team made after the
# next `treg login`:
#   curl -fsSL {BASE}/install.sh | sh -s -- --ref <code>                     (or: TREG_REF=<code> … | sh)
#     leaves an affiliate partner's code in ~/.treg/ref for the binary CLI's next team
TOKEN="${TREG_TOKEN:-}"
CODE=""
SKILLS=""
REF="${TREG_REF:-}"
# The code when fetched as {BASE}/i/<code>; empty on the plain URL.
AD_LINK="{AD_LINK}"
while [ $# -gt 0 ]; do
  case "$1" in
    --token) TOKEN="${2:-}"; [ $# -gt 1 ] && shift; shift ;;
    --token=*) TOKEN="${1#--token=}"; shift ;;
    --code) CODE="${2:-}"; [ $# -gt 1 ] && shift; shift ;;
    --code=*) CODE="${1#--code=}"; shift ;;
    --skills) SKILLS="${2:-}"; [ $# -gt 1 ] && shift; shift ;;
    --skills=*) SKILLS="${1#--skills=}"; shift ;;
    --ref) REF="${2:-}"; [ $# -gt 1 ] && shift; shift ;;
    --ref=*) REF="${1#--ref=}"; shift ;;
    *) shift ;;
  esac
done
# Install from PyPI (fast, public, no git clone). The base package is the light CLI; the FastAPI/DB
# server stack is the `tools-registry[server]` extra, which people who self-host install separately.
#
# `[proxy]` is included here on purpose. It adds only `cryptography`, which is what `treg <command>`
# needs to generate this machine's certificate authority — and it ships as a prebuilt wheel, so there
# is no compiler and no meaningful wait. Without it the headline feature (`treg claude`) stops on its
# first run asking to be installed, which is a bad first minute. `pip install tools-registry` stays
# light for anyone who wants only the plain CLI.
SRC="tools-registry[proxy]"

# The supported interpreter range — keep in sync with `requires-python` in pyproject.toml.
# Passed explicitly because uv otherwise resolves against its DEFAULT interpreter (its own managed
# Python first), and when that is outside the range — a machine whose uv-managed default is 3.11,
# or 3.14+ once that ships as the OS default — the install dies on resolution instead of picking
# (or downloading) a compatible Python. With the constraint, uv fetches one if none is installed.
PYREQ=">=3.12,<3.14"

# Install telemetry, the CLI's own rules (docs/context/interface/cli.md): only a registry that sets a
# PostHog key sends, and only when the user already agreed (TREG_TELEMETRY=1|true|on, or `"telemetry":
# true` in the config of an earlier install). TREG_TELEMETRY=0|false|off or DO_NOT_TRACK=1 win, and a
# failed send never changes the install. The id is the CLI's `analytics-id`, written here when it is
# missing, so a later command joins the install that produced it.
PH_KEY="{POSTHOG_KEY}"
PH_HOST="{POSTHOG_HOST}"
BINARY_PERCENT="{BINARY_PERCENT}"
MIGRATE_PERCENT="{MIGRATE_PERCENT}"
CHANNEL=stable
BINARY_TRIED=""
METHOD=""
VERSION=""
ON_PATH=false
clean() { printf '%s' "$1" | tr -cd 'A-Za-z0-9._+-' | cut -c1-40; }
treg_version() { clean "$(treg --version 2>/dev/null | awk '{print $2}')"; }
new_uuid() {
  if [ -r /proc/sys/kernel/random/uuid ]; then
    cat /proc/sys/kernel/random/uuid
  elif command -v uuidgen >/dev/null 2>&1; then
    uuidgen | tr 'A-F' 'a-f'
  else
    od -An -N16 -tx1 /dev/urandom | tr -d ' \n' |
      sed -E 's/^(.{8})(.{4})(.{4})(.{4})(.{12})$/\1-\2-\3-\4-\5/'
  fi
}
config_file() {
  # shellcheck disable=SC2088 # a literal ~/ in TREG_CONFIG, which the CLI expands itself
  case "${TREG_CONFIG:-}" in
    "") printf '%s' "$HOME/.treg/config.json" ;;
    "~/"*) printf '%s' "$HOME/${TREG_CONFIG#"~/"}" ;;
    *) printf '%s' "$TREG_CONFIG" ;;
  esac
}
case "$(printf '%s' "${TREG_TELEMETRY:-}" | tr '[:upper:]' '[:lower:]')" in 1|true|on) ;; 0|false|off) PH_KEY="" ;;
  *) grep -qE '"telemetry": *true' "$(config_file)" 2>/dev/null || PH_KEY="" ;; esac
[ "${DO_NOT_TRACK:-}" = "1" ] && PH_KEY=""
install_id() {
  dir=$(dirname "$(config_file)")
  file="$dir/analytics-id"
  if [ ! -s "$file" ]; then
    mkdir -p "$dir" 2>/dev/null || return 0
    (umask 077; set -C; new_uuid > "$file") 2>/dev/null || true
  fi
  id=$(tr -d ' \n' < "$file" 2>/dev/null) || return 0
  printf '%s' "$id" | grep -qiE '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' && printf '%s' "$id"
}
report() {  # report <step> [reason]
  [ -n "$PH_KEY" ] && [ -n "$INSTALL_ID" ] && command -v curl >/dev/null 2>&1 || return 0
  props="\"install_step\":\"$1\",\"reason\":\"${2:-}\",\"method\":\"$METHOD\",\"prior_version\":\"$PRIOR_VERSION\""
  props="$props,\"version\":\"$VERSION\",\"on_path\":$ON_PATH,\"os\":\"$OS\",\"arch\":\"$ARCH\""
  props="$props,\"ad_link\":$AD,\"with_token\":$TOK,\"arm\":\"$ARM\",\"\$process_person_profile\":false,\"\$geoip_disable\":true"
  curl -fsS --connect-timeout 2 --max-time 3 -H 'Content-Type: application/json' \
    -d "{\"api_key\":\"$PH_KEY\",\"event\":\"cli_install_step\",\"distinct_id\":\"$INSTALL_ID\",\"properties\":{$props}}" \
    "$PH_HOST/i/v0/e/" >/dev/null 2>&1 || true
}
leave_ad_link() {
  if [ -n "$AD_LINK" ]; then
    mkdir -p "$HOME/.treg" 2>/dev/null && printf '%s\n' "$AD_LINK" > "$HOME/.treg/ad-link" 2>/dev/null || true
  fi
}
leave_ref() {  # the same allowlist the CLI and the server apply; anything else is dropped
  code=$(printf '%s' "$REF" | tr '[:upper:]' '[:lower:]')
  if printf '%s' "$code" | grep -qE '^[a-z0-9][a-z0-9-]{2,31}$'; then
    mkdir -p "$HOME/.treg" 2>/dev/null && printf '%s\n' "$code" > "$HOME/.treg/ref" 2>/dev/null || true
  fi
}
install_binary() {  # install_binary [note]: the binary CLI's installer on its stable channel
  note="${1:-}"
  BINARY_TRIED=1
  script=$(curl -fsSL "$BASE/install.sh?channel=beta" 2>/dev/null) || return 1
  case "$script" in "#!/bin/sh"*) ;; *) return 1 ;; esac
  [ -z "$note" ] || printf '\n%s\n\n' "$note"
  leave_ad_link
  set -- --channel "$CHANNEL"
  if [ -n "$CODE" ]; then set -- "$@" --code "$CODE"; fi
  if [ -n "$TOKEN" ]; then set -- "$@" --token "$TOKEN"; fi
  if [ -n "$SKILLS" ]; then set -- "$@" --skills "$SKILLS"; fi
  if [ -n "$REF" ]; then set -- "$@" --ref "$REF"; fi
  sh -c "$script" install-bin "$@"
}
fail() {  # fail <reason>
  report failed "$1"
  [ -z "$PRIOR_VERSION" ] && [ -z "$BINARY_TRIED" ] || exit 1
  install_binary "Installing the treg binary instead, which needs no Python…"
  exit $?
}
INSTALL_ID=""
[ -n "$PH_KEY" ] && INSTALL_ID=$(install_id || true)
OS=$(clean "$(uname -s 2>/dev/null)")
ARCH=$(clean "$(uname -m 2>/dev/null)")
PRIOR_VERSION=$(treg_version || true)
AD=false; [ -n "$AD_LINK" ] && AD=true
TOK=false; [ -n "$TOKEN" ] && TOK=true
ARM=python
case "$PRIOR_VERSION" in
  "") SHARE=$BINARY_PERCENT ;;
  0.*) SHARE=$MIGRATE_PERCENT ;;
  [1-9]*)
    SHARE=100
    grep -qE '"channel": *"beta"' "$(config_file)" 2>/dev/null && CHANNEL=beta ;;
  *) SHARE=0 ;;
esac
[ -z "$CODE" ] || SHARE=100
if [ "$SHARE" -gt 0 ] 2>/dev/null; then
  if [ -n "$INSTALL_ID" ]; then
    slot=$(printf '%s' "$INSTALL_ID" | cksum | cut -d' ' -f1)
  else
    slot=$(od -An -N4 -tu4 /dev/urandom | tr -d ' \n')
  fi
  if [ $((slot % 100)) -lt "$SHARE" ]; then ARM=binary; fi
fi
report started

printf '\n\033[38;5;173m▚ treg\033[0m - installing the treg CLI…\n\n'

if [ "$ARM" = binary ]; then
  install_binary && exit 0
  case "$PRIOR_VERSION" in [1-9]*)
    printf '\nCould not update the treg binary; treg %s is unchanged.\n' "$PRIOR_VERSION" >&2
    fail binary_install ;;
  esac
  printf '\nInstalling the Python CLI instead…\n\n'
fi

if command -v uv >/dev/null 2>&1; then
  METHOD=uv
  uv tool install --force --python "$PYREQ" "$SRC" || fail install_command
elif command -v pipx >/dev/null 2>&1; then
  METHOD=pipx
  # pipx needs a concrete interpreter, not a range — probe for one inside PYREQ before falling
  # back to pipx's default (which is pipx's own Python and may be outside the range).
  PIPX_PY=""
  for py in python3.13 python3.12; do
    if command -v "$py" >/dev/null 2>&1; then PIPX_PY="$py"; break; fi
  done
  if [ -n "$PIPX_PY" ]; then
    pipx install --force --python "$PIPX_PY" "$SRC" || fail install_command
  else
    pipx install --force "$SRC" || fail install_command
  fi
elif command -v pip3 >/dev/null 2>&1; then
  METHOD=pip3
  # pip can only install into the interpreter it belongs to. Outside PYREQ it prints a wall of
  # "Ignored the following versions" and dies — say what is wrong and how to fix it instead.
  if ! pip3 --version 2>/dev/null | grep -qE '\(python 3\.1[23]\)'; then
    echo "pip3 belongs to $(pip3 --version 2>/dev/null | sed -n 's/.*(python \([0-9.]*\)).*/Python \1/p'), but treg needs Python 3.12 or 3.13." >&2
    echo "Easiest fix — install uv (it fetches a matching Python by itself), then rerun this command:" >&2
    echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    fail python_version
  fi
  pip3 install --user --upgrade "$SRC" || fail install_command
else
  echo "Need Python 3.12 or 3.13 and one of: uv (recommended), pipx, or pip3." >&2
  echo "Install uv:  https://docs.astral.sh/uv/getting-started/installation/" >&2
  fail no_installer
fi

if command -v treg >/dev/null 2>&1; then
  ON_PATH=true
  VERSION=$(treg_version || true)
fi
report installed

# point the CLI at this server (falls back silently on older CLIs)
treg config --base-url "$BASE" >/dev/null 2>&1 || true

# Fetched as {BASE}/i/<code>: leave the code for the next `treg login`.
leave_ad_link
leave_ref

# install the official treg skill into every detected agent so it knows how to use treg.
# `treg skill bootstrap` fans out across all supported agents (Claude Code, Cursor, Codex, Gemini,
# Copilot, OpenCode, Windsurf, …). A CLI too old for `--skills` still installs the treg skill
# without it; one too old for bootstrap gets the Claude-only drop.
if [ -n "$SKILLS" ] && treg skill bootstrap --skills "$SKILLS" 2>/dev/null; then
  :
elif treg skill bootstrap 2>/dev/null; then
  :
else
  SKILL_DIR="$HOME/.claude/skills/treg"
  if mkdir -p "$SKILL_DIR" 2>/dev/null && curl -fsSL "$BASE/skill.md" -o "$SKILL_DIR/SKILL.md" 2>/dev/null; then
    printf '\033[32m✓\033[0m Installed the \033[1mtreg\033[0m skill for Claude Code (%s)\n' "$SKILL_DIR"
  fi
fi

# One-shot authed setup when a token was passed: sign in (the key bakes in the team) and register the
# MCP server into every supported agent, header-authed. Both are best-effort — a failure here never
# fails the install, since the CLI + skill are already in place.
if [ -n "$TOKEN" ]; then
  # Show login's own error: it can fail after the token was accepted.
  if LOGIN_ERR=$(treg login --token "$TOKEN" 2>&1 >/dev/null); then
    printf '\033[32m✓\033[0m Signed in.\n'
    treg mcp install 2>/dev/null || true
  else
    printf '\033[33m!\033[0m Sign-in with that token failed: %s\n' "$(printf '%s\n' "$LOGIN_ERR" | tail -n 1)"
    printf '  Run \033[1mtreg login\033[0m to sign in.\n'
  fi
  printf '\n\033[32m✓\033[0m treg is set up. Docs & tutorial:  %s/tutorial\n\n' "$BASE"
else
  printf '\n\033[32m✓\033[0m Installed \033[1mtreg\033[0m. Next:\n'
  printf '    \033[38;5;173mtreg login\033[0m      # sign in (GitHub or email) - first login registers you\n'
  printf '\nDocs & interactive tutorial:  %s/tutorial\n\n' "$BASE"
fi
