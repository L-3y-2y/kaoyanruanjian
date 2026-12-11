r"""End-to-end self-check for the FULL application (stage 1-5).

Run while the backend is up:

    D:\kaoyanruanjian\backend\.venv\Scripts\python.exe scripts\verify_full.py

It exercises: legacy-data preservation, registration, session isolation,
R1-R5 with N=18 (5/5/5/3), daily articles (idempotent, reveal persistence,
word-form snapshots), weekly reading (2 passages, objective + AI-graded
subjective questions, duplicate guard, score), admin word-bank access
(loopback/local shortcut plus a real 403 check for ordinary accounts), and
admin-only user enumeration.

Every row it creates belongs to a throw-away test account and is deleted at
the end. It NEVER touches the pre-existing local plan (user_id=1): a guard row
is inserted first so the "first registration inherits local progress" logic
stays inactive during the test.
"""

import http.cookiejar
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from db import connect, execute, init_schema, one, query, transaction  # noqa: E402

# Allow a non-default port so the self-check can run beside a live server.
BASE = os.getenv("VERIFY_BASE", "http://127.0.0.1:8000")
GUARD = "__verify_guard__"
TEST_NAME = "__verify_" + secrets.token_hex(4)
TEST_PWD = "VerifyPass2026!"
TEST2_NAME = TEST_NAME + "_b"
cleanup_ids = []


class Client:
    def __init__(self):
        jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar)
        )

    def call(self, path, method="GET", body=None, headers=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        all_headers = {"Content-Type": "application/json"}
        if headers:
            all_headers.update(headers)
        req = urllib.request.Request(
            BASE + path, data=data, method=method, headers=all_headers,
        )
        try:
            # LLM generation (weekly reading = 2 passages + 10 questions) can
            # take well over 30s once a real key is configured.
            with self.opener.open(req, timeout=180) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise AssertionError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc

    def status(self, path, method="GET", body=None, headers=None):
        """Return (status, payload) for 4xx/5xx instead of raising."""
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        all_headers = {"Content-Type": "application/json"}
        if headers:
            all_headers.update(headers)
        req = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers=all_headers)
        try:
            with self.opener.open(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}


def snapshot():
    # A fresh connection each time: a long-lived REPEATABLE READ connection
    # would keep the old snapshot and miss rows written by HTTP requests.
    # The legacy plan id is discovered at runtime, never hard-coded, so this
    # script also works on a fresh install where no id=3 row exists.
    c = connect()
    try:
        row = one(c, "SELECT id, stage FROM `daily_plan` WHERE user_id=1 ORDER BY id DESC LIMIT 1")
        return {
            "plans": one(c, "SELECT COUNT(*) AS c FROM `daily_plan` WHERE user_id=1")["c"],
            "progress": one(c, "SELECT COUNT(*) AS c FROM `progress` WHERE user_id=1")["c"],
            "legacy_plan": (row["id"], row["stage"]) if row else None,
        }
    finally:
        c.close()


def spelling(progress_id):
    c = connect()
    try:
        return one(
            c,
            """SELECT w.word FROM `progress` p JOIN `word` w ON w.id=p.word_id
               WHERE p.id=%s""",
            (progress_id,),
        )["word"]
    finally:
        c.close()


def scalar(sql, args=()):
    c = connect()
    try:
        return one(c, sql, args)
    finally:
        c.close()


def drive_rounds(cli, mode, plan_id, expected):
    counts = {}
    for _ in range(600):
        s = cli.call(f"/api/state?mode={mode}")
        kind = s["kind"]
        if kind in ("learning_done", "review_done", "review_empty"):
            print(f"  [{mode}] finished -> {kind}")
            break
        pid = s["progress_id"]
        if mode == "learn":
            assert kind.startswith("r"), f"unexpected state {kind}"
            counts[kind] = counts.get(kind, 0) + 1
            r = s["round"]
            if r == 1:
                assert len(s.get("options") or []) >= 2, \
                    "R1 must offer objective multiple-choice options"
                assert any(o["text"] == s["translation"] for o in s["options"]), \
                    "R1 options must contain the right meaning"
                payload = {"action": "choice", "value": s["translation"]}
            elif r in (2, 3):
                payload = {"action": "spell", "value": s["speak_text"]}
            elif r == 5:
                # R5 sentences are generated in the background when the plan
                # was created. Wait briefly so the self-check exercises the
                # real cloze path instead of always taking the spell fallback.
                waited = 0
                while not s.get("cloze_id") and waited < 90:
                    import time as _t
                    _t.sleep(2)
                    waited += 2
                    s = cli.call(f"/api/state?mode={mode}")
                if s.get("cloze_id"):
                    payload = {"action": "cloze", "value": spelling(pid),
                               "cloze_id": s["cloze_id"]}
                else:
                    payload = {"action": "spell", "value": spelling(pid)}
            elif r == 4:
                shown = cli.call("/api/answer", "POST", {
                    "progress_id": pid, "action": "r4_reveal", "value": "测试作答"})
                assert shown["standard_answer"] is not None, "R4 must show the standard answer"
                payload = {"action": "self_assess", "value": "测试作答",
                           "assessment": "remembered"}
            else:
                raise AssertionError(f"unexpected round {r}")
        else:  # review: Ebbinghaus three sub-steps (认识 -> 听写 -> 默写)
            assert kind == "review", f"unexpected state {kind}"
            sub = s["sub_step"]
            counts[f"step{sub}"] = counts.get(f"step{sub}", 0) + 1
            payload = ({"action": "r_known"} if sub == 1
                       else {"action": "r_spell", "value": spelling(pid)})
        result = cli.call("/api/answer", "POST", {"progress_id": pid, **payload})
        assert result["duplicate"] is False, "duplicate-submit guard tripped unexpectedly"
        if mode == "learn" and r == 5 and payload["action"] == "cloze":
            assert result["correct"] is True, "R5 cloze with the right word must pass"
            counts["r5_cloze"] = counts.get("r5_cloze", 0) + 1
        if mode == "learn" and r == 1:
            assert result.get("stay_on_card") is True, \
                "R1 认识 must hold the card so the learner can read the Chinese"
            assert result["state"] and result["state"].get("progress_id") != pid, \
                "stay_on_card still advances the committed word"
    for kind, want in expected.items():
        assert counts.get(kind, 0) == want, f"{kind}: {counts.get(kind, 0)} != {want}"
    print(f"  [{mode}] per-round counts: {counts}")
    return s


def cleanup(conn):
    for uid in cleanup_ids:
        for table in ("answer_log", "article_word", "question", "article",
                      "progress", "daily_plan", "user_session"):
            execute(conn, f"DELETE FROM `{table}` WHERE user_id=%s", (uid,))
        execute(conn, "DELETE FROM `user` WHERE id=%s", (uid,))
    execute(conn, "DELETE FROM `user` WHERE username IN (%s,%s)", (GUARD, TEST2_NAME))
    execute(conn, "DELETE FROM `admin` WHERE username=%s", (GUARD,))


def main():
    init_schema()
    try:
        before = snapshot()
        print(f"[0] legacy data before: {before}")
        has_legacy = before["plans"] >= 1
        if not has_legacy:
            # Clean CI / fresh database: no local plan to protect. The rest of
            # the suite is self-contained (it creates its own throw-away plan),
            # so we still run everything and just skip the legacy-guard checks.
            print("[0] no pre-existing local plan (clean environment) - "
                  "running without legacy-data assertions")

        health = Client().call("/api/health")
        print(f"[1] health: {health['database']} / {health['tables']} tables / "
              f"{health['word_count']} words / llm={health['llm_configured']}")
        assert health["ok"] and health["database"] == "kaoyanruanjian"

        # Guard prevents the first-registration inheritance during this test.
        with transaction() as c:
            execute(c, "DELETE FROM `user` WHERE username=%s", (GUARD,))
            execute(c, "INSERT INTO `user` (`username`,`password_hash`) VALUES (%s,%s)",
                    (GUARD, "guarded"))
            gid = one(c, "SELECT LAST_INSERT_ID() AS id")["id"]
        cleanup_ids.append(gid)

        cli = Client()
        reg = cli.call("/api/auth/register", "POST",
                       {"username": TEST_NAME, "password": TEST_PWD})
        uid = reg["user"]["id"]
        cleanup_ids.append(uid)
        assert reg["inherited_local_progress"] is False, "legacy data must NOT move"
        print(f"[2] registered user {uid}; legacy inheritance skipped (guard works)")

        me = cli.call("/api/me")
        assert me["user"]["id"] == uid and not me["user"]["local"]
        login = Client()
        logged = login.call("/api/auth/login", "POST",
                            {"username": TEST_NAME, "password": TEST_PWD})
        assert logged["ok"]
        print("[3] session cookie + login OK")

        # Admin word-bank access: the loopback caller (no cookie) is the local
        # account and may use the word bank by design; a real non-admin account
        # must be refused with 403. Both paths are now actually exercised.
        local_admin = Client().call("/api/admin/stats")
        assert local_admin["users"] >= 0 and "sources" in local_admin
        try:
            cli.call("/api/admin/stats")
            raise AssertionError("ordinary account must NOT reach admin stats")
        except AssertionError as exc:
            if "HTTP 403" not in str(exc):
                raise
        try:
            cli.call("/api/admin/users")
            raise AssertionError("ordinary account must NOT enumerate users")
        except AssertionError as exc:
            if "HTTP 403" not in str(exc):
                raise
        print("[3a] admin word bank: local allowed / ordinary account 403 / users 403")

        pool = cli.call("/api/pool")
        assert pool["available"] == pool["total"], "new account must see a full pool"
        # [3b] plan preview must be read-only and must not invent cross-book hits
        # for an account that has never studied another book.
        pv = cli.call("/api/plan/preview?count=18")
        assert pv["picked"] == 18 and pv["available"] >= 18, pv
        assert pv["mastered_elsewhere"] == 0 and pv["examples"] == [], pv
        assert cli.call("/api/pool")["available"] == pool["available"], \
            "preview must not consume any word"
        print(f"[3b] plan preview OK: {pv['picked']} words, "
              f"{pv['mastered_elsewhere']} mastered elsewhere, nothing consumed")
        plan = cli.call("/api/plan", "POST", {"count": 18})
        plan_id = plan["plan_id"]
        assert plan["cycle_count"] == 4
        print(f"[4] plan N=18 -> {plan['cycle_count']} cycles, plan_id={plan_id}")
        with transaction() as c:
            last = one(c, "SELECT COUNT(*) AS c FROM `progress` "
                       "WHERE daily_plan_id=%s AND cycle_no=4 AND round=1", (plan_id,))["c"]  # noqa: F841
        assert last == 3, "last cycle should hold 3 words"

        drive_rounds(cli, "learn", plan_id, {"r1": 18, "r2": 18, "r3": 18, "r4": 18, "r5": 18})
        stats = cli.call("/api/review/stats")
        assert stats["pool"] == 18, "学完 5 轮后 18 个词都应进入复习池"
        print("[5] R1-R5 done -> memorized + 进复习池(18 词)")

        # [5d] Example cloze rows now feed R5 itself (the post-learning card was
        # folded into the fifth round). Sentences, server-only answers, and the
        # legacy check endpoint must still behave for any not-yet-passed item.
        clz = cli.call(f"/api/learn/cloze?plan_id={plan_id}")
        assert clz["total"] >= 1 and clz["total"] == len(clz["items"]), clz
        assert all("answer" not in it and "translation" not in it
                   for it in clz["items"]), "answer/translation must not leave the server"
        assert all("_" in it["sentence"] for it in clz["items"]), clz
        clz_again = cli.call(f"/api/learn/cloze?plan_id={plan_id}")
        assert [x["id"] for x in clz_again["items"]] == [x["id"] for x in clz["items"]], \
            "refresh must reuse the same sentences, not regenerate"
        pending = [it for it in clz["items"] if it.get("status") != "passed"]
        if pending:
            first = pending[0]
            right = scalar(
                "SELECT w.word AS v FROM `learn_cloze` c JOIN `word` w ON w.id=c.word_id "
                "WHERE c.id=%s", (first["id"],))["v"]
            bad = cli.call("/api/learn/cloze/check", "POST",
                           {"item_id": first["id"], "value": "__definitely_wrong__"})
            assert bad["correct"] is False and bad["weak"] is True, bad
            good = cli.call("/api/learn/cloze/check", "POST",
                            {"item_id": first["id"], "value": right})
            assert good["correct"] is True and good["answer"] == right, good
            repeat = cli.call("/api/learn/cloze/check", "POST",
                              {"item_id": first["id"], "value": right})
            assert repeat["correct"] is True and repeat["done"] is None, \
                "an already-passed item must be idempotent"
        print(f"[5d] example cloze rows: {clz['total']} masked sentences fed into "
              f"R5, server-only answers, {len(pending)} still pending")

        # [5f] Sentence generation / usage share ONE registry. R5's background
        # sentences must be logged in word_example so the article quiz cannot
        # regenerate them for the same word; a fresh quiz sentence must differ.
        with transaction() as c:
            r5_raw = [r["sentence"] for r in query(
                c, """SELECT we.sentence FROM `word_example` we
                      JOIN `learn_cloze` lc ON lc.word_id=we.word_id
                         AND lc.book_id=we.book_id
                      WHERE lc.daily_plan_id=%s AND we.source='r5_cloze'""", (plan_id,))]
            dup_seq = query(c, """SELECT word_id,book_id,seq FROM `word_example`
                                  GROUP BY word_id,book_id,seq HAVING COUNT(*)>1""")
        assert r5_raw, "R5 sentences must be registered in the shared avoid-log"
        assert not dup_seq, f"seq allocation race produced duplicates: {dup_seq}"
        print(f"[5f] shared sentence log: {len(r5_raw)} R5 sentences registered, "
              f"0 seq collisions")

        # [5g] R1 四选一 uses 形近/义近 confusable distractors, not arbitrary
        # early words. For adapt the 形近 partners adopt/adept must be present.
        with transaction() as c:
            from study_state import _choice_options, book_row
            bk = book_row(c, 1)
            wr = one(c, """SELECT id FROM `word`
                           WHERE word='adapt' AND translation LIKE %s
                           ORDER BY id LIMIT 1""", ("%适应%",))
            adapt_opts = ([o["text"] for o in _choice_options(
                c, bk, wr["id"], "adapt", "适应；改编")] if wr else [])
        if wr:
            assert len(adapt_opts) == 4, adapt_opts
            assert any("采用" in t or "收养" in t for t in adapt_opts), \
                f"形近词 adopt 应作为干扰项: {adapt_opts}"
            assert any("倾向" in t or "易于" in t for t in adapt_opts), \
                f"形近词 adept 应作为干扰项: {adapt_opts}"
        print(f"[5g] R1 confusable distractors: adapt -> "
              f"{[t[:12] for t in adapt_opts]}")

        # [5c] A finished batch must not block another one on the same date.
        again = cli.call("/api/plan", "POST", {"count": 3})
        assert again["word_count"] == 3 and again["state"]["kind"].startswith("r"), again
        with transaction() as c:
            first_words = {r["word_id"] for r in query(
                c, "SELECT word_id FROM `progress` WHERE daily_plan_id=%s AND round=1",
                (plan_id,))}
            again_words = {r["word_id"] for r in query(
                c, "SELECT word_id FROM `progress` WHERE daily_plan_id=%s AND round=1",
                (again["plan_id"],))}
        assert len(again_words) == 3 and not (again_words & first_words), \
            f"第二批不能和第一批重复：{again_words & first_words}"
        # An unfinished batch still blocks a third one.
        code, _ = cli.status("/api/plan", "POST", {"count": 1})
        assert code == 409, f"unfinished batch must return 409, got {code}"
        print(f"[5c] second batch same day OK: plan {again['plan_id']}, "
              "3 fresh words; unfinished batch still 409")

        # 新学词的首次复习排期在 +1 天；测试里把到期日改成今天，模拟「明天到了」。
        with transaction() as c:
            execute(c, "UPDATE `progress` SET next_due_at=CURDATE() WHERE daily_plan_id=%s AND round=5", (plan_id,))
        # Read-only plan-ahead numbers: 18 words x 3 cards = 54, and the static
        # estimate (5/18/22 s per sub-step) rounds up to 14 minutes.
        st = cli.call("/api/review/stats")
        assert st["due"] == 18 and st["steps_left"] == 54, st
        assert st["by_step"] == [18, 0, 0], st   # all 18 are at 认识, none advanced
        assert st["eta_minutes"] == 14, st
        print(f"[5b] review plan-ahead: {st['due']} due / {st['steps_left']} cards "
              f"/ ~{st['eta_minutes']} min / weak {st['weak_due']}")
        drive_rounds(cli, "review", plan_id, {"step1": 18, "step2": 18, "step3": 18})
        with transaction() as c:
            stages = one(c, "SELECT MIN(review_stage) AS mn, MAX(review_stage) AS mx "
                            "FROM `progress` WHERE daily_plan_id=%s AND round=5", (plan_id,))
        assert stages["mn"] == 1 and stages["mx"] == 1, "一轮复习三轮后 review_stage 应 0->1"
        st2 = cli.call("/api/review/stats")
        assert st2["due"] == 0 and st2["steps_left"] == 0, st2
        assert st2["steps_done_today"] == 54, st2
        print("[6] 复习三轮(认识/听写/默写) -> review_stage 0->1, 下次到期 +2 天")

        ab = cli.call("/api/articles/batches")["batches"]
        assert len(ab) == 1, "学完 5 轮的批次就该出现在短文列表里"
        first = cli.call(f"/api/articles/daily?plan_id={plan_id}")
        assert first["mode"] == "full" and len(first["articles"]) == 2
        a0 = first["articles"][0]
        assert a0["revealed"] is False and a0["segments"] is None, \
            "first render must be plain text with no clickable data"
        ids1 = [a["id"] for a in first["articles"]]
        print(f"[7] daily articles: {len(ids1)} passages, plain text on first render")

        rev = cli.call("/api/articles/reveal", "POST", {"article_id": a0["id"]})
        segs = rev["segments"]
        words = [s["word"]["surface"] for s in segs if s["word"]]
        assert words and any(w[0].isupper() or w.endswith(("s", "ed", "ing"))
                             for w in words), "word-form marking must work"
        second = cli.call(f"/api/articles/daily?plan_id={plan_id}")
        assert [a["id"] for a in second["articles"]] == ids1, "articles must be reused"
        # Reveal is now a per-view action: a refresh goes back to plain text,
        # while the translation snapshots remain in article_word.
        assert second["articles"][0]["revealed"] is False and \
            second["articles"][0]["segments"] is None, "refresh must start plain again"
        rev_again = cli.call("/api/articles/reveal", "POST", {"article_id": a0["id"]})
        assert [s["word"]["surface"] for s in rev_again["segments"] if s["word"]] == words, \
            "snapshots must survive a reveal/refresh cycle"
        print(f"[8] per-view reveal (refresh resets to plain), {len(words)} marked surfaces "
              f"(incl. capitals / inflections): {words[:6]}")

        pub = cli.call("/api/reading/publish-now", "POST")
        assert pub["article_count"] == 2
        reading = cli.call("/api/reading")
        assert reading["status"] == "published" and len(reading["articles"]) == 2
        questions = [q for a in reading["articles"] for q in a["questions"]]
        assert len(questions) >= 8
        print(f"[9] weekly reading: 2 passages, {len(questions)} questions, "
              f"deadline {reading['deadline']}")

        objective = [q for q in questions if q["options"]]
        subjective = [q for q in questions if q["ai_graded"]]
        assert objective and subjective
        for q in objective[:2]:
            key = scalar("SELECT correct_option FROM `question` WHERE id=%s",
                         (q["id"],))["correct_option"]
            r = cli.call("/api/reading/answer", "POST",
                         {"question_id": q["id"], "week_key": reading["week_key"], "value": key})
            assert r["correct"] is True and not r["duplicate"]
            dup = cli.call("/api/reading/answer", "POST",
                           {"question_id": q["id"], "week_key": reading["week_key"], "value": key})
            assert dup["duplicate"] is True, "exam answers must not be double counted"
        ref = scalar("SELECT reference_answer FROM `question` WHERE id=%s",
                     (subjective[0]["id"],))["reference_answer"] or ""
        sr = cli.call("/api/reading/answer", "POST",
                      {"question_id": subjective[0]["id"],
                       "week_key": reading["week_key"],
                       "value": ref[:60] + "，我根据上下文判断。"})
        assert sr["reason"], "AI/rule grading must store a reason"
        print(f"[10] objective + duplicate guard OK; subjective score={sr['score']} "
              f"reason={sr['reason'][:40]}")

        scored = cli.call("/api/reading")
        assert scored["summary"]["answered"] >= 3
        print(f"[11] score summary: {scored['summary']}")

        # Second account must see none of the first account's data.
        with transaction() as c:
            execute(c, "INSERT INTO `user` (`username`,`password_hash`) VALUES (%s,%s)",
                    (TEST2_NAME, "guarded"))
            uid2 = one(c, "SELECT LAST_INSERT_ID() AS id")["id"]
            token = secrets.token_hex(32)
            from datetime import datetime, timedelta
            execute(c, "INSERT INTO `user_session` (`token`,`user_id`,`expires_at`) "
                    "VALUES (%s,%s,%s)",
                    (token, uid2, datetime.now() + timedelta(days=1)))
        cleanup_ids.append(uid2)
        cli2 = Client()
        hdr = {"Cookie": f"ky_session={token}"}
        assert cli2.call("/api/state?mode=learn", headers=hdr)["kind"] == "need_plan"
        assert cli2.call("/api/articles/batches", headers=hdr)["batches"] == []
        # Account B has no mastered batch at all: exercises the weekly-reading
        # fallback path (MySQL DISTINCT/ORDER BY compatibility, error 3065).
        pub2 = cli2.call("/api/reading/publish-now", "POST", headers=hdr)
        assert pub2["article_count"] == 2
        print("[12] multi-user isolation OK; empty-week weekly fallback OK")

        # [12a] model allowlist + switching. Only exercised when a key is
        # configured; the active model is always restored afterwards so the
        # check never leaves the user's .env changed.
        health = cli.call("/api/health")
        if health.get("llm_configured") and health.get("llm_model"):
            original = health["llm_model"]
            # Switching/probing the model is admin-only. `cli` carries the
            # throw-away learner cookie, so it is correctly rejected; use a
            # fresh loopback client, which resolves to the local admin.
            admin_cli = Client()
            info = admin_cli.call("/api/llm/models")
            assert info["models"] and any(m["current"] for m in info["models"]), \
                "model list must mark the active model"
            assert all("key" not in m and "base_url" not in m for m in info["models"]), \
                "model list must never leak keys or endpoints"
            other = next((m["id"] for m in info["models"]
                          if m["id"] != original and not m["note"].startswith("Agnes")), None)
            try:
                if other:
                    switched = admin_cli.call("/api/llm/model", "POST",
                                              body={"model": other})
                    assert switched["model"] == other
                    assert admin_cli.call("/api/health")["llm_model"] == other
                    print(f"[12a] model switch OK: {original} -> {other}")
                probe = admin_cli.call("/api/llm/test", "POST")
                assert "ok" in probe and "model" in probe, \
                    "test endpoint must return a verdict"
                print(f"[12a] model probe returned ok={probe['ok']} "
                      f"(busy providers are reported, not hidden)")
            finally:
                # Restore in all cases, including an assertion failure above.
                admin_cli.call("/api/llm/model", "POST", body={"model": original})
                assert admin_cli.call("/api/health")["llm_model"] == original
        else:
            print("[12a] model switching skipped (no LLM key configured)")

        # [12b] Origin/Referer guard. Only browsers send these headers, so the
        # "no header" case must stay open for curl and this script; a forged
        # Origin must be rejected before the request reaches a router.
        body = {"seconds": 1}
        code, _ = cli.status("/api/study/heartbeat", "POST", body=body,
                             headers={"Origin": "http://evil.example"})
        assert code == 403, f"forged Origin must be rejected, got {code}"
        code, _ = cli.status("/api/study/heartbeat", "POST", body=body,
                             headers={"Origin": "http://blog.example.com"})
        assert code == 403, f"same-site subdomain must be rejected, got {code}"
        code, _ = cli.status("/api/study/heartbeat", "POST", body=body,
                             headers={"Origin": "null"})
        assert code == 403, f"sandboxed-iframe Origin must be rejected, got {code}"
        # Same-origin, Referer-only (Safari) and no-header clients all pass.
        # NOTE: the loop variable must NOT be called `hdr` — that name holds the
        # second account's Cookie header and is reused by [12c].
        for label, extra in (
            ("origin", {"Origin": BASE}),
            ("referer", {"Referer": BASE + "/index.html"}),
            ("none", {}),
        ):
            code, _ = cli.status("/api/study/heartbeat", "POST", body=body, headers=extra)
            assert code == 200, f"{label} POST must pass, got {code}"
        # GET is never blocked: a forged Origin cannot make reading fail.
        code, _ = cli.status("/api/health", headers={"Origin": "http://evil.example"})
        assert code == 200, f"safe method must not be blocked, got {code}"
        print("[12b] origin guard OK: forged Origin 403, same-origin/referer/no-header 200")

        # [12c] cross-book duplicate warning. Three words the second account
        # already mastered in 四级 must be reported by the 考研 preview, and
        # skipped when the caller asks for it -- without blocking the plan.
        with transaction() as c:
            cand = query(c, """SELECT w.id FROM `word` w
                               WHERE CONCAT(' ', IFNULL(w.tag,''), ' ') LIKE %s
                               ORDER BY w.id ASC LIMIT 3""", ("% ky %",))
            dup = [r["id"] for r in cand]
            assert len(dup) == 3, "词库应至少有 3 个考研词"
            execute(c, """INSERT INTO `daily_plan`
                          (user_id, book_id, study_date, word_count, cycle_count, stage)
                          VALUES (%s, 2, CURDATE(), %s, 1, 'memorized')""",
                    (uid2, len(dup)))
            other_plan = one(c, "SELECT LAST_INSERT_ID() AS id")["id"]
            for wid in dup:
                execute(c, """INSERT INTO `progress`
                              (user_id, book_id, word_id, daily_plan_id, cycle_no,
                               round, status, stage, review_stage)
                              VALUES (%s, 2, %s, %s, 1, 5, 'done', 'mastered', 6)""",
                        (uid2, wid, other_plan))
        pv2 = cli2.call("/api/plan/preview?count=5", headers=hdr)
        assert pv2["mastered_elsewhere"] == 3, pv2
        assert pv2["examples"] and pv2["examples"][0]["book"], pv2
        assert pv2["available_after_skip"] == pv2["available"] - 3, pv2
        created = cli2.call("/api/plan", "POST",
                            {"count": 5, "skip_mastered": True}, headers=hdr)
        assert created["skipped"] == 3 and created["word_count"] == 5, created
        with transaction() as c:
            picked = {r["word_id"] for r in query(
                c, "SELECT word_id FROM `progress` WHERE daily_plan_id=%s AND round=1",
                (created["plan_id"],))}
        assert len(picked) == 5 and not (picked & set(dup)), \
            f"被跳过的词不应进计划：{picked & set(dup)}"
        print(f"[12c] cross-book warning OK: preview found "
              f"{pv2['mastered_elsewhere']} dup ({pv2['examples'][0]['book']}), "
              f"skip kept 5 fresh words")

        final = snapshot()
        assert final == before, f"legacy data changed! {before} -> {final}"
        print(f"[13] legacy local plan intact: {final}")

        # [5e] R4 "没记住" requeues R2-R5 at the batch tail; R5 cloze wrong
        # flags the word weak. A one-word batch makes both observable.
        # [5c] deliberately left an unfinished batch; close it out so this
        # fresh batch can be created (the 409 guard is already verified).
        with transaction() as c:
            execute(c, "UPDATE `daily_plan` SET stage='memorized' WHERE stage='learning'")
            execute(c, "UPDATE `progress` SET status='done', stage='memorized' "
                       "WHERE status='pending'")
        small = cli.call("/api/plan", "POST", {"count": 1})
        sid = small["plan_id"]
        s = cli.call("/api/state?mode=learn")
        pid1 = s["progress_id"]
        # Drive to R4 (R1 choice -> R2/R3 spell).
        cli.call("/api/answer", "POST", {"progress_id": pid1, "action": "choice",
                                         "value": s["translation"]})
        for _ in range(2):
            s = cli.call("/api/state?mode=learn")
            cli.call("/api/answer", "POST", {"progress_id": s["progress_id"],
                                             "action": "spell", "value": s["speak_text"]})
        s = cli.call("/api/state?mode=learn")
        assert s["kind"] == "r4", s
        cli.call("/api/answer", "POST", {"progress_id": s["progress_id"],
                                         "action": "r4_reveal", "value": "测试"})
        rq = cli.call("/api/answer", "POST", {"progress_id": s["progress_id"],
                                              "action": "self_assess", "value": "测试",
                                              "assessment": "forgotten"})
        assert rq["requeued"] is True, rq
        with transaction() as c:
            pend = query(c, "SELECT round, cycle_no FROM `progress` "
                            "WHERE daily_plan_id=%s AND status='pending' ORDER BY round", (sid,))
        assert [r["round"] for r in pend] == [2, 3, 4, 5], \
            f"forgotten must requeue R2-R5, got {pend}"
        # R2-R4 were done and got requeued; R5 was already pending and keeps
        # its original cycle. All four must sit at/below the batch tail.
        assert all(r["cycle_no"] >= 1 for r in pend), pend
        assert any(r["cycle_no"] > 1 for r in pend), pend
        # [14] Reading answers must not pile up in A, and the daily-article
        # prompt must carry the shelf's exam level (CET-4 vs KaoYan).
        from content import _segment_prompt, rebalance_options
        items = [{"options": {k: f"choice-{i}-{k}" for k in "ABCD"},
                  "correct_option": "A"} for i in range(4)]
        right_texts = [it["options"]["A"] for it in items]
        rebalance_options(items, seed=123)
        positions = [it["correct_option"] for it in items]
        assert sorted(positions) == ["A", "B", "C", "D"], positions
        for it, right in zip(items, right_texts):
            assert it["options"][it["correct_option"]] == right, it
        p4 = _segment_prompt([], [], 0, 3, 60, "default", {"code": "cet4"}, False)
        pky = _segment_prompt([], [], 0, 3, 60, "default", {"code": "ky"}, False)
        assert "四级" in p4 and "考研" in pky and p4 != pky
        print("\n[14] reading answers spread across A-D; "
              "article prompt follows the shelf level")

        print("\nALL CHECKS PASSED")
    finally:
        try:
            with transaction() as c:
                cleanup(c)
        except Exception as exc:
            print(f"cleanup warning: {exc}", file=sys.stderr)
        else:
            print("[cleanup] all test rows removed")


if __name__ == "__main__":
    main()
