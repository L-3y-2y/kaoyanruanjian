"""学习状态机：五轮学习 + 艾宾浩斯复习的纯数据库操作。

从 main.py 抽出来，供 routers/core.py、routers/study.py、routers/articles.py
共用。这里只有「给定的连接上做什么」，不创建 app、不注册路由。

Rules that must never be broken (see docs/design-decisions.md):
  - Progress lives ONLY in MySQL. The frontend never keeps a cursor or index.
  - The next item is found by querying pending rows ordered by cycle_no -> round -> id.
  - Progress update and answer_log insertion share ONE transaction.
  - Every user-data endpoint resolves its identity from the session cookie,
    never from anything the browser sends as a user id.
"""

import re

from fastapi import HTTPException

from db import execute, one, query

REVIEW_INTERVALS = (1, 2, 4, 7, 15, 30)


def norm(value):
    """Case / whitespace normalisation for spelling answers."""
    return re.sub(r"\s+", " ", (value or "").strip()).lower()


def book_row(conn, book_id):
    """Current book row, with a safe fallback for stale/deleted ids."""
    row = one(conn, "SELECT * FROM `book` WHERE id=%s AND enabled=1", (book_id,))
    return row or one(conn, "SELECT * FROM `book` WHERE id=1")


def book_pattern(book):
    """Space-padded LIKE pattern so `ky` never matches inside another tag."""
    return "% " + (book or {}).get("tag_filter", "ky") + " %"


def pool_size(conn, uid, book):
    """Unstudied words inside the CURRENT book only (progress is per-book)."""
    return one(
        conn,
        """SELECT COUNT(*) AS c FROM `word` w
           WHERE CONCAT(' ', IFNULL(w.tag,''), ' ') LIKE %s
             AND NOT EXISTS (
               SELECT 1 FROM `progress` p
               WHERE p.user_id=%s AND p.book_id=%s AND p.word_id=w.id
             )""",
        (book_pattern(book), uid, book["id"]),
    )["c"]


def log_generated_sentences(conn, book_id, items, source):
    """Register freshly generated sentences in the shared `word_example` log.

    Every fill-in path (R5 context cloze, the daily-article quiz, the legacy
    learn cloze) must write here. `word_example` is the single "already used"
    registry that every `avoid` list is built from. R5 used to write only
    `learn_cloze`, so the article quiz - which reads `word_example` - could
    regenerate the exact sentence the learner had just filled in. Centralising
    the write keeps generation and use consistent across features.

    seq is allocated as MAX(seq)+1 under UNIQUE(word_id,book_id,seq). INSERT
    IGNORE turns a concurrent collision into a no-op; retrying with a fresh
    MAX means a racing generator cannot silently drop a sentence from the log.
    The whole thing is best-effort: a failed log never blocks the answer flow.
    """
    for it in items:
        raw = (it.get("raw") or it.get("sentence") or "").strip()
        if not raw:
            continue
        word_id = it["word_id"]
        for attempt in range(6):
            nxt = one(
                conn,
                """SELECT IFNULL(MAX(seq),0)+1 AS n FROM `word_example`
                   WHERE word_id=%s AND book_id=%s""",
                (word_id, book_id),
            )["n"]
            affected = execute(
                conn,
                """INSERT IGNORE INTO `word_example`
                   (word_id,book_id,seq,sentence,translation,source)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (word_id, book_id, nxt, raw, it.get("translation") or "", source),
            )
            if affected:
                break
            # A concurrent insert took this seq; re-read and try the next one.


def log_answer(conn, uid, p, action, value=None, correct=None, assessment=None):
    execute(
        conn,
        """INSERT INTO `answer_log`
           (user_id, book_id, word_id, daily_plan_id, progress_id, round, kind,
            action, user_answer, correct, self_assessment)
           VALUES (%s,%s,%s,%s,%s,%s,'word',%s,%s,%s,%s)""",
        (uid, p["book_id"], p["word_id"], p["daily_plan_id"], p["id"], p["round"],
         action, value, correct, assessment),
    )


def mark_done(conn, progress_id):
    # The WHERE ... status='pending' clause is the atomic duplicate-submit
    # guard: only the request that actually flips pending->done may write a
    # completion log. Callers MUST check the returned rowcount.
    return execute(
        conn,
        "UPDATE `progress` SET status='done' WHERE id=%s AND status='pending'",
        (progress_id,),
    )


def require_mark_done(conn, progress_id):
    """Flip pending->done atomically; 0 rows means a concurrent request won."""
    if mark_done(conn, progress_id) == 0:
        raise HTTPException(status_code=409, detail="这题已提交，请勿重复作答")


def review_fail(conn, p):
    """A review sub-step failed: reset the word to day-1 and restart Ebbinghaus."""
    execute(
        conn,
        """UPDATE `progress`
           SET review_round=0, review_stage=0, wrong_count=wrong_count+1,
               next_due_at=DATE_ADD(CURDATE(), INTERVAL %s DAY),
               last_review_at=NOW()
           WHERE id=%s""",
        (REVIEW_INTERVALS[0], p["id"]),
    )


def review_pass(conn, p):
    """A full 3-sub-step review passed: advance to the next Ebbinghaus interval,
    or mark mastered once every interval has been walked."""
    new_stage = int(p["review_stage"] or 0) + 1
    if new_stage >= len(REVIEW_INTERVALS):
        execute(
            conn,
            """UPDATE `progress`
               SET stage='mastered', review_round=0, review_stage=%s,
                   cloze_wrong=0, next_due_at=NULL, last_review_at=NOW()
               WHERE id=%s""",
            (new_stage, p["id"]),
        )
        # Mirror the mastered flag onto every round row of this word.
        execute(
            conn,
            """UPDATE `progress` SET stage='mastered', cloze_wrong=0
               WHERE user_id=%s AND book_id=%s AND word_id=%s""",
            (p["user_id"], p["book_id"], p["word_id"]),
        )
    else:
        execute(
            conn,
            """UPDATE `progress`
               SET review_round=0, review_stage=%s, cloze_wrong=0,
                   next_due_at=DATE_ADD(CURDATE(), INTERVAL %s DAY),
                   last_review_at=NOW()
               WHERE id=%s""",
            (new_stage, REVIEW_INTERVALS[new_stage], p["id"]),
        )


def plan_totals(conn, uid, plan_id, min_round, max_round):
    row = one(
        conn,
        """SELECT SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                  COUNT(*) AS total
           FROM `progress`
           WHERE user_id=%s AND daily_plan_id=%s AND round BETWEEN %s AND %s""",
        (uid, plan_id, min_round, max_round),
    )
    return {"done": int(row["done"] or 0), "total": int(row["total"] or 0)}


def _han_chars(text):
    """Chinese characters only, used to gauge 义近 (meaning overlap)."""
    return {ch for ch in (text or "") if "\u4e00" <= ch <= "\u9fff"}


def _confusability(target_word, target_tr, cand_word, cand_tr):
    """How easily a learner would mix up two words: 形近 or 义近.

    形近 = English spellings look alike (adapt/adopt/adept); 义近 = the Chinese
    glosses share characters (采用/采纳). Both are cheap and need no similarity
    index: SequenceMatcher on short strings plus a Jaccard on Chinese chars.
    A high score makes a good R1 distractor because a half-remembered word is
    exactly when a self-report ("I know it") is unreliable.
    """
    from difflib import SequenceMatcher
    spell = SequenceMatcher(None, (target_word or "").lower(),
                            (cand_word or "").lower()).ratio()
    a, b = _han_chars(target_tr), _han_chars(cand_tr)
    meaning = len(a & b) / len(a | b) if (a and b) else 0.0
    return max(spell, meaning)


def _choice_options(conn, book, word_id, word, translation, n=4):
    """R1 objective check: correct meaning + confusable distractors.

    Distractors come from other words in the current book, never the current
    word. They are ranked by 形近/义近 confusability (see `_confusability`) so
    adapt/adopt/adept land together instead of an arbitrary word from page one.

    Three small targeted reads build the candidate pool instead of scanning the
    first N ids: (1) shared Chinese characters in the gloss (义近), (2) words
    near the same length as a proxy for look-alikes, (3) a plain same-book
    fallback. Each is capped and combined, so the query stays cheap on a 7k-word
    book. GROUP BY avoids the MySQL 3065 DISTINCT+ORDER BY trap; ordering is
    deterministic (score desc, then gloss) so a refresh never reshuffles the
    options. The correct answer is NOT marked server-side.
    """
    import random
    right = (translation or "").strip()
    target = (word or "").strip().lower()
    han = sorted(_han_chars(right))[:6]
    lo, hi = max(1, len(target) - 2), len(target) + 2
    base = """SELECT w.word AS word, w.translation AS translation FROM `word` w
              WHERE CONCAT(' ', IFNULL(w.tag,''), ' ') LIKE %s
                AND w.id<>%s AND w.translation IS NOT NULL
                AND TRIM(w.translation)<>'' AND TRIM(w.translation)<>%s {extra}
              GROUP BY w.word, w.translation ORDER BY MIN(w.id) LIMIT {lim}"""
    rows = []
    # 1) 义近: glosses sharing a Chinese character. One query per char, capped.
    for ch in han:
        rows += query(conn, base.format(
            extra="AND w.translation LIKE %s", lim=40),
            (book_pattern(book), word_id, right, f"%{ch}%"))
    # 2) 形近 proxy: words of similar length (spelling rank decides the winner).
    rows += query(conn, base.format(
        extra="AND CHAR_LENGTH(w.word) BETWEEN %s AND %s", lim=160),
        (book_pattern(book), word_id, right, lo, hi))
    # 3) fallback so options are always full even for an isolated word.
    rows += query(conn, base.format(extra="", lim=40),
                  (book_pattern(book), word_id, right))

    seen = {norm(right)} if right else set()
    ranked = []
    for r in rows:
        text = (r["translation"] or "").strip()
        key = norm(text)
        if not key or key in seen:
            continue
        seen.add(key)
        ranked.append((_confusability(word, right, r["word"], text), text))
    ranked.sort(key=lambda t: (-t[0], t[1]))
    opts = [text for _, text in ranked[:max(0, n - 1)]]
    if right:
        opts.append(right)
    random.Random(word_id).shuffle(opts)
    return [{"text": o} for o in opts]


def item_payload(row, plan, counts, kind):
    payload = {
        "kind": kind,
        "progress_id": row["id"],
        "round": row["round"],
        "cycle_no": row["cycle_no"],
        "cycle_count": plan["cycle_count"],
        "cycle_size": row["cycle_size"],
        "done": counts["done"],
        "total": counts["total"],
        "plan_id": plan["id"],
    }
    if kind == "r1":
        payload.update(word=row["word"], phonetic=row["phonetic"],
                       translation=row["translation"], pos=row["pos"],
                       speak_text=row["word"])
    elif kind == "r2":
        payload.update(speak_text=row["word"], phonetic=row["phonetic"])
    elif kind == "r3":
        payload.update(translation=row["translation"], pos=row["pos"],
                       speak_text=row["word"])
    elif kind == "r4":
        payload.update(word=row["word"], phonetic=row["phonetic"])
    elif kind == "r5":
        payload.update(translation=row["translation"], pos=row["pos"])
    return payload


def review_item_payload(row):
    """One due word for the Ebbinghaus review queue.

    sub_step drives the UI: 1 = 认不认识, 2 = 听音默写, 3 = 汉译英默写.
    review_round records how many sub-steps this word has already cleared
    (0 = none yet, 1 = 认识 done, 2 = 听写 done).
    """
    return {
        "kind": "review",
        "progress_id": row["id"],
        "sub_step": int(row["review_round"] or 0) + 1,
        "review_stage": int(row["review_stage"] or 0),
        "word": row["word"],
        "phonetic": row["phonetic"],
        "translation": row["translation"],
        "pos": row["pos"],
        "speak_text": row["word"],
        # Set by a wrong answer in the article cloze quiz; this word is pulled
        # to the front of the queue (see REVIEW_ITEM_SQL).
        "weak": bool(row.get("cloze_wrong")),
    }


NEXT_ITEM_SQL = """
SELECT p.id, p.word_id, p.round, p.cycle_no, w.word, w.phonetic, w.translation, w.pos,
       (SELECT COUNT(*) FROM `progress` g
         WHERE g.daily_plan_id=p.daily_plan_id AND g.cycle_no=p.cycle_no
           AND g.round=1) AS cycle_size
FROM `progress` p
JOIN `word` w ON w.id=p.word_id
WHERE p.user_id=%s AND p.book_id=%s AND p.daily_plan_id=%s
  AND p.round BETWEEN %s AND %s AND p.status='pending'
ORDER BY p.cycle_no ASC, p.round ASC, p.id ASC
LIMIT 1
"""

# One due word across ALL date batches (Ebbinghaus review is word-level, not
# batch-level). review_round < 3 means the word is mid-review or not yet started
# this pass; ORDER BY review_round ASC yields the batch-by-sub-step flow
# (all "认识" first, then all "听写", then all "默写").
#
# cloze_wrong is the FIRST sort key on purpose: a word the learner got wrong in
# yesterday's article fill-in is served before everything else, even before the
# sub-step batching, because that error is the freshest evidence of a weak word.
# It is a counter (not a flag), so a word missed three times outranks one missed
# once; it is reset when the word clears a review stage (review_pass).
REVIEW_ITEM_SQL = """
SELECT p.id, p.review_stage, p.review_round, p.cloze_wrong, w.word, w.phonetic,
       w.translation, w.pos
FROM `progress` p
JOIN `word` w ON w.id = p.word_id
WHERE p.user_id=%s AND p.book_id=%s AND p.round=5 AND p.status='done'
  AND p.stage='memorized' AND p.next_due_at <= CURDATE()
  AND p.review_round < 3
ORDER BY p.cloze_wrong DESC, p.review_round ASC, p.id ASC
LIMIT 1
"""

# Static per-card estimate for the "还剩 N 张卡 · 约 M 分钟" hint. A card at
# sub-step 1 is glance-and-tap, 2 needs listening plus typing, 3 needs recall
# plus typing. These are deliberately simple and honest: it is a rough plan-ahead
# number, not measured telemetry, and the UI labels it as an estimate.
STEP_SECONDS = (5, 18, 22)


def review_summary(conn, uid, book_id):
    """READ-ONLY plan-ahead numbers for the review page. Writes nothing.

    `steps_left` counts CARDS, not words: a word that already passed 认识 costs
    one more card, not three. This is what makes the remaining work finite even
    though the queue itself stays a word-level `LIMIT 1` stream.
    """
    row = one(
        conn,
        """SELECT COUNT(*) AS due,
                  SUM(p.review_round=0) AS step1,
                  SUM(p.review_round=1) AS step2,
                  SUM(p.review_round=2) AS step3,
                  SUM(p.cloze_wrong>0) AS weak
           FROM `progress` p
           WHERE p.user_id=%s AND p.book_id=%s AND p.round=5 AND p.status='done'
             AND p.stage='memorized' AND p.next_due_at <= CURDATE()
             AND p.review_round < 3""",
        (uid, book_id),
    )
    by_step = [int(row["step1"] or 0), int(row["step2"] or 0), int(row["step3"] or 0)]
    # A word at review_round r still needs cards r+1..3, so a fresh word costs 3
    # cards, one that passed 认识 costs 2, one that also passed 听写 costs 1.
    steps_left = sum(n * (3 - i) for i, n in enumerate(by_step))
    done_today = one(
        conn,
        """SELECT COUNT(*) AS c FROM `answer_log`
           WHERE user_id=%s AND book_id=%s AND action IN
                 ('review_known','review_unknown','review_spell')
             AND created_at >= CURDATE()""",
        (uid, book_id),
    )["c"]
    eta_seconds = sum(n * sum(STEP_SECONDS[i:]) for i, n in enumerate(by_step))
    return {
        "due": int(row["due"] or 0),
        "steps_left": steps_left,
        "steps_done_today": int(done_today or 0),
        "by_step": by_step,
        "weak_due": int(row["weak"] or 0),
        # ceil to whole minutes; 0 when there is nothing left.
        "eta_minutes": (eta_seconds + 59) // 60 if eta_seconds else 0,
    }


# Word lists behind the three clickable review-stat cards. Each WHERE clause
# mirrors its counter exactly so the number on the card equals the number of
# rows you see when you tap it - review_summary()["due"], review_stats()["pool"]
# and review_stats()["mastered"] respectively.
REVIEW_LIST_SQL = {
    "due": """
        SELECT w.id, w.word, w.phonetic, w.pos, w.translation,
               p.review_round, p.review_stage, p.cloze_wrong
        FROM `progress` p JOIN `word` w ON w.id = p.word_id
        WHERE p.user_id=%s AND p.book_id=%s AND p.round=5 AND p.status='done'
          AND p.stage='memorized' AND p.next_due_at <= CURDATE()
          AND p.review_round < 3
        ORDER BY p.cloze_wrong DESC, p.review_round ASC, p.id ASC
    """,
    "pool": """
        SELECT w.id, w.word, w.phonetic, w.pos, w.translation,
               p.review_round, p.review_stage, p.cloze_wrong
        FROM `progress` p JOIN `word` w ON w.id = p.word_id
        WHERE p.user_id=%s AND p.book_id=%s AND p.round=5 AND p.status='done'
          AND p.stage='memorized'
        ORDER BY p.cloze_wrong DESC, p.next_due_at ASC, p.id ASC
    """,
    "mastered": """
        SELECT DISTINCT w.id, w.word, w.phonetic, w.pos, w.translation
        FROM `progress` p JOIN `word` w ON w.id = p.word_id
        WHERE p.user_id=%s AND p.book_id=%s AND p.stage='mastered'
        ORDER BY w.word ASC
    """,
}


def review_word_list(conn, uid, book_id, bucket):
    """Read-only word list for one review-stat card.

    `bucket` is one of due/pool/mastered; the SQL is deliberately the same
    predicate as the matching counter, so card number == list length.
    """
    sql = REVIEW_LIST_SQL.get(bucket)
    if not sql:
        raise HTTPException(status_code=400, detail="unknown review bucket")
    return [dict(r) for r in query(conn, sql, (uid, book_id))]


def _learn_plan(conn, uid, book_id):
    """Today's plan FOR THE CURRENT BOOK, preferring an in-progress batch."""
    plan = one(
        conn,
        """SELECT * FROM `daily_plan`
           WHERE user_id=%s AND book_id=%s AND study_date=CURDATE()
             AND stage='learning'
           ORDER BY id DESC LIMIT 1""",
        (uid, book_id),
    )
    if plan:
        return plan
    return one(
        conn,
        """SELECT * FROM `daily_plan`
           WHERE user_id=%s AND book_id=%s AND study_date=CURDATE()
           ORDER BY id DESC LIMIT 1""",
        (uid, book_id),
    )


def fetch_state(conn, uid, mode, book_id, plan_id=None):
    """READ-ONLY state snapshot. Never writes — safe for GET /api/state."""
    book = book_row(conn, book_id)
    if mode == "learn":
        plan = _learn_plan(conn, uid, book["id"])
        if not plan:
            return {"kind": "need_plan", "pool": pool_size(conn, uid, book)}
        counts = plan_totals(conn, uid, plan["id"], 1, 5)
        row = one(conn, NEXT_ITEM_SQL, (uid, book["id"], plan["id"], 1, 5))
        if not row:
            return {"kind": "learning_done", "plan_id": plan["id"],
                    "word_count": plan["word_count"],
                    "stage": plan["stage"] or "memorized"}
        payload = item_payload(row, plan, counts, f"r{row['round']}")
        if row["round"] == 1:
            payload["options"] = _choice_options(
                conn, book, row["word_id"], row["word"], row["translation"])
        elif row["round"] == 5:
            cloze = one(
                conn,
                """SELECT id, sentence FROM `learn_cloze`
                   WHERE user_id=%s AND book_id=%s AND word_id=%s
                   ORDER BY id DESC LIMIT 1""",
                (uid, book["id"], row["word_id"]),
            )
            payload["cloze_id"] = cloze["id"] if cloze else None
            payload["cloze_sentence"] = cloze["sentence"] if cloze else None
        # Word-level progress so the learner sees "第 3 / 10 词" — matching the
        # number they picked on the slider — instead of a round×5 tally.
        word_done = one(
            conn,
            """SELECT COUNT(*) AS c FROM (
                 SELECT word_id FROM `progress`
                 WHERE user_id=%s AND book_id=%s AND daily_plan_id=%s
                 GROUP BY word_id HAVING SUM(status='done') = COUNT(*)
               ) t""",
            (uid, book["id"], plan["id"]),
        )["c"]
        payload["word_total"] = plan["word_count"]
        payload["word_done"] = int(word_done)
        payload["book_id"] = book["id"]
        return payload

    # Ebbinghaus review: next due word across all batches OF THIS BOOK.
    row = one(conn, REVIEW_ITEM_SQL, (uid, book["id"]))
    if not row:
        return {"kind": "review_empty"}
    return review_item_payload(row)


def _finalize_learn(conn, uid, plan, book_id):
    """All five rounds done: enter the Ebbinghaus review pool immediately."""
    if not plan or plan["stage"] != "learning":
        return
    execute(conn,
            """UPDATE `daily_plan`
               SET stage='memorized', memorized_at=COALESCE(memorized_at, NOW())
               WHERE id=%s AND stage='learning'""", (plan["id"],))
    execute(conn,
            "UPDATE `progress` SET stage='memorized' WHERE user_id=%s AND daily_plan_id=%s AND stage='none'",
            (uid, plan["id"]))
    execute(conn,
            """UPDATE `progress`
               SET review_stage=0, review_round=0,
                   next_due_at=DATE_ADD(CURDATE(), INTERVAL %s DAY)
               WHERE user_id=%s AND daily_plan_id=%s AND round=5 AND stage='memorized'""",
            (REVIEW_INTERVALS[0], uid, plan["id"]))


def advance_state(conn, uid, mode, book_id, plan_id=None):
    """Advance plan/stage transitions after a WRITE. Call only from write routes.

    Learn mode: once all 5 rounds are done, finalize straight into the
    Ebbinghaus review pool. Context practice lives in the article page and
    never gates progress.
    """
    if mode == "learn":
        if plan_id:
            plan = one(conn,
                       """SELECT * FROM `daily_plan`
                          WHERE id=%s AND user_id=%s AND book_id=%s""",
                       (plan_id, uid, book_id))
        else:
            plan = _learn_plan(conn, uid, book_id)
        if not plan or plan["stage"] != "learning":
            return
        if plan_totals(conn, uid, plan["id"], 1, 5)["done"] < plan["word_count"] * 5:
            return
        _finalize_learn(conn, uid, plan, book_id)
        return

    # review mode: nothing to advance here (handled in the answer route).
