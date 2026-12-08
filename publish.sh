#!/usr/bin/env bash
# Publish this folder to GitHub as a new repository, with you as its only author.
#   ./publish.sh                 public repository github.com/mdbabumiamssm/once
#   ./publish.sh my-name         another repository name
#   ./publish.sh --private       private instead of public
# It commits as the name and email of your own git settings, asks before anything leaves this computer,
# and refuses to publish a key, the label database or the log.
set -euo pipefail
cd "$(dirname "$0")"
OWNER="${GITHUB_OWNER:-mdbabumiamssm}"; REPO="once"; VIS="--public"
for a in "$@"; do case "$a" in --private) VIS="--private" ;; --public) VIS="--public" ;; *) REPO="$a" ;; esac; done
command -v git >/dev/null 2>&1 || { echo "git is not installed.  Ubuntu / Debian: sudo apt install git"; exit 1; }

NAME="$(git config --global user.name 2>/dev/null || true)"
EMAIL="$(git config --global user.email 2>/dev/null || true)"
NAME="${NAME:-Md Babu Mia}"
EMAIL="${EMAIL:-$OWNER@users.noreply.github.com}"

if [ ! -d .git ]; then
  git init -q -b main 2>/dev/null || { git init -q; git checkout -q -b main; }
fi
git config user.name "$NAME"
git config user.email "$EMAIL"
chmod +x run.sh publish.sh 2>/dev/null || true
git add -A
git update-index --chmod=+x run.sh publish.sh       # so ./run.sh works straight after a clone

# Nothing secret or local may be published.
if git ls-files | grep -qE '(^|/)\.env$|(^|/)\.signing_key$|(^|/)once\.db|(^|/)audit\.jsonl$|(^|/)\.venv/'; then
  echo "STOP: a key, the label database, the log or .venv is about to be published:"
  git ls-files | grep -E '(^|/)\.env$|(^|/)\.signing_key$|(^|/)once\.db|(^|/)audit\.jsonl$|(^|/)\.venv/' | head
  echo "Nothing was published. Check .gitignore."; exit 1
fi
if git grep --cached -qIE 'sk-ant-[A-Za-z0-9_-]{24,}' -- . 2>/dev/null; then
  echo "STOP: something that looks like an API key is in these files:"
  git grep --cached -lIE 'sk-ant-[A-Za-z0-9_-]{24,}' -- .
  echo "Nothing was published. Remove the key (and revoke it) first."; exit 1
fi

FILES="$(git ls-files | wc -l | tr -d ' ')"
echo "About to publish $FILES files"
echo "  to      https://github.com/$OWNER/$REPO  (${VIS#--})"
echo "  author  $NAME <$EMAIL>"
if [ "${ONCE_PUBLISH_YES:-}" != "1" ]; then
  printf "Go ahead? [y/N] "; read -r answer
  case "$answer" in y|Y|yes|YES) ;; *) echo "Stopped. Nothing was published."; exit 0 ;; esac
fi

if ! git diff --cached --quiet || ! git rev-parse -q --verify HEAD >/dev/null 2>&1; then
  git commit -q -m "once: prescription labels a pharmacist can trust without reading the language"
fi
echo "Authors in this repository: $(git log --format='%an <%ae>' | sort -u | paste -sd ';' -)"

URL="${ONCE_REMOTE_URL:-https://github.com/$OWNER/$REPO.git}"
git remote remove origin 2>/dev/null || true
if [ -z "${ONCE_REMOTE_URL:-}" ] && command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1 && ! gh repo view "$OWNER/$REPO" >/dev/null 2>&1; then
  gh repo create "$OWNER/$REPO" "$VIS" --source=. --remote=origin --push \
    --description "Prescription labels in the patient's language. Nothing prints until a blind second reader recovers the exact dose and plain code agrees."
else
  if [ -z "${ONCE_REMOTE_URL:-}" ] && ! git ls-remote "$URL" >/dev/null 2>&1; then
    echo
    echo "The repository does not exist yet (or this computer is not signed in to GitHub)."
    echo "  1. Open https://github.com/new   name: $REPO   visibility: ${VIS#--}   do NOT add a README, .gitignore or license"
    echo "  2. Press Enter here when it is created."
    read -r _
  fi
  git remote add origin "$URL"
  git push -u origin main
fi
echo
echo "Published: https://github.com/$OWNER/$REPO"
echo "Anyone can now run it with:  git clone https://github.com/$OWNER/$REPO.git && cd $REPO && ./run.sh"
