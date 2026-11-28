#!/bin/bash
# tools/studio.sh deploy | index | fetch | build      (runs on the studio)
set -euo pipefail
HOST=studioj
APP=/opt/services/neglecteddiseases/app
ENVV="cd $APP && export NDG_DATA=/opt/services/neglecteddiseases/data NDG_PUBLIC=/opt/services/neglecteddiseases/public NDG_BASE=/neglecteddiseases/"
case "${1:-}" in
  deploy)
    ssh $HOST "mkdir -p $APP"
    rsync -a --delete --exclude data --exclude public --exclude .venv --exclude .git --exclude __pycache__ "$(dirname "$0")/../" $HOST:$APP/
    ssh $HOST "cd $APP && { [ -x .venv/bin/python ] || /opt/homebrew/bin/python3 -m venv .venv; } && .venv/bin/pip -q install -r requirements.txt" ;;
  index|fetch|build)
    ssh $HOST "$ENVV && .venv/bin/python -m ndg.mirror $1" ;;
  *) echo "usage: $0 deploy|index|fetch|build"; exit 1 ;;
esac
