#!/bin/bash
# One-time move of the Odoo database to another PostgreSQL (Supabase), then run on it.
# Sourced by entrypoint-alw.sh. Needs TARGET_DB_PASSWORD; never prints secrets.
# Safe: the old database is only read. The switch happens only after the copy is verified.
: "${TARGET_DB_NAME:=alwabrn}" "${TARGET_DB_USER:=alwabrn}" "${TARGET_DB_PORT:=5432}" "${TARGET_DB_SSLMODE:=require}"
: "${TARGET_DB_HOSTS:=aws-0-eu-central-1.pooler.supabase.com aws-1-eu-central-1.pooler.supabase.com}"
export TARGET_DB_NAME TARGET_DB_USER TARGET_DB_PORT TARGET_DB_SSLMODE TARGET_DB_HOSTS TARGET_DB_PASSWORD
export TARGET_DB_REF="${TARGET_DB_REF:-}" DB_HOST DB_PORT DB_USER DB_PASSWORD DB_NAME DB_SSLMODE="${DB_SSLMODE:-}"

pick=$(python3 - <<'PY'
import os, psycopg2
ref = os.environ.get("TARGET_DB_REF", "")
for host in os.environ["TARGET_DB_HOSTS"].split():
    user = os.environ["TARGET_DB_USER"]
    if "pooler.supabase.com" in host and ref:
        user = "%s.%s" % (user, ref)
    try:
        c = psycopg2.connect(host=host, port=os.environ["TARGET_DB_PORT"], user=user,
                             password=os.environ["TARGET_DB_PASSWORD"], dbname=os.environ["TARGET_DB_NAME"],
                             sslmode=os.environ["TARGET_DB_SSLMODE"], connect_timeout=10)
        cur = c.cursor()
        cur.execute("select to_regclass('public.ir_config_parameter') is not null")
        has_tables = cur.fetchone()[0]
        migrated = False
        if has_tables:
            cur.execute("select value from ir_config_parameter where key='alwabrn.migrated_from'")
            migrated = bool(cur.fetchone())
        print("%s %s %s" % (host, user, "migrated" if migrated else ("partial" if has_tables else "empty")))
        break
    except Exception as e:
        import sys
        print("TARGET_DB_TRY %s failed: %s" % (host, type(e).__name__), file=sys.stderr)
PY
)
if [ -z "$pick" ]; then
    echo "TARGET_DB_UNREACHABLE: staying on the current database"
    return 0 2>/dev/null || exit 0
fi
read -r T_HOST T_USER T_STATE <<<"$pick"
echo "TARGET_DB_REACHABLE host=$T_HOST state=$T_STATE"

if [ "$T_STATE" != "migrated" ]; then
    echo "MIGRATION_START from current database to $T_HOST"
    export PGSSLMODE="${DB_SSLMODE:-prefer}"
    if ! PGPASSWORD="$DB_PASSWORD" pg_dump -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" \
            --no-owner --no-acl --format=custom -f /tmp/alw.dump; then
        echo "MIGRATION_FAILED: could not read the current database; staying on it"
        rm -f /tmp/alw.dump; return 0 2>/dev/null || exit 0
    fi
    echo "MIGRATION_DUMP_OK size=$(du -h /tmp/alw.dump | cut -f1)"
    export PGSSLMODE="$TARGET_DB_SSLMODE"
    # a previous interrupted attempt leaves tables without the marker: start clean
    PGPASSWORD="$TARGET_DB_PASSWORD" psql -h "$T_HOST" -p "$TARGET_DB_PORT" -U "$T_USER" -d "$TARGET_DB_NAME" -q \
        -c "drop schema if exists public cascade; create schema public;" >/dev/null
    PGPASSWORD="$TARGET_DB_PASSWORD" pg_restore -h "$T_HOST" -p "$TARGET_DB_PORT" -U "$T_USER" -d "$TARGET_DB_NAME" \
        --no-owner --no-acl --no-comments /tmp/alw.dump 2>/tmp/alw.restore.log || true
    echo "MIGRATION_RESTORE_DONE warnings=$(grep -c 'error' /tmp/alw.restore.log || true)"
    grep -i 'error' /tmp/alw.restore.log | head -5 || true
    rm -f /tmp/alw.dump
    ok=$(T_HOST="$T_HOST" T_USER="$T_USER" python3 - <<'PY'
import os, psycopg2
tables = ["res_users", "product_template", "alwabrn_transaction", "alwabrn_work_order",
          "alwabrn_issue_book_page", "stock_quant", "stock_move", "alwabrn_issue_book_line"]
def counts(**kw):
    c = psycopg2.connect(connect_timeout=15, **kw); cur = c.cursor(); out = {}
    for t in tables:
        cur.execute("select to_regclass(%s)", ("public." + t,))
        if cur.fetchone()[0]:
            cur.execute('select count(*) from "%s"' % t); out[t] = cur.fetchone()[0]
    return c, out
_, src = counts(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"], user=os.environ["DB_USER"],
                password=os.environ["DB_PASSWORD"], dbname=os.environ["DB_NAME"],
                sslmode=os.environ.get("DB_SSLMODE") or "prefer")
tc, dst = counts(host=os.environ["T_HOST"], port=os.environ["TARGET_DB_PORT"], user=os.environ["T_USER"],
                 password=os.environ["TARGET_DB_PASSWORD"], dbname=os.environ["TARGET_DB_NAME"], sslmode=os.environ["TARGET_DB_SSLMODE"])
import sys
print("MIGRATION_COUNTS source=%s target=%s" % (src, dst), file=sys.stderr)
if src and src == dst:
    cur = tc.cursor()
    cur.execute("insert into ir_config_parameter (key, value, create_date, write_date) values "
                "('alwabrn.migrated_from', %s, now(), now()) on conflict (key) do update set value = excluded.value",
                (os.environ["DB_HOST"],))
    tc.commit()
    print("yes")
PY
)
    if [ "$ok" != "yes" ]; then
        echo "MIGRATION_FAILED: row counts differ; staying on the current database"
        return 0 2>/dev/null || exit 0
    fi
    echo "MIGRATION_OK"
fi

# from here on Odoo runs on the new database
export DB_HOST="$T_HOST" DB_PORT="$TARGET_DB_PORT" DB_USER="$T_USER" DB_PASSWORD="$TARGET_DB_PASSWORD" \
       DB_NAME="$TARGET_DB_NAME" DB_SSLMODE="$TARGET_DB_SSLMODE"
echo "USING_DATABASE host=$DB_HOST name=$DB_NAME"
