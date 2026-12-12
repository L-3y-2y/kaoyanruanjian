"""核心学员接口：健康检查、模型切换、书架、未学池、学习/复习状态机。

从 main.py 拆出的第一个路由模块。路径前缀不变，前端无需改动。
"""

import time
import threading

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import LOCAL_MODE, current_user, require_admin
from db import DB_NAME, execute, one, query
from db import pool as db_pool
from db import transaction
from llm import (
    NoProvider, available_models, configured as llm_configured,
    current_model, switch_model, test_model,
)
from study_state import (
    advance_state, book_pattern, book_row, fetch_state, log_answer,
    log_generated_sentences, norm, pool_size, require_mark_done, review_fail,
    review_pass, review_summary, review_word_list,
)
import scenario as scenario_service

router = APIRouter()

# /api/health is polled by the UI; its two COUNT(*) queries are the only slow
# part, so they are cached for this long. Mutated only by health().
HEALTH_META_TTL = 30.0
_HEALTH_META = {"at": 0.0, "word_count": 0, "tables": 0}


@router.get("/api/health")
def health():
    # word_count / table count change only on an admin import, so they are
    # cached: information_schema scans are the most expensive thing on this
    # endpoint. DATABASE()/CURDATE() still hit the DB so a dead MySQL is still
    # reported honestly.
    global _HEALTH_META
    with transaction() as conn:
        info = one(conn, "SELECT DATABASE() AS db, CURDATE() AS today")
        fresh = (time.time() - _HEALTH_META["at"]) < HEALTH_META_TTL
        if not fresh:
            words = one(conn, "SELECT COUNT(*) AS c FROM `word`")
            tables = one(conn,
                         "SELECT COUNT(*) AS c FROM information_schema.tables WHERE table_schema=%s",
                         (DB_NAME,))
            _HEALTH_META = {"at": time.time(), "word_count": int(words["c"]),
                            "tables": int(tables["c"])}
    return {
        "ok": True,
        "database": info["db"],
        "tables": _HEALTH_META["tables"],
        "word_count": _HEALTH_META["word_count"],
        "server_date": str(info["today"]),
        "llm_configured": llm_configured(),
        "llm_model": current_model(),
        "local_mode": LOCAL_MODE,
        "pool": db_pool.stats(),
    }


@router.get("/api/llm/models")
def llm_models(user=Depends(current_user)):
    """Server-defined model allowlist. No key or base_url is ever returned."""
    return {"configured": llm_configured(), "current": current_model(),
            "models": available_models()}


class ModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=64)


@router.post("/api/llm/model")
def llm_switch_model(req: ModelIn, user=Depends(require_admin)):
    if not llm_configured():
        raise HTTPException(status_code=400, detail="请先配置 LLM_API_KEY 再切换模型")
    try:
        active = switch_model(req.model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except NoProvider as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "model": active}


@router.post("/api/llm/test")
def llm_test_model(user=Depends(require_admin)):
    """Live probe of the active model; reports busy/limit errors verbatim."""
    return test_model()


@router.get("/api/books")
def list_books(user=Depends(current_user)):
    """The four shelves with per-book word/mastery counts for this user."""
    with transaction() as conn:
        books = query(
            conn,
            """SELECT id, code, name, exam_type, tag_filter, description
               FROM `book` WHERE enabled=1 ORDER BY sort_no, id""",
        )
        for b in books:
            b["word_count"] = one(
                conn,
                """SELECT COUNT(*) AS c FROM `word`
                   WHERE CONCAT(' ', IFNULL(`tag`,''), ' ') LIKE %s""",
                (book_pattern(b),),
            )["c"]
            b["learned"] = one(
                conn,
                """SELECT COUNT(DISTINCT word_id) AS c FROM `progress`
                   WHERE user_id=%s AND book_id=%s""",
                (user["id"], b["id"]),
            )["c"]
            # Strictly per-book: words mastered in ANOTHER book do not count
            # here, so switching shelves always starts the new one from zero.
            # Same predicate as /api/review/stats["mastered"] for consistency.
            b["mastered"] = one(
                conn,
                """SELECT COUNT(DISTINCT word_id) AS c FROM `progress`
                   WHERE user_id=%s AND book_id=%s AND stage='mastered'""",
                (user["id"], b["id"]),
            )["c"]
            b["current"] = (b["id"] == user["book_id"])
        return {"books": books, "current_book_id": user["book_id"]}


@router.get("/api/book/current")
def get_current_book(user=Depends(current_user)):
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        return {"book": {k: book[k] for k in
                         ("id", "code", "name", "exam_type", "tag_filter", "description")}}


class BookIn(BaseModel):
    book_id: int


@router.post("/api/book/current")
def switch_book(req: BookIn, user=Depends(current_user)):
    """Persist the chosen shelf on the user row; affects all later requests."""
    with transaction() as conn:
        book = one(conn, "SELECT * FROM `book` WHERE id=%s AND enabled=1", (req.book_id,))
        if not book:
            raise HTTPException(status_code=404, detail="找不到这本书")
        changed = execute(conn,
                          "UPDATE `user` SET current_book_id=%s WHERE id=%s",
                          (book["id"], user["id"]))
        if not changed:
            # Admin identities live in the `admin` table, not `user`.
            raise HTTPException(status_code=400, detail="当前账号不支持切换书籍")
        return {"ok": True, "book_id": book["id"], "book_name": book["name"]}


@router.get("/api/pool")
def pool(user=Depends(current_user)):
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        total = one(
            conn,
            """SELECT COUNT(*) AS c FROM `word`
               WHERE CONCAT(' ', IFNULL(`tag`,''), ' ') LIKE %s""",
            (book_pattern(book),),
        )["c"]
        return {"available": pool_size(conn, user["id"], book), "total": total,
                "book_id": book["id"], "book_name": book["name"]}


@router.get("/api/state")
def state(mode: str = "learn", plan_id: int | None = None,
          user=Depends(current_user)):
    if mode not in ("learn", "review"):
        raise HTTPException(status_code=400, detail="mode 只能是 learn 或 review")
    with transaction() as conn:
        return fetch_state(conn, user["id"], mode, user["book_id"], plan_id)


class PlanIn(BaseModel):
    count: int = Field(ge=1, le=200)
    # 这些词在别的书里已经背熟了就跳过（本机默认不跳，行为与旧版一致）
    skip_mastered: bool = False


# Candidates for today's plan: unlearned words in THIS book, lowest id first.
# `{skip}` is filled with _SKIP_MASTERED when the caller asks to avoid words
# that are already mastered in another book.
_CANDIDATE_SQL = """
SELECT w.id FROM `word` w
WHERE CONCAT(' ', IFNULL(w.tag,''), ' ') LIKE %s
  AND NOT EXISTS (
    SELECT 1 FROM `progress` p
    WHERE p.user_id=%s AND p.book_id=%s AND p.word_id=w.id
  )
  {skip}
ORDER BY w.id ASC LIMIT %s
"""

_SKIP_MASTERED = """
  AND NOT EXISTS (
    SELECT 1 FROM `progress` m
    WHERE m.user_id=%s AND m.book_id<>%s AND m.word_id=w.id AND m.stage='mastered'
  )
"""


def _plan_candidates(conn, uid, book, count, skip_mastered=False):
    sql = _CANDIDATE_SQL.format(skip=_SKIP_MASTERED if skip_mastered else "")
    if skip_mastered:
        return query(conn, sql,
                     (book_pattern(book), uid, book["id"], uid, book["id"], count))
    return query(conn, sql, (book_pattern(book), uid, book["id"], count))


def _mastered_elsewhere(conn, uid, book_id, word_ids):
    """Of these words, which are mastered in ANOTHER book (and where).

    One row per WORD: a word can be mastered in two other books at once, and
    counting rows would overstate the number of duplicates.
    """
    if not word_ids:
        return []
    marks = ",".join(["%s"] * len(word_ids))
    return query(
        conn,
        f"""SELECT w.word,
                   GROUP_CONCAT(DISTINCT b.name ORDER BY b.id SEPARATOR '、') AS books
            FROM `progress` p
            JOIN `word` w ON w.id = p.word_id
            JOIN `book` b ON b.id = p.book_id
            WHERE p.user_id=%s AND p.book_id<>%s AND p.stage='mastered'
              AND p.word_id IN ({marks})
            GROUP BY w.id, w.word
            ORDER BY w.word""",
        (uid, book_id, *word_ids),
    )


def _mastered_elsewhere_count(conn, uid, book):
    """Pool-wide count of words already mastered in another book."""
    return one(
        conn,
        """SELECT COUNT(*) AS c FROM `word` w
           WHERE CONCAT(' ', IFNULL(w.tag,''), ' ') LIKE %s
             AND NOT EXISTS (
               SELECT 1 FROM `progress` p
               WHERE p.user_id=%s AND p.book_id=%s AND p.word_id=w.id
             )
             AND EXISTS (
               SELECT 1 FROM `progress` m
               WHERE m.user_id=%s AND m.book_id<>%s AND m.word_id=w.id
                 AND m.stage='mastered'
             )""",
        (book_pattern(book), uid, book["id"], uid, book["id"]),
    )["c"]


@router.get("/api/plan/preview")
def plan_preview(count: int = Query(10, ge=1, le=200),
                 user=Depends(current_user)):
    """What today's plan WOULD contain. Read-only — writes no rows.

    Only the first `count` candidates matter, because POST /api/plan picks
    exactly those; counting the overlap over the whole pool would overstate it.
    """
    uid = user["id"]
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        available = pool_size(conn, uid, book)
        picked = _plan_candidates(conn, uid, book, count)
        hits = _mastered_elsewhere(conn, uid, book["id"], [r["id"] for r in picked])
        skip_count = _mastered_elsewhere_count(conn, uid, book)
        return {
            "count": count,
            "available": available,
            "picked": len(picked),
            "mastered_elsewhere": len(hits),
            "examples": [{"word": h["word"], "book": h["books"]} for h in hits[:5]],
            "available_after_skip": max(0, available - int(skip_count)),
        }


@router.post("/api/plan")
def create_plan(req: PlanIn, user=Depends(current_user)):
    uid = user["id"]
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        # Only an unfinished batch blocks a new one. Once the last batch is
        # finalized it moves out of 'learning', so the learner can pick another
        # set of fresh words from the unstudied pool the same day. Existing
        # batches stay in place and keep feeding the review queue.
        existing = one(
            conn,
            """SELECT id FROM `daily_plan`
               WHERE user_id=%s AND book_id=%s AND study_date=CURDATE()
                 AND stage='learning'
               ORDER BY id DESC LIMIT 1""",
            (uid, book["id"]),
        )
        if existing:
            pending = one(
                conn,
                """SELECT COUNT(*) AS c FROM `progress`
                   WHERE daily_plan_id=%s AND status='pending'""",
                (existing["id"],),
            )["c"]
            if pending:
                raise HTTPException(status_code=409,
                                    detail="上一批还没学完，先走完当前这批再选新词")
        available = pool_size(conn, uid, book)
        skip_count = _mastered_elsewhere_count(conn, uid, book) if req.skip_mastered else 0
        usable = available - int(skip_count)
        if req.count > usable:
            if req.skip_mastered and skip_count:
                detail = (f"跳过其他书已背熟的 {skip_count} 个词后只剩 {usable} 个新词，"
                          "请把 N 调小，或关掉「跳过已背熟」")
            else:
                detail = f"未掌握池只剩 {available} 个词，请减少 N 或联系管理员导入词库"
            raise HTTPException(status_code=400, detail=detail)
        words = _plan_candidates(conn, uid, book, req.count, req.skip_mastered)
        skipped = 0
        if req.skip_mastered:
            # Count the words actually dropped, not a length difference: skipping
            # 3 from the front pulls 3 more in, so both lists stay `count` long.
            plain = _plan_candidates(conn, uid, book, req.count)
            skipped = len(_mastered_elsewhere(
                conn, uid, book["id"], [r["id"] for r in plain]))
        cycle_count = (len(words) + 4) // 5
        execute(
            conn,
            """INSERT INTO `daily_plan`
               (user_id, book_id, study_date, word_count, cycle_count, stage)
               VALUES (%s, %s, CURDATE(), %s, %s, 'learning')""",
            (uid, book["id"], len(words), cycle_count),
        )
        plan_id = one(conn, "SELECT LAST_INSERT_ID() AS id")["id"]
        rows = [
            (uid, book["id"], w["id"], plan_id, i // 5 + 1, r, "pending")
            for i, w in enumerate(words)
            for r in range(1, 6)
        ]
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO `progress`
                   (user_id, book_id, word_id, daily_plan_id, cycle_no, round, status)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                rows,
            )
        result = {
            "plan_id": plan_id,
            "study_date": str(one(conn, "SELECT CURDATE() AS d")["d"]),
            "word_count": len(words),
            "skipped": skipped,
            "cycle_count": cycle_count,
            "book_id": book["id"],
            "book_name": book["name"],
            "state": fetch_state(conn, uid, "learn", book["id"]),
        }

    # Warm R5 sentences off the request path. Full word rows are read with a
    # fresh connection because the transaction above has already committed.
    word_ids = [w["id"] for w in words]
    if word_ids and llm_configured():
        def _warm():
            from db import connect
            c = connect()
            marks = ",".join(["%s"] * len(word_ids))
            rows = query(c,
                         f"""SELECT id, word, pos, translation FROM `word`
                             WHERE id IN ({marks})""", word_ids)
            c.close()
            _warm_r5_cloze(uid, book["id"], plan_id, rows)
        threading.Thread(target=_warm, daemon=True, name="r5-cloze-warm").start()
    return result


class AnswerIn(BaseModel):
    progress_id: int
    action: str
    value: str = ""
    assessment: str = ""
    cloze_id: int | None = None
    hint_used: bool = False


def _answer_learn(conn, uid, p, req):
    """Handle a learning answer (rounds 1-5, status='pending')."""
    result = {
        "duplicate": False, "correct": None, "answer": None,
        "reveal": False, "standard_answer": None, "state": None,
        "stay_on_card": False,
    }
    r, action = p["round"], req.action
    if r == 1 and action == "choice":
        # Objective recognition check: the learner picks one of four meanings.
        # A miss does not advance — show the right answer and let them retry.
        picked = norm(req.value)
        right = norm(p["meaning"])
        if picked == right:
            require_mark_done(conn, p["id"])
            log_answer(conn, uid, p, "choice", value=req.value, correct=1)
            result["correct"] = True
            result["stay_on_card"] = True
            result["reveal"] = True
            advance_state(conn, uid, "learn", p["book_id"], p["daily_plan_id"])
            result["state"] = fetch_state(conn, uid, "learn", p["book_id"])
            return result
        else:
            execute(conn,
                    "UPDATE `progress` SET wrong_count=wrong_count+1 WHERE id=%s AND status='pending'",
                    (p["id"],))
            log_answer(conn, uid, p, "choice", value=req.value, correct=0)
            result["correct"] = False
            result["answer"] = p["meaning"]
            result["reveal"] = True
            return result

    elif r == 1 and action == "unknown":
        execute(conn,
                "UPDATE `progress` SET wrong_count=wrong_count+1 WHERE id=%s AND status='pending'",
                (p["id"],))
        log_answer(conn, uid, p, "unknown")
        result["reveal"] = True
        return result

    if r == 1 and action == "known":
        require_mark_done(conn, p["id"])
        log_answer(conn, uid, p, "known", correct=1)
        result["correct"] = True
        # The word is already committed, but hold on this card so the learner
        # can check the Chinese meaning they just claimed to know.
        result["stay_on_card"] = True

    elif r == 5 and action == "cloze":
        # R5 is now an in-context fill-in: a freshly written sentence with the
        # word blanked. The answer never leaves the server; judge with the same
        # word_forms() the article/learn cloze quizzes use.
        if not req.cloze_id:
            raise HTTPException(status_code=400, detail="缺少填空题编号")
        crow = one(
            conn,
            """SELECT c.*, w.word AS answer FROM `learn_cloze` c
               JOIN `word` w ON w.id=c.word_id
               WHERE c.id=%s AND c.user_id=%s AND c.word_id=%s""",
            (req.cloze_id, uid, p["word_id"]),
        )
        if not crow:
            raise HTTPException(status_code=404, detail="找不到这道填空题，请刷新页面")
        correct = bool(norm(req.value)) and norm(req.value) in set(
            scenario_service.word_forms(crow["answer"]))
        execute(conn,
                """UPDATE `learn_cloze`
                   SET attempts=attempts+1, status=IF(%s,'passed','pending')
                   WHERE id=%s""", (int(correct), crow["id"]))
        if not correct:
            log_answer(conn, uid, p, "r5_cloze", value=req.value, correct=0)

            execute(conn,
                    """UPDATE `progress` SET wrong_count=wrong_count+1 WHERE id=%s AND status='pending'""",
                    (p["id"],))
            # Flag the word so tomorrow's review pulls it to the front.
            execute(conn,
                    """UPDATE `progress` SET cloze_wrong=LEAST(cloze_wrong+1, 9)
                       WHERE user_id=%s AND book_id=%s AND word_id=%s AND round=5""",
                    (uid, p["book_id"], p["word_id"]))
            result["correct"] = False
            result["weak"] = True
            return result
        require_mark_done(conn, p["id"])
        # A correct answer obtained by opening the Chinese hint is an assisted
        # pass, not clean recall. Keep the learner moving but flag the word as
        # weak so tomorrow's review queue pulls it to the front.
        if req.hint_used:
            execute(conn,
                    """UPDATE `progress` SET cloze_wrong=LEAST(cloze_wrong+1, 9)
                       WHERE user_id=%s AND book_id=%s AND word_id=%s AND round=5""",
                    (uid, p["book_id"], p["word_id"]))
        log_answer(conn, uid, p, "r5_cloze", value=req.value, correct=1,
                   assessment="hint" if req.hint_used else None)
        result["correct"] = True
        result["answer"] = crow["answer"]
        result["hint_used"] = bool(req.hint_used)

    elif r in (2, 3, 5) and action == "spell":
        if norm(req.value) == norm(p["spelling"]):
            require_mark_done(conn, p["id"])
            log_answer(conn, uid, p, "spell", value=req.value, correct=1)
            result["correct"] = True
        else:
            execute(conn,
                    "UPDATE `progress` SET wrong_count=wrong_count+1 WHERE id=%s AND status='pending'",
                    (p["id"],))
            log_answer(conn, uid, p, "spell", value=req.value, correct=0)
            result["correct"] = False
            result["answer"] = p["spelling"]
            return result

    elif r == 4 and action == "r4_reveal":
        log_answer(conn, uid, p, "r4_reveal", value=req.value)
        result["standard_answer"] = p["meaning"]
        return result

    elif r == 4 and action == "self_assess":
        if req.assessment not in ("remembered", "forgotten"):
            raise HTTPException(status_code=400, detail="请选择记住了或没记住")
        require_mark_done(conn, p["id"])
        log_answer(conn, uid, p, "self_assess", value=req.value,
                   assessment=req.assessment)
        result["correct"] = None
        if req.assessment == "forgotten":
            # "没记住" now has a real consequence: requeue this word's R2-R5
            # at the tail of the batch, so the learner meets it again after
            # the other words instead of a bare assessment that changes nothing.
            max_cycle = one(conn,
                            """SELECT IFNULL(MAX(cycle_no),0) AS c FROM `progress`
                               WHERE user_id=%s AND daily_plan_id=%s AND status='pending'""",
                            (uid, p["daily_plan_id"]))["c"]
            execute(conn,
                    """UPDATE `progress`
                       SET status='pending', cycle_no=%s,
                           wrong_count=wrong_count+1
                       WHERE user_id=%s AND daily_plan_id=%s AND word_id=%s
                         AND round BETWEEN 2 AND 5 AND status='done'""",
                    (max_cycle + 1, uid, p["daily_plan_id"], p["word_id"]))
            result["requeued"] = True

    else:
        raise HTTPException(status_code=400, detail="action 与当前轮次不匹配")

    advance_state(conn, uid, "learn", p["book_id"], p["daily_plan_id"])
    result["state"] = fetch_state(conn, uid, "learn", p["book_id"])
    return result


def _answer_review(conn, uid, p, req):
    """Handle an Ebbinghaus review answer (round=5, stage='memorized').

    Three sub-steps, driven by review_round:
      0 -> 认识 (r_known / r_unknown)
      1 -> 听写 (r_spell)
      2 -> 默写 (r_spell); a correct 默写 completes the pass.
    """
    result = {
        "duplicate": False, "correct": None, "answer": None,
        "reveal": False, "standard_answer": None, "state": None,
        "stay_on_card": False, "passed": False, "mastered": False,
    }
    rr = int(p["review_round"] or 0)
    action = req.action
    if rr == 0:
        if action == "r_known":
            execute(conn,
                    "UPDATE `progress` SET review_round=1, last_review_at=NOW() WHERE id=%s",
                    (p["id"],))
            log_answer(conn, uid, p, "review_known", correct=1)
            result["correct"] = True
        elif action == "r_unknown":
            review_fail(conn, p)
            log_answer(conn, uid, p, "review_unknown", correct=0)
            result["correct"] = False
            result["reveal"] = True
        else:
            raise HTTPException(status_code=400, detail="请选择认识或不认识")
    elif rr == 1:
        if action != "r_spell":
            raise HTTPException(status_code=400, detail="请默写这个单词")
        if norm(req.value) == norm(p["spelling"]):
            execute(conn,
                    "UPDATE `progress` SET review_round=2 WHERE id=%s", (p["id"],))
            log_answer(conn, uid, p, "review_spell", value=req.value, correct=1)
            result["correct"] = True
        else:
            review_fail(conn, p)
            log_answer(conn, uid, p, "review_spell", value=req.value, correct=0)
            result["correct"] = False
            result["answer"] = p["spelling"]
    elif rr == 2:
        if action != "r_spell":
            raise HTTPException(status_code=400, detail="请默写这个单词")
        if norm(req.value) == norm(p["spelling"]):
            review_pass(conn, p)
            log_answer(conn, uid, p, "review_spell", value=req.value, correct=1)
            result["correct"] = True
            result["passed"] = True
        else:
            review_fail(conn, p)
            log_answer(conn, uid, p, "review_spell", value=req.value, correct=0)
            result["correct"] = False
            result["answer"] = p["spelling"]
    else:
        raise HTTPException(status_code=400, detail="复习状态异常")
    result["state"] = fetch_state(conn, uid, "review", p["book_id"])
    return result


@router.post("/api/answer")
def answer(req: AnswerIn, user=Depends(current_user)):
    uid = user["id"]
    with transaction() as conn:
        p = one(
            conn,
            """SELECT p.*, w.word AS spelling, w.translation AS meaning, w.pos
               FROM `progress` p JOIN `word` w ON w.id=p.word_id
               WHERE p.id=%s AND p.user_id=%s""",
            (req.progress_id, uid),
        )
        if not p:
            raise HTTPException(status_code=404, detail="找不到该题目")
        if p["status"] == "pending":
            # Still learning: rounds 1-5 not all finished yet.
            return _answer_learn(conn, uid, p, req)
        if p["round"] == 5 and p["stage"] == "memorized":
            # Finished learning -> now in the Ebbinghaus review queue.
            return _answer_review(conn, uid, p, req)
        # status='done' but neither a review word nor a pending learning word:
        # a duplicate submit of an already-completed learning step.
        result = {
            "duplicate": True, "correct": None, "answer": None,
            "reveal": False, "standard_answer": None, "state": None,
            "stay_on_card": False,
        }
        result["state"] = fetch_state(conn, uid, "learn", p["book_id"])
        return result


class LearnClozeCheckIn(BaseModel):
    item_id: int
    value: str = ""


def _warm_r5_cloze(uid, book_id, plan_id, words):
    """Generate one fresh example sentence per word of a batch, in background.

    R5 needs a sentence for every word, not just the five the post-learning
    card used to cover. Generation runs off the request thread (and outside
    any DB transaction) so creating a plan stays instant; a learner who races
    ahead simply gets the spelling fallback until rows appear.
    """
    try:
        from db import connect
        gen_conn = connect()
        book = book_row(gen_conn, book_id)
        # Pull the sentences these words have already seen in ANY fill-in path
        # (R5, article quiz, legacy learn cloze). Without this the article quiz
        # and R5 could hand the learner the same sentence twice - the exact
        # generation/use conflict this shared log exists to prevent.
        word_ids = [w["id"] for w in words]
        marks = ",".join(["%s"] * len(word_ids))
        past = query(
            gen_conn,
            f"""SELECT word_id, sentence FROM `word_example`
                WHERE book_id=%s AND word_id IN ({marks}) ORDER BY id DESC""",
            (book_id, *word_ids),
        )
        by_word = {}
        for pr in past:
            by_word.setdefault(pr["word_id"], []).append(pr["sentence"])
        candidates = [{
            "word_id": w["id"], "word": w["word"], "pos": w["pos"] or "",
            "translation": w["translation"] or "", "kind": "learn",
            "avoid": [scenario_service.mask_sentence(s, w["word"])
                      for s in by_word.get(w["id"], [])[:6]],
        } for w in words]
        items = scenario_service.build_items(candidates, book, workers=3)
        gen_conn.close()
        with transaction() as conn:
            for it in items:
                execute(conn,
                        """INSERT IGNORE INTO `learn_cloze`
                           (user_id, book_id, daily_plan_id, word_id, sentence,
                            translation, answer)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (uid, book_id, plan_id, it["word_id"], it["sentence"],
                         it["translation"], it["answer"]))
            # Register the raw sentences in the shared avoid-log too, so the
            # daily-article quiz never regenerates one the learner just used.
            log_generated_sentences(conn, book_id, items, "r5_cloze")
    except Exception:
        # Best-effort: R5 falls back to dictation if sentences are unavailable.
        pass


def _learn_cloze_candidates(conn, user, book, plan_id):
    """Words of a just-finished batch, with past sentences to avoid reusing."""
    words = query(
        conn,
        """SELECT DISTINCT w.id AS word_id, w.word, w.pos, w.translation
           FROM `progress` p JOIN `word` w ON w.id=p.word_id
           WHERE p.user_id=%s AND p.book_id=%s AND p.daily_plan_id=%s
             AND p.round=5
           ORDER BY word_id LIMIT 5""",
        (user["id"], book["id"], plan_id),
    )
    if not words:
        return []
    marks = ",".join(["%s"] * len(words))
    past = query(
        conn,
        f"""SELECT word_id, sentence FROM `word_example`
            WHERE book_id=%s AND word_id IN ({marks}) ORDER BY id DESC""",
        (book["id"], *[w["word_id"] for w in words]),
    )
    by_word = {}
    for r in past:
        by_word.setdefault(r["word_id"], []).append(r["sentence"])
    return [{
        "word_id": w["word_id"], "word": w["word"], "pos": w["pos"] or "",
        "translation": w["translation"] or "", "kind": "learn",
        "avoid": [scenario_service.mask_sentence(s, w["word"])
                  for s in by_word.get(w["word_id"], [])[:6]],
    } for w in words]


def _learn_cloze_payload(conn, user, plan_id):
    rows = query(
        conn,
        """SELECT id, sentence, status, attempts FROM `learn_cloze`
           WHERE user_id=%s AND book_id=%s AND daily_plan_id=%s ORDER BY id""",
        (user["id"], user["book_id"], plan_id),
    )
    items = [{
        "id": r["id"], "sentence": r["sentence"], "status": r["status"],
        "attempts": int(r["attempts"] or 0),
    } for r in rows]
    passed = sum(1 for r in rows if r["status"] == "passed")
    return {"items": items, "done": passed, "total": len(rows),
            "complete": bool(rows) and passed == len(rows)}


@router.get("/api/learn/cloze")
def learn_cloze(plan_id: int, user=Depends(current_user)):
    """Post-learning example cloze. Answer stays server-side; translation is not sent."""
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        plan = one(
            conn,
            """SELECT id FROM `daily_plan`
               WHERE id=%s AND user_id=%s AND book_id=%s""",
            (plan_id, user["id"], book["id"]),
        )
        if not plan:
            raise HTTPException(status_code=404, detail="找不到这一批学习计划")
        ready = one(
            conn,
            """SELECT COUNT(*) AS c FROM `learn_cloze`
               WHERE user_id=%s AND daily_plan_id=%s""",
            (user["id"], plan_id),
        )["c"]
        candidates = [] if ready else _learn_cloze_candidates(conn, user, book, plan_id)

    # LLM work runs outside any transaction, same as the article quiz.
    if candidates:
        items = scenario_service.build_items(candidates, book, workers=3)
        with transaction() as conn:
            for it in items:
                execute(
                    conn,
                    """INSERT IGNORE INTO `learn_cloze`
                       (user_id, book_id, daily_plan_id, word_id, sentence,
                        translation, answer)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (user["id"], book["id"], plan_id, it["word_id"],
                     it["sentence"], it["translation"], it["answer"]),
                )
            log_generated_sentences(conn, book["id"], items, "learn_cloze")

    with transaction() as conn:
        return _learn_cloze_payload(conn, user, plan_id)


@router.post("/api/learn/cloze/check")
def learn_cloze_check(req: LearnClozeCheckIn, user=Depends(current_user)):
    """Grade one example fill-in; a wrong answer flags the word for review."""
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        row = one(
            conn,
            """SELECT c.*, w.word AS answer FROM `learn_cloze` c
               JOIN `word` w ON w.id=c.word_id
               WHERE c.id=%s AND c.user_id=%s AND c.book_id=%s""",
            (req.item_id, user["id"], book["id"]),
        )
        if not row:
            raise HTTPException(status_code=404, detail="找不到这道例句填空题")
        if row["status"] == "passed":
            return {"correct": True, "answer": row["answer"],
                    "done": None, "total": None, "weak": False}
        given = norm(req.value)
        correct = bool(given) and given in set(
            scenario_service.word_forms(row["answer"]))
        execute(conn,
                """UPDATE `learn_cloze`
                   SET attempts=attempts+1, status=IF(%s,'passed','pending')
                   WHERE id=%s""", (int(correct), row["id"]))
        if not correct:
            execute(conn,
                    """UPDATE `progress` SET cloze_wrong=LEAST(cloze_wrong+1, 9)
                       WHERE user_id=%s AND book_id=%s AND word_id=%s AND round=5""",
                    (user["id"], book["id"], row["word_id"]))
        execute(conn,
                """INSERT INTO `answer_log`
                   (user_id, book_id, word_id, round, kind, action,
                    user_answer, correct)
                   VALUES (%s,%s,%s,5,'cloze','learn_cloze',%s,%s)""",
                (user["id"], book["id"], row["word_id"], req.value, int(correct)))
        totals = one(
            conn,
            """SELECT COUNT(*) AS total, SUM(status='passed') AS passed
               FROM `learn_cloze` WHERE daily_plan_id=%s""",
            (row["daily_plan_id"],),
        )
        return {"correct": correct, "answer": row["answer"] if correct else None,
                "done": int(totals["passed"] or 0), "total": int(totals["total"] or 0),
                "weak": not correct}


@router.get("/api/review/stats")
def review_stats(user=Depends(current_user)):
    """Ebbinghaus review stats: due-now / in-pool / mastered + how much is left.

    The queue itself stays a word-level `LIMIT 1` stream (that is the right shape
    for "show me the next thing"); these are read-only aggregates layered on top
    so the learner can see the size of today's work before starting.
    """
    uid = user["id"]
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        pool = one(
            conn,
            """SELECT COUNT(*) AS c FROM `progress`
               WHERE user_id=%s AND book_id=%s AND round=5 AND status='done'
                 AND stage='memorized'""",
            (uid, book["id"]),
        )["c"]
        mastered = one(
            conn,
            """SELECT COUNT(DISTINCT word_id) AS c FROM `progress`
               WHERE user_id=%s AND book_id=%s AND stage='mastered'""",
            (uid, book["id"]),
        )["c"]
        summary = review_summary(conn, uid, book["id"])
        return {"due": summary["due"], "pool": int(pool), "mastered": int(mastered),
                **summary, "book_id": book["id"], "book_name": book["name"]}


@router.get("/api/review/words")
def review_words(bucket: str = "due", user=Depends(current_user)):
    """Read-only word list behind a review-stat card.

    `bucket` is due / pool / mastered. The predicate mirrors the matching
    counter in /api/review/stats, so the card number == number of rows here.
    """
    if bucket not in ("due", "pool", "mastered"):
        raise HTTPException(status_code=400, detail="bucket must be due/pool/mastered")
    uid = user["id"]
    with transaction() as conn:
        book = book_row(conn, user["book_id"])
        words = review_word_list(conn, uid, book["id"], bucket)
        return {"bucket": bucket, "words": words, "total": len(words),
                "book_id": book["id"], "book_name": book["name"]}
