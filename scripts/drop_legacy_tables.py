"""Drop the four dead tables left over from earlier versions of this project.

    python scripts/drop_legacy_tables.py          # 只打印，不动手
    python scripts/drop_legacy_tables.py --yes    # 真的 DROP

`schema.sql` 定义 17 张表（含重新启用的 learn_cloze），但库里有 21 张：多出来的
是 checkins / study_tasks / subjects / word_scene——早期"打卡 / 任务 / 学科 /
词场景"那版设计的残留，业务已完全不用。

注意 learn_cloze 曾是死表，现已被「五轮学完后的例句填空」重新启用，绝不能删。
Dropping the four leftovers只让 `GET /api/health` 的 tables 计数回到 17。
这不是自动迁移的一部分：删表不可逆，必须人工确认，所以默认 dry-run。
"""

import sys

sys.path.insert(0, "backend")

from db import connect, execute, query  # noqa: E402

LEGACY = ("checkins", "study_tasks", "subjects", "word_scene")


def main() -> int:
    confirm = "--yes" in sys.argv
    conn = connect()
    try:
        alive = {list(r.values())[0] for r in query(conn, "SHOW TABLES")}
        print(f"current tables: {len(alive)}")
        for table in LEGACY:
            if table not in alive:
                print(f"  - {table:14s} already gone")
                continue
            rows = query(conn, f"SELECT COUNT(*) AS c FROM `{table}`")[0]["c"]
            if confirm:
                execute(conn, f"DROP TABLE `{table}`")
                print(f"  x {table:14s} dropped ({rows} rows)")
            else:
                print(f"  ? {table:14s} still present, {rows} rows "
                      f"(would drop; add --yes)")
        if confirm:
            conn.commit()
        left = {list(r.values())[0] for r in query(conn, "SHOW TABLES")}
        print(f"tables now: {len(left)}")
    finally:
        conn.close()
    if not confirm:
        print("\nNothing changed. Re-run with --yes to drop the tables above.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
