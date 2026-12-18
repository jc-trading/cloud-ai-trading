#!/usr/bin/env bash
# 每日 DB 备份 (DB Backup) — cat_postgres 的 pg_dump 落到宿主 runtime/backups/daily/。
#
# 为什么需要它: 纸上交易的全部历史只在 postgres_data 这个 volume 里; 2026-12 之前
# 只有 runtime/p*/ 下十月的临时 dump。一次坏 migration / volume 丢失 / Docker VM 损坏就全没了。
#
#   ./scripts/db-backup.sh [run]              dump → 校验 TOC → 转正 → 按保留策略清理 (launchd 用这个)
#   ./scripts/db-backup.sh restore-check [f]  把 dump (默认最新) 还原进一次性容器, 对比行数与 live
#   ./scripts/db-backup.sh status             最新 dump、多久之前、大小、共几份
#
# 校验: TOC 含关键表 → 整档读一遍 (截断的 -Fc 档 --list 照样过) → 不小于上一份的 50%, 才转正。
#       比上一份小一半以上 → 第一次 FAIL step=size_drop; 下一次 run 对同一份 prev 仍是如此 → 视为真缩小, 接受。
#       手动解卡: 再跑一次 ./scripts/db-backup.sh, 或把过大的旧 dump 移出 daily/。
# 互斥: run 持有 $BACKUP_DIR/.lock (内存 PID; PID 已死或已不是 db-backup 进程则接管), 同一时刻只有一个 run。
# 保留: 最近 7 天全留; 更早的每个 ISO 周只留最新一份, 留最近 4 个这样的周。
#       只删 daily/cat_*.dump、超过 1 天的 cat_*.dump.partial* 与 .run_to.*, 不碰别处 (尤其 runtime/p*/)。
# 排程: launchd StartCalendarInterval 每天 07:15 Asia/Kuala_Lumpur
#       (= 18:15 ET 冬令时 EST / 19:15 ET 夏令时 EDT): 收盘后 16:25–17:30 ET 那一段跑完之后、
#       20:00 ET overnight collector 之前。
# 告警: host-watchdog.sh 在最新 dump 缺失或超过 36h 时报「DB 备份过期」。
# 覆写 (测试用): CAT_BACKUP_DIR (默认 runtime/backups) · CAT_BACKUP_PG_SERVICE (默认 postgres)

set -uo pipefail
cd "$(dirname "$0")/.."

DC="docker compose"
BACKUP_DIR="${CAT_BACKUP_DIR:-runtime/backups}"
DAILY_DIR="$BACKUP_DIR/daily"
LOG_FILE="$BACKUP_DIR/backup.log"
PG_SERVICE="${CAT_BACKUP_PG_SERVICE:-postgres}"
PG_IMAGE="postgres:16-alpine"
REQUIRED_TABLES="sim_orders sim_fills sim_accounts heartbeats"
CHECK_TABLES="sim_orders sim_fills sim_accounts account_snapshots heartbeats"
KEEP_DAYS=7
KEEP_WEEKS=4
LOCK_DIR="$BACKUP_DIR/.lock"
LOCK_HELD=0
PARTIAL=""
RC_NAME=""
SIG=""

umask 077
mkdir -p "$DAILY_DIR"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG_FILE"; }

# 有界执行: 与 host-watchdog.sh 同一实现 (launchd 的 PATH 没有 GNU timeout)。超时返回 124。
kill_tree() {
  local kids k
  kill -STOP "$1" 2>/dev/null
  kids=$(pgrep -P "$1")
  for k in $kids; do kill_tree "$k"; done
  kill -9 "$1" 2>/dev/null
}

run_to() {
  local secs="$1" pid killer rc flag="$BACKUP_DIR/.run_to.$$"
  shift
  rm -f "$flag"
  "$@" <&0 &
  pid=$!
  ( sleep "$secs"; : > "$flag"; kill_tree "$pid" ) </dev/null >/dev/null 2>&1 &
  killer=$!
  wait "$pid"; rc=$?
  kill -STOP "$killer" 2>/dev/null
  if [[ -e "$flag" ]]; then
    kill -CONT "$killer" 2>/dev/null
    wait "$killer"
    rm -f "$flag"
    return 124
  fi
  kill -9 $(pgrep -P "$killer") "$killer" 2>/dev/null
  # why: 否则 bash 把 killer 的「Killed: 9」作业通知印到调用方 stderr, 混进 pg_dump 的错误输出
  wait "$killer" 2>/dev/null
  return "$rc"
}

# 退出 (含 INT/TERM) 时收尾: 杀掉本进程所有子孙 (run_to 的 killer 与它的 sleep、卡住的 docker CLI),
# 删本 run 的 partial、移除一次性还原容器、释放自己持有的锁。
# 按子孙进程杀而不记 killer PID: run_to 也在 $(...) 子 shell 里跑, 那里的 PID 传不回父 shell。
cleanup() {
  local k
  for k in $(pgrep -P $$); do kill_tree "$k"; done
  rm -f "$BACKUP_DIR/.run_to.$$"
  if [[ -n "$PARTIAL" ]]; then
    rm -f "$PARTIAL"
    [[ -n "$SIG" ]] && log "ABORT signal=$SIG file=${PARTIAL##*/}"
  fi
  [[ -n "$RC_NAME" ]] && run_to 60 docker rm -f "$RC_NAME" >/dev/null 2>&1
  if (( LOCK_HELD )) && [[ "$(cat "$LOCK_DIR/pid" 2>/dev/null)" == "$$" ]]; then
    rm -rf "$LOCK_DIR"
  fi
}
trap 'cleanup 2>/dev/null' EXIT
trap 'SIG=INT; exit 130' INT
trap 'SIG=TERM; exit 143' TERM

# mkdir 是原子的。锁里 PID 已死、或 PID 被别的程序复用 (command 不含 db-backup) → 先 mv 改名
# (只有一个进程能改名成功) 再重试一次; PID 读不到且锁不到 1 分钟 → 视为对方刚建锁、还没写 PID, 按占用处理。
acquire_lock() {
  local owner try
  for try in 1 2; do
    if mkdir "$LOCK_DIR" 2>/dev/null; then
      echo $$ > "$LOCK_DIR/pid"
      LOCK_HELD=1
      return 0
    fi
    if [[ ! -d "$LOCK_DIR" ]]; then
      log "FAIL step=lock rc=1 dir=$BACKUP_DIR" 2>/dev/null
      echo "db-backup: FAIL step=lock — cannot create $LOCK_DIR (is $BACKUP_DIR writable?)" >&2
      exit 1
    fi
    owner=$(cat "$LOCK_DIR/pid" 2>/dev/null)
    if [[ "$owner" =~ ^[0-9]+$ ]] && kill -0 "$owner" 2>/dev/null \
       && [[ "$(ps -p "$owner" -o command= 2>/dev/null)" == *db-backup* ]]; then
      break
    fi
    if [[ -z "$owner" && -z "$(find "$LOCK_DIR" -maxdepth 0 -mmin +1 2>/dev/null)" ]]; then
      break
    fi
    if mv "$LOCK_DIR" "$LOCK_DIR.stale.$$" 2>/dev/null; then
      rm -rf "$LOCK_DIR.stale.$$"
      log "TAKEOVER stale lock pid=${owner:-none}"
    fi
  done
  log "SKIP locked pid=${owner:-unknown}"
  echo "db-backup: SKIP — another run holds $LOCK_DIR (pid ${owner:-unknown})" >&2
  exit 1
}

newest_dump() {
  local f n=""
  for f in "$DAILY_DIR"/cat_*.dump; do
    [[ -f "$f" ]] && n=$f
  done
  echo "$n"
}

file_size() { wc -c < "$1" | tr -d ' '; }

# 保留策略。时间取自文件名 (cat_YYYYMMDDTHHMMZ.dump), 不取 mtime —— 拷贝/touch 过的文件不会被误删。
# 名字降序遍历: 7 天内全留; 更早的, 每遇到一个新 ISO 周留第一份 (= 该周最新), 留满 KEEP_WEEKS 周为止。
prune() {
  local cutoff f base epoch week last_week="" weeks=0
  kept=0 deleted=0
  cutoff=$(( $(date -u +%s) - KEEP_DAYS * 86400 ))
  while IFS= read -r f; do
    base=${f##*/}
    [[ -f "$f" && "$base" =~ ^cat_([0-9]{8})T([0-9]{4})Z\.dump$ ]] || continue
    epoch=$(date -u -j -f '%Y%m%d%H%M%S' "${BASH_REMATCH[1]}${BASH_REMATCH[2]}00" +%s 2>/dev/null) || continue
    if (( epoch >= cutoff )); then
      kept=$((kept + 1)); continue
    fi
    week=$(date -u -r "$epoch" +%G-W%V)
    if [[ "$week" != "$last_week" ]]; then
      last_week=$week
      weeks=$((weeks + 1))
      if (( weeks <= KEEP_WEEKS )); then
        kept=$((kept + 1)); continue
      fi
    fi
    rm -f "$f" && deleted=$((deleted + 1))
  done < <(printf '%s\n' "$DAILY_DIR"/cat_*.dump | sort -r)
  while IFS= read -r f; do
    rm -f "$f" && deleted=$((deleted + 1))
  done < <(find "$DAILY_DIR" -maxdepth 1 -type f -name 'cat_*.dump.partial*' -mmin +1440)
  find "$BACKUP_DIR" -maxdepth 1 -type f -name '.run_to.*' -mmin +1440 -exec rm -f {} + 2>/dev/null
}

# 上一条结果行 (OK / FAIL; SKIP、TAKEOVER、ABORT 不算) 是否为针对同一 prev 的 size_drop。
last_result_is_size_drop_for() {
  local last
  last=$(grep -E '^[^ ]+ (OK|FAIL) ' "$LOG_FILE" 2>/dev/null | tail -1)
  [[ "$last" == *" FAIL "*" step=size_drop "*" prev=$1 "* ]]
}

cmd_run() {
  local stamp final toc rc t size prev prev_size accepted=""
  acquire_lock
  stamp=$(date -u +%Y%m%dT%H%MZ)
  final="$DAILY_DIR/cat_${stamp}.dump"
  PARTIAL="$final.partial.$$"

  fail() {
    log "FAIL file=${final##*/} step=$1 rc=$2${3:+ $3}"
    echo "db-backup: FAIL step=$1 rc=$2${3:+ $3}" >&2
    exit 1
  }

  # why --lock-wait-timeout: 被 migration 的 ACCESS EXCLUSIVE 锁挡住时在容器内自己放弃, 不靠宿主侧 kill
  run_to 1800 $DC exec -T "$PG_SERVICE" sh -c \
    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --lock-wait-timeout=300s' > "$PARTIAL"
  rc=$?
  (( rc == 0 )) || fail pg_dump "$rc"
  [[ -s "$PARTIAL" ]] || fail empty 0

  toc=$(run_to 300 $DC exec -T "$PG_SERVICE" pg_restore --list < "$PARTIAL")
  rc=$?
  (( rc == 0 )) || fail pg_restore_list "$rc"
  for t in $REQUIRED_TABLES; do
    grep -Eq "TABLE DATA [^ ]+ $t " <<< "$toc" || fail "toc_missing_$t" 0
  done

  run_to 300 $DC exec -T "$PG_SERVICE" pg_restore -f /dev/null < "$PARTIAL"
  rc=$?
  (( rc == 0 )) || fail full_read "$rc"

  size=$(file_size "$PARTIAL")
  prev=$(newest_dump)
  if [[ -n "$prev" ]]; then
    prev_size=$(file_size "$prev")
    if (( size * 2 < prev_size )); then
      last_result_is_size_drop_for "${prev##*/}" \
        || fail size_drop 0 "size=$size prev=${prev##*/} prev_size=$prev_size"
      accepted="accepted_size_drop prev=${prev##*/} prev_size=$prev_size"
    fi
  fi

  chmod 600 "$PARTIAL"
  mv "$PARTIAL" "$final" || fail mv $?
  PARTIAL=
  prune
  log "OK file=${final##*/} size=$size kept=$kept deleted=$deleted${accepted:+ $accepted}"
  echo "db-backup: OK ${final} (${size} bytes, kept=$kept deleted=$deleted)${accepted:+ $accepted}"
}

cmd_restore_check() {
  local file="${1:-$(newest_dump)}" name="cat_restore_check_$$" i rc t restored live r l failed=0 q=""
  [[ -n "$file" && -s "$file" ]] || { echo "restore-check: no dump file (${file:-none})" >&2; exit 1; }
  for t in $CHECK_TABLES; do
    q="${q:+$q union all }select '$t', count(*) from $t"
  done

  # why: 只起一次性容器 (--network none, tmpfs, --rm); 永远不对 cat_postgres / cat_postgres_test 写入
  RC_NAME=$name
  run_to 60 docker run --rm -d --pull never --name "$name" --network none \
    --tmpfs /var/lib/postgresql/data -e POSTGRES_HOST_AUTH_METHOD=trust "$PG_IMAGE" >/dev/null
  rc=$?
  (( rc == 0 )) || { echo "restore-check: docker run failed rc=$rc" >&2; exit 1; }

  # TCP 探测: entrypoint 的初始化阶段 server 只开 socket, socket 探测会过早报 ready (同 compose postgres-test)
  for i in $(seq 1 60); do
    run_to 10 docker exec "$name" pg_isready -h 127.0.0.1 -U postgres -q && break
    (( i == 60 )) && { echo "restore-check: ephemeral postgres not ready after 60s" >&2; exit 1; }
    sleep 1
  done

  echo "restore-check: restoring ${file##*/} ($(file_size "$file") bytes) into $name"
  run_to 1800 docker exec -i "$name" pg_restore -U postgres -d postgres --no-owner --no-privileges < "$file"
  rc=$?
  (( rc == 0 )) || { echo "restore-check: pg_restore failed rc=$rc" >&2; exit 1; }

  restored=$(run_to 300 docker exec -i "$name" psql -U postgres -d postgres -X -A -t -F '|' -v ON_ERROR_STOP=1 <<< "$q;")
  rc=$?
  (( rc == 0 )) || { echo "restore-check: count on restored copy failed rc=$rc" >&2; exit 1; }
  live=$(run_to 300 $DC exec -T "$PG_SERVICE" sh -c \
    'PGOPTIONS="-c default_transaction_read_only=on" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -X -A -t -F "|" -v ON_ERROR_STOP=1' \
    <<< "$q;")
  rc=$?
  (( rc == 0 )) || { echo "restore-check: count on live failed rc=$rc" >&2; exit 1; }

  printf '%-20s %12s %12s\n' table restored live
  for t in $CHECK_TABLES; do
    r=$(grep "^$t|" <<< "$restored" | cut -d'|' -f2)
    l=$(grep "^$t|" <<< "$live" | cut -d'|' -f2)
    printf '%-20s %12s %12s\n' "$t" "${r:-?}" "${l:-?}"
    if [[ ! "$r" =~ ^[0-9]+$ ]] || { (( r == 0 )) && [[ "$l" =~ ^[0-9]+$ ]] && (( l > 0 )); }; then
      failed=1
    fi
  done
  if (( failed )); then
    echo "restore-check: FAIL — a restored table is empty or unreadable while live has rows" >&2
    exit 1
  fi
  echo "restore-check: OK"
}

cmd_status() {
  local newest f n=0 m age_s
  newest=$(newest_dump)
  for f in "$DAILY_DIR"/cat_*.dump; do
    [[ -f "$f" ]] && n=$((n + 1))
  done
  if [[ -z "$newest" ]]; then
    echo "no dumps in $DAILY_DIR"
    exit 1
  fi
  m=$(stat -f %m "$newest" 2>/dev/null)
  [[ "$m" =~ ^[0-9]+$ ]] || { echo "cannot read mtime of ${newest##*/}" >&2; exit 1; }
  age_s=$(( $(date +%s) - m ))
  echo "newest: ${newest##*/}"
  echo "age:    $(( age_s / 3600 )) h ($age_s s)"
  echo "size:   $(file_size "$newest") bytes"
  echo "count:  $n"
  (( age_s < -300 )) && { echo "mtime is in the future" >&2; exit 1; }
  return 0
}

case "${1:-run}" in
  run)           cmd_run ;;
  restore-check) cmd_restore_check "${2:-}" ;;
  status)        cmd_status ;;
  *) echo "usage: $0 [run|restore-check [file]|status]" >&2; exit 2 ;;
esac
