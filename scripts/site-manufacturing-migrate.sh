#!/usr/bin/env bash
# Run the manufacturing database migration by hand, in this order:
#   1. confirm the compose project name;
#   2. stop the services that write to the database;
#   3. back up (skipped only with --initial on an empty database);
#   4. run the one-shot "migrate" service (profile migrate).
# Services are not started again; the script prints the command for that.
#
# Usage (variables used by deployment/compose.site-manufacturing.yml must be exported:
# MFG_SITE_CONFIG_DIR, MFG_IMAGE, MFG_BACKUP_IMAGE, optionally MFG_SITE_NETWORK):
#   scripts/site-manufacturing-migrate.sh --project rp1-site-manufacturing \
#       --confirm rp1-site-manufacturing [--compose-file extra.yml]... [--initial]
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
files=(-f "$here/deployment/compose.site-manufacturing.yml")
project="" confirm="" initial=0
while (($#)); do
    case "$1" in
        --project) project=${2:?}; shift 2 ;;
        --confirm) confirm=${2:?}; shift 2 ;;
        --compose-file) files+=(-f "${2:?}"); shift 2 ;;
        --initial) initial=1; shift ;;
        *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
done
[[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo "请用 --project 指定 compose 项目名" >&2; exit 2; }
if [[ -z "$confirm" && -t 0 ]]; then
    read -r -p "将迁移项目 $project 的量产库。请再次输入项目名确认：" confirm
fi
[[ "$confirm" == "$project" ]] || { echo "项目名确认不一致，未做任何操作" >&2; exit 2; }

compose=(docker compose -p "$project" "${files[@]}")
"${compose[@]}" config -q
psql() { "${compose[@]}" exec -T db psql -XqAt -U mfg -d manufacturing -v ON_ERROR_STOP=1 -c "$1"; }

"${compose[@]}" up -d --wait db
current=""
if [[ $(psql "SELECT to_regclass('public.alembic_version') IS NOT NULL") == t ]]; then
    current=$(psql "SELECT version_num FROM alembic_version")
fi
echo "项目：$project  当前数据库版本：${current:-未初始化}"

echo "停止写数据库的服务……"
"${compose[@]}" --profile feishu-events stop mfg-api worker feishu-connector backup-scheduler
# Services of an older compose file that this one no longer defines (the site's former
# "projection" worker) keep running otherwise; "up -d --remove-orphans" removes them later.
docker ps -q --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.service=projection" | xargs -r docker stop >/dev/null
# The backup mounts factory-files/archive and factory-files/software as subpaths.
"${compose[@]}" --profile migrate run --rm --no-deps -T migrate \
    mkdir -p /var/lib/rp1-mfg/archive /var/lib/rp1-mfg/software

if [[ -z "$current" ]]; then
    tables=$(psql "SELECT count(*) FROM pg_tables WHERE schemaname='public'")
    if ((initial == 0)) || [[ "$tables" != 0 ]]; then
        echo "数据库没有迁移记录。只有全新空库才能用 --initial 跳过备份。" >&2
        exit 1
    fi
    echo "全新空库，按 --initial 跳过备份"
else
    echo "备份……"
    backup_id=$("${compose[@]}" --profile ops run --rm -T backup | tail -n 1)
    [[ "$backup_id" =~ ^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$ ]] || { echo "备份没有完成，未执行迁移" >&2; exit 1; }
    echo "备份完成：$backup_id"
fi

echo "迁移……"
"${compose[@]}" --profile migrate run --rm -T migrate
after=$(psql "SELECT version_num FROM alembic_version")
echo "迁移完成：${current:-未初始化} -> $after"
echo "确认无误后启动：docker compose -p $project ${files[*]} up -d --remove-orphans"
