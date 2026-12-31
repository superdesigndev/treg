#!/bin/sh
# treg installer for the binary CLI: curl -fsSL {BASE}/install.sh?channel=beta | sh
#
# Downloads one file for this machine from the release the registry names (from the release's
# mirror when that fails), checks it against the release's SHA256SUMS, puts it in ~/.local/bin
# (TREG_INSTALL_DIR to change) and points it at this registry. Every older treg (any Python version) runs `sh -c "<this script>"` with no arguments on
# `treg update`, so it must work that way too.
#
#   --token <t>    sign in non-interactively (also TREG_TOKEN) and register the MCP server
#   --code <c>     sign in with a one-time setup code and register the MCP server
#   --skills <s>   passed to `treg skill bootstrap`
#   --channel <c>  stable or beta (default {CHANNEL})
#   --ref <code>   an affiliate partner's code for the team created next (also TREG_REF)
set -eu

BASE="{BASE}"
AD_LINK="{AD_LINK}"
CHANNEL="${TREG_CHANNEL:-{CHANNEL}}"
TOKEN="${TREG_TOKEN:-}"
CODE=""
SKILLS=""
REF="${TREG_REF:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --token) TOKEN="${2:-}"; shift 2 ;;
    --token=*) TOKEN="${1#*=}"; shift ;;
    --code) CODE="${2:-}"; [ $# -gt 1 ] && shift; shift ;;
    --code=*) CODE="${1#*=}"; shift ;;
    --skills) SKILLS="${2:-}"; shift 2 ;;
    --skills=*) SKILLS="${1#*=}"; shift ;;
    --channel) CHANNEL="${2:-}"; shift 2 ;;
    --channel=*) CHANNEL="${1#*=}"; shift ;;
    --ref) REF="${2:-}"; [ $# -gt 1 ] && shift; shift ;;
    --ref=*) REF="${1#*=}"; shift ;;
    *) printf 'treg install: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
case "$CHANNEL" in stable|beta) ;; *) printf 'treg install: --channel is stable or beta\n' >&2; exit 2 ;; esac

say() { printf '%s\n' "$*"; }
fail() { printf 'treg install: %s\n' "$*" >&2; report failed "$REASON"; exit 1; }
# How a path reads to a person: ~/... under the home directory.
shown() { case "$1" in "$HOME"/*) printf '~/%s' "${1#"$HOME"/}" ;; *) printf '%s' "$1" ;; esac; }

# Install telemetry under the CLI's rules (docs/context/interface/cli.md), sent to this registry, which
# forwards it without the address: only when the user already agreed (TREG_TELEMETRY=1|true|on, or
# `treg config --telemetry on` before a reinstall). TREG_TELEMETRY=0|false|off or DO_NOT_TRACK=1 win,
# and a failed send never changes the install.
TELEMETRY=""
clean() { printf '%s' "$1" | tr -cd 'A-Za-z0-9._+-' | cut -c1-40; }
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
config_dir() {
  # shellcheck disable=SC2088 # a literal ~/ in TREG_CONFIG, which the CLI expands itself
  case "${TREG_CONFIG:-}" in
    "") printf '%s' "$HOME/.treg" ;;
    "~/"*) dirname "$HOME/${TREG_CONFIG#"~/"}" ;;
    *) dirname "$TREG_CONFIG" ;;
  esac
}
case "$(printf '%s' "${TREG_TELEMETRY:-}" | tr '[:upper:]' '[:lower:]')" in 1|true|on) TELEMETRY=1 ;; 0|false|off) ;;
  *) grep -qE '"telemetry": *true' "$(config_dir)/$(basename "${TREG_CONFIG:-config.json}")" 2>/dev/null && TELEMETRY=1 ;; esac
[ "${DO_NOT_TRACK:-}" = "1" ] && TELEMETRY=""
install_id() {
  dir=$(config_dir)
  file="$dir/analytics-id"
  if [ ! -s "$file" ]; then
    mkdir -p "$dir" 2>/dev/null || return 0
    (umask 077; set -C; new_uuid > "$file") 2>/dev/null || true
  fi
  id=$(tr -d ' \n' < "$file" 2>/dev/null) || return 0
  printf '%s' "$id" | grep -qiE '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' && printf '%s' "$id"
}
report() {  # report <step> [reason]
  [ -n "$TELEMETRY" ] && [ -n "$INSTALL_ID" ] && command -v curl >/dev/null 2>&1 || return 0
  props="\"install_step\":\"$1\",\"reason\":\"${2:-}\",\"method\":\"binary\",\"prior_version\":\"$PRIOR_VERSION\""
  props="$props,\"version\":\"$VERSION\",\"on_path\":$ON_PATH,\"os\":\"$UNAME_S\",\"arch\":\"$UNAME_M\""
  props="$props,\"ad_link\":$AD,\"with_token\":$TOK,\"channel\":\"$CHANNEL\""
  props="$props,\"source\":\"$SOURCE\",\"detail\":\"$DETAIL\",\"mirror_detail\":\"$MIRROR_DETAIL\""
  [ -z "$SECS" ] || props="$props,\"seconds\":$SECS"
  curl -fsS --connect-timeout 2 --max-time 3 -H 'Content-Type: application/json' \
    -d "{\"events\":[{\"event\":\"cli_install_step\",\"distinct_id\":\"$INSTALL_ID\",\"uuid\":\"$(new_uuid)\",\"properties\":{$props}}]}" \
    "$BASE/cli/events" >/dev/null 2>&1 || true
}

REASON=""
VERSION=""
SOURCE=""
DETAIL=""
MIRROR_DETAIL=""
SECS=""
ON_PATH=false
UNAME_S=$(clean "$(uname -s 2>/dev/null)")
UNAME_M=$(clean "$(uname -m 2>/dev/null)")
PRIOR_VERSION=$(clean "$(treg --version 2>/dev/null | awk '{print $2}')" || true)
AD=false; [ -n "$AD_LINK" ] && AD=true
TOK=false; [ -n "$TOKEN" ] && TOK=true
INSTALL_ID=""
[ -n "$TELEMETRY" ] && INSTALL_ID=$(install_id || true)
report started

case "$UNAME_S" in
  Darwin) OS=darwin ;;
  Linux) OS=linux ;;
  MINGW*|MSYS*|CYGWIN*) OS=windows ;;
  *) REASON=unsupported_os; fail "this installer supports macOS, Linux and Windows (Git Bash); on Windows PowerShell run: irm $BASE/install.ps1 | iex" ;;
esac
case "$UNAME_M" in
  x86_64|amd64) ARCH=amd64 ;;
  arm64|aarch64) ARCH=arm64 ;;
  *) REASON=unsupported_arch; fail "no treg build for $UNAME_M" ;;
esac
command -v curl >/dev/null 2>&1 || { REASON=no_curl; fail "curl is required"; }

EXE=treg
[ "$OS" = windows ] && EXE=treg.exe
DIR="${TREG_INSTALL_DIR:-$HOME/.local/bin}"
BIN="$DIR/$EXE"

SIGNED_IN=""
sign_in() {  # sign_in <treg>: a failure leaves the install as it is
  if [ -n "$CODE" ]; then
    "$1" login --code "$CODE" || return 0
  elif [ -n "$TOKEN" ]; then
    TREG_TOKEN="" "$1" login --token "$TOKEN" || return 0
  else
    return 0
  fi
  SIGNED_IN=1
  "$1" mcp install || true
}

# A Homebrew install on PATH is upgraded by Homebrew: installing a second copy would leave PATH
# order to decide which one runs.
current=$(command -v treg 2>/dev/null || true)
case "$current" in
  */Cellar/*|/opt/homebrew/*|/home/linuxbrew/*|*/.linuxbrew/*)
    if [ "$CHANNEL" = stable ]; then
      say "treg is installed with Homebrew ($current). Upgrade it with: brew upgrade treg"
      if [ -n "$CODE" ]; then
        if "$current" login --help 2>/dev/null | grep -q -e '--code'; then
          "$current" config --base-url "$BASE" >/dev/null && sign_in "$current"
          [ -n "$SIGNED_IN" ] || "$current" whoami >/dev/null 2>&1 || say "Next: treg login"
        else
          say "This version cannot use a setup code, so the code was not used. Upgrade, then run this command again."
        fi
      fi
      report installed
      exit 0
    fi ;;
esac

manifest=$(curl -fsSL "$BASE/cli/latest?channel=$CHANNEL&os=$OS&arch=$ARCH") || {
  REASON=no_release; fail "could not ask $BASE which treg release to install"; }
field() { printf '%s' "$manifest" | tr -d '\n' | sed -n "s/.*\"$1\": *\"\\([^\"]*\\)\".*/\\1/p"; }
VERSION=$(clean "$(field version)")
URL=$(field url)
SUMS_URL=$(field checksums_url)
MIRROR_URL=$(field mirror_url)
SHA256=$(field sha256)
ARCHIVE=$(field archive)
[ -n "$VERSION" ] && [ -n "$URL" ] && [ -n "$SUMS_URL" ] && [ -n "$ARCHIVE" ] || {
  REASON=bad_manifest; fail "the registry's release answer is incomplete"; }
if command -v sha256sum >/dev/null 2>&1; then
  sha256() { sha256sum "$1" | awk '{print $1}'; }
elif command -v shasum >/dev/null 2>&1; then
  sha256() { shasum -a 256 "$1" | awk '{print $1}'; }
else
  REASON=no_sha256; fail "sha256sum or shasum is required to verify the download"
fi

# What a file that failed its checksum holds, by its first bytes: an archive, or a page some proxy
# or filter answered with.
kind() {
  head=$(head -c 4 "$1" 2>/dev/null | od -An -tx1 | tr -d ' \n')
  case "$head" in
    "") printf empty ;;
    1f8b*) printf gzip ;;
    504b*) printf zip ;;
    3c*) printf html ;;
    *) printf other ;;
  esac
}
# fetch <archive url> [checksums url]: the archive in $TMP, matching the sum the registry named or,
# without one, the release's SHA256SUMS. A transfer that stalls is given up so the mirror gets its
# turn. curl writes to a relative path: a Windows curl.exe under Git Bash cannot open /tmp/... when
# MSYS_NO_PATHCONV is set. On failure REASON says which step and DETAIL why: curl's exit code, or
# what the mismatching file holds.
fetch() {
  rm -f "$TMP/$ARCHIVE" "$TMP/SHA256SUMS"
  (cd "$TMP" && curl -fsSL --connect-timeout 15 --speed-limit 10240 --speed-time 30 -o "$ARCHIVE" "$1") || {
    rc=$?; REASON=download; DETAIL="curl_$rc"; return 1; }
  want=$SHA256
  if [ -z "$want" ]; then
    (cd "$TMP" && curl -fsSL --connect-timeout 15 --max-time 60 -o SHA256SUMS "$2") || {
      rc=$?; REASON=download; DETAIL="curl_$rc"; return 1; }
    want=$(awk -v f="$ARCHIVE" '$2 == f || $2 == "*"f {print $1}' "$TMP/SHA256SUMS")
    [ -n "$want" ] || { REASON=checksum; DETAIL=sums_missing; return 1; }
  fi
  [ "$want" = "$(sha256 "$TMP/$ARCHIVE")" ] || { REASON=checksum; DETAIL="got_$(kind "$TMP/$ARCHIVE")"; return 1; }
}
download_failed() {
  if [ "$REASON" = checksum ]; then fail "the download does not match the release's SHA256SUMS"; fi
  fail "could not download $URL${MIRROR_URL:+ or its mirror}"
}

TMP=$(mktemp -d 2>/dev/null || mktemp -d -t treg) || { REASON=temp_dir; fail "cannot create a temporary directory"; }
trap 'rm -rf "$TMP"' EXIT INT TERM
say "Downloading treg $VERSION ($OS/$ARCH)..."
started=$(date +%s)
if fetch "$URL" "$SUMS_URL"; then
  SOURCE=primary
else
  SECS=$(( $(date +%s) - started ))
  # The mirror only with the registry's sum: nothing it serves is trusted on its own.
  [ -n "$MIRROR_URL" ] && [ -n "$SHA256" ] || download_failed
  first_reason=$REASON
  first=$DETAIL
  say "That failed ($first); trying the mirror..."
  if fetch "$MIRROR_URL"; then
    SOURCE=mirror
  else
    MIRROR_DETAIL=$DETAIL
    REASON=$first_reason
  fi
  DETAIL=$first
  [ "$SOURCE" = mirror ] || download_failed
fi

mkdir -p "$TMP/x"
# Not every Git Bash has unzip, and its own tar reads no zip; Windows' tar.exe does. -o: as root,
# tar would give the file the build machine's owner, which some sandboxes refuse.
case "$ARCHIVE" in
  *.zip) (cd "$TMP/x" && { unzip -q "../$ARCHIVE" 2>/dev/null ||
    "${SYSTEMROOT:-C:/Windows}/System32/tar.exe" -xf "../$ARCHIVE" 2>/dev/null ||
    tar -xf "../$ARCHIVE"; }) ;;
  *) tar -xozf "$TMP/$ARCHIVE" -C "$TMP/x" ;;
esac || { REASON=archive; fail "cannot unpack $ARCHIVE"; }
[ -f "$TMP/x/$EXE" ] || { REASON=archive; fail "the archive holds no $EXE"; }
mkdir -p "$DIR" || { REASON=install_dir; fail "cannot create $DIR"; }
# Same-directory copy, then rename: an interrupted install never leaves a half-written treg, and
# a running treg keeps its old file.
cannot_write() { rm -f "$DIR/.$EXE.new"; REASON=install_command; fail "cannot write $BIN"; }
cp "$TMP/x/$EXE" "$DIR/.$EXE.new" && chmod 755 "$DIR/.$EXE.new" || cannot_write
RUN=$BIN
if ! mv -f "$DIR/.$EXE.new" "$BIN" 2>/dev/null; then
  [ "$OS" = windows ] && [ -e "$BIN" ] || cannot_write
  # Windows can neither replace nor rename a running treg.exe, such as the Python CLI's during
  # its `treg update`: setup runs the staged copy, and a detached waiter started at the end moves
  # it in once the old one exits.
  RUN="$DIR/.$EXE.new"
  DETAIL=${DETAIL:-deferred}
fi

if [ "$RUN" != "$BIN" ] || [ "$(command -v treg 2>/dev/null || true)" = "$BIN" ]; then
  ON_PATH=true
fi
export TREG_NO_AUTO_UPDATE=1
"$RUN" config --base-url "$BASE" --channel "$CHANNEL" >/dev/null || {
  REASON=run; fail "the installed $(shown "$BIN") does not run"; }
if [ -n "$AD_LINK" ]; then
  dir=$(config_dir)
  mkdir -p "$dir" && printf '%s' "$AD_LINK" > "$dir/ad-link" || true
fi
REF=$(printf '%s' "$REF" | tr '[:upper:]' '[:lower:]')
if printf '%s' "$REF" | grep -qE '^[a-z0-9][a-z0-9-]{2,31}$'; then
  dir=$(config_dir)
  mkdir -p "$dir" && printf '%s\n' "$REF" > "$dir/ref" || true
fi
if [ -n "$SKILLS" ]; then
  "$RUN" skill bootstrap --skills "$SKILLS" || true
else
  "$RUN" skill bootstrap || true
fi
sign_in "$RUN"
report installed

say ""
if [ "$RUN" = "$BIN" ]; then
  say "Installed treg $VERSION to $(shown "$BIN")"
else
  say "Installed treg $VERSION; it replaces $(shown "$BIN") as soon as the running treg exits"
fi
if [ "$ON_PATH" = true ]; then
  [ -n "$SIGNED_IN" ] || "$RUN" whoami >/dev/null 2>&1 || say "Next: treg login"
else
  case "${SHELL:-}" in
    */zsh) rc="$HOME/.zshrc" ;;
    */bash) if [ "$OS" = darwin ]; then rc="$HOME/.bash_profile"; else rc="$HOME/.bashrc"; fi ;;
    */fish) rc="" ;;
    *) rc="$HOME/.profile" ;;
  esac
  case "$DIR" in
    "$HOME"/*) entry="\$HOME/${DIR#"$HOME"/}" ;;
    *) entry="$DIR" ;;
  esac
  found=$(command -v treg 2>/dev/null || true)
  if [ -n "$found" ]; then
    say "Another treg comes first on your PATH: $(shown "$found")"
    say "Remove it, or put $(shown "$DIR") first on PATH:"
  else
    say "$(shown "$DIR") is not on your PATH. Add it:"
  fi
  if [ -z "$rc" ]; then
    say "  fish_add_path $(shown "$DIR")"
  else
    say "  echo 'export PATH=\"$entry:\$PATH\"' >> $(shown "$rc") && . $(shown "$rc")"
  fi
  [ -n "$SIGNED_IN" ] || say "Then: treg login"
fi
if [ "$RUN" != "$BIN" ]; then
  # shellcheck disable=SC2016 # expanded by the waiter's own sh
  nohup sh -c 'i=0; while [ "$i" -lt 600 ]; do mv -f "$1" "$2" 2>/dev/null && exit 0; i=$((i+1)); sleep 1; done; rm -f "$1"' \
    treg-swap "$RUN" "$BIN" >/dev/null 2>&1 &
fi
