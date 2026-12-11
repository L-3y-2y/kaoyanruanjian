"""One-off maintenance: spread reading-comprehension answers across A/B/C/D.

Earlier generator versions wrote most correct options into A. This reshuffles
ONLY objective questions that nobody has answered yet, so saved papers keep
their original option letters. Generation is already fixed in content.py; this
script repairs rows produced before that fix.

Usage:
    python scripts/rebalance_questions.py            # dry run
    python scripts/rebalance_questions.py --yes      # apply
"""

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from content import rebalance_options  # noqa: E402
from db import execute, query, transaction  # noqa: E402


def main(apply):
    changed = 0
    with transaction() as conn:
        rows = query(
            conn,
            """SELECT q.id, q.article_id, q.user_id, q.options, q.correct_option
               FROM `question` q
               WHERE q.correct_option IS NOT NULL AND q.options IS NOT NULL
                 AND NOT EXISTS (
                   SELECT 1 FROM `answer_log` a
                   WHERE a.question_id=q.id AND a.kind='exam')""",
        )
        groups = defaultdict(list)
        for row in rows:
            groups[(row["article_id"], row["user_id"])].append(row)

        for (aid, uid), group in groups.items():
            items = []
            for row in group:
                try:
                    opts = json.loads(row["options"])
                except (TypeError, ValueError):
                    continue
                items.append({"id": row["id"], "options": opts,
                              "correct_option": row["correct_option"]})
            rebalance_options(items, seed=int(aid or 0) + int(uid or 0))
            for item in items:
                old = next(r for r in group if r["id"] == item["id"])
                if (item["correct_option"] == old["correct_option"]
                        and item["options"] == json.loads(old["options"])):
                    continue
                changed += 1
                if apply:
                    execute(
                        conn,
                        "UPDATE `question` SET options=%s, correct_option=%s WHERE id=%s",
                        (json.dumps(item["options"], ensure_ascii=False),
                         item["correct_option"], item["id"]),
                    )
    print(f"{'APPLIED' if apply else 'DRY RUN'}: {changed} unanswered questions "
          f"across {len(groups)} papers rebalanced; answered ones untouched.")


if __name__ == "__main__":
    main("--yes" in sys.argv)
