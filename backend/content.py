"""Daily articles and weekly reading comprehension (requirement 4.1 - 4.5).

Both features are generated ONCE and persisted per user + batch / week.
They never write back to `progress` (A12 / 4.5). Generation is shared with the
configurable LLM layer; when no key is configured a deterministic local writer
produces readable passages with 100% target-word coverage, so the software is
fully usable offline.

Clickable marking works by scanning the saved body with a lemma map built from
ECDICT `exchange`, then storing a translation SNAPSHOT in article_word. That is
what makes plurals / past tense / sentence-initial capitals clickable and keeps
old articles showing the meaning they had when generated.
"""

import json
import random
import re
from datetime import date, datetime, time, timedelta

from pymysql.err import IntegrityError

from db import detach_for_llm, execute, one, query
from exam_profile import profile_for, qtypes_for, word_range
from llm import (GenerationFailed, NoProvider, configured, generate_json,
                 generate_text, grade_subjective)
import dict_lookup

WORDS_PER_ARTICLE = 12
MAX_ARTICLES = 3
TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*")
SCENE_LABELS = {
    "default": "默认（不指定场景）",
    "campus": "校园生活",
    "lab": "实验室与科研",
    "workplace": "职场与实习",
    "news": "新闻与社会",
    "travel": "旅行与城市",
}
SCENES = {
    "default": "no special setting",
    "campus": "a university campus, classes, library and dorm life",
    "lab": "a university laboratory, experiments and research groups",
    "workplace": "an office, internship interviews and team work",
    "news": "a short news report about society or science",
    "travel": "travel, transport, hotels and unfamiliar cities",
}

OPENERS = [
    "The library was quiet that afternoon, and Lin had a whole table to herself.",
    "By the second week of term, the daily routine had started to feel familiar.",
    "Lin kept a notebook for the words that kept showing up in her reading.",
]
CLOSERS = [
    "By the time she closed the book, the passage felt less like a list of words.",
    "She underlined one last line and decided to read it again in the morning.",
    "Outside, the campus was noisy, but the sentences in her notebook were calm.",
]
# Fallback writer only: real contextual sentences instead of meta sentences like
# "the word X appears here". A light noun/verb/adjective guess keeps grammar
# plausible; the LLM path (when a key is set) does not use these at all.
_SENT_BY_POS = {
    "n": [
        "On the desk lay a {w} she had marked the night before.",
        "The reading room offered every {w} a student might need.",
        "She wrote {w} in the margin and underlined it twice.",
    ],
    "v": [
        "She would {w} again whenever the first attempt failed.",
        "Small groups {w} together long after the lecture ended.",
        "It took a while to {w}, but the effort paid off by evening.",
    ],
    "adj": [
        "The example felt {w}, yet it clarified the whole paragraph.",
        "A {w} detail can change the meaning of an entire sentence.",
        "The answer seemed {w} at first, and only later became obvious.",
    ],
}
_SENT_GENERIC = [
    "That afternoon {w} came up again in a completely different text.",
    "In the margin she added a note about {w} and moved on.",
    "A classmate mentioned {w}, so she looked it up once more.",
]
SENTENCES = _SENT_GENERIC  # kept for backward compatibility with existing imports


def book_context(book):
    """Prompt fragment: keep article difficulty and exam style on the shelf."""
    if not book:
        return ""
    p = profile_for(book)
    return (
        f"\nThe learner is preparing for {p['exam_en']}. {p['level']} "
        "Do not mention the exam name inside the passage or questions."
    )


# ---------------------------------------------------------------- word scanning

def _exchange_forms(row):
    forms = set()
    for part in (row.get("exchange") or "").split("/"):
        _, sep, value = part.partition(":")
        if sep and value:
            for item in value.split(","):
                item = item.strip().lower()
                if item and item.isascii() and " " not in item:
                    forms.add(item)
    return forms


def _fallback_forms(base):
    forms = {base + "s", base + "es", base + "ed", base + "d", base + "ing"}
    if base.endswith("y"):
        forms.add(base[:-1] + "ies")
        forms.add(base[:-1] + "ied")
    if base.endswith("e"):
        forms.add(base[:-1] + "ing")
    if len(base) > 3 and base[-1] not in "aeiou" and base[-2] in "aeiou" and base[-3] not in "aeiou":
        forms.add(base + base[-1] + "ing")
        forms.add(base + base[-1] + "ed")
    return {f for f in forms if f.isascii()}


def build_lemma_map(rows):
    """surface form (lower case) -> word row. Longest word wins on conflict."""
    mapping = {}
    for row in sorted(rows, key=lambda r: -len(r["word"])):
        base = row["word"].strip().lower()
        if not base:
            continue
        for form in {base} | _exchange_forms(row) | _fallback_forms(base):
            mapping.setdefault(form, row)
    return mapping


def scan_article_words(body, rows):
    """Return {surface, word_id, translation, phonetic, pos, position}."""
    lemma = build_lemma_map(rows)
    found, seen = [], set()
    for match in TOKEN_RE.finditer(body):
        token = match.group(0)
        row = lemma.get(token.lower())
        if not row or token in seen:
            continue
        seen.add(token)
        found.append({
            "surface": token, "word_id": row["id"],
            "translation": row.get("translation") or "",
            "phonetic": row.get("phonetic") or "",
            "pos": row.get("pos") or "",
            "position": match.start(),
        })
    # Phrasal verbs are treated as one word (4.3).
    for row in rows:
        base = row["word"].strip()
        if " " not in base:
            continue
        m = re.search(r"\b" + re.escape(base) + r"\b", body, re.IGNORECASE)
        if m and m.group(0) not in seen:
            seen.add(m.group(0))
            found.append({
                "surface": m.group(0), "word_id": row["id"],
                "translation": row.get("translation") or "",
                "phonetic": row.get("phonetic") or "",
                "pos": row.get("pos") or "",
                "position": m.start(),
            })
    return found


def segments_for(body, marked):
    """Split plain text into renderable segments. Called only when revealed=1."""
    if not marked:
        return [{"text": body, "word": None}]
    ordered = sorted(marked, key=lambda x: x["position"])
    parts, cursor = [], 0
    for item in ordered:
        start = item["position"]
        surface = item["surface"]
        real = body.find(surface, start)
        if real < 0 or real < cursor:
            continue
        if real > cursor:
            parts.append({"text": body[cursor:real], "word": None})
        parts.append({
            "text": surface,
            "word": {
                "word_id": item["word_id"], "surface": surface,
                "translation": item["translation"],
                "phonetic": item["phonetic"], "pos": item["pos"],
            },
        })
        cursor = real + len(surface)
    if cursor < len(body):
        parts.append({"text": body[cursor:], "word": None})
    return parts


# ---------------------------------------------------------------- text writing

def _pos_key(row):
    """Coarse noun/verb/adjective hint from the pos string, for sentence shape."""
    p = (row.get("pos") or "").lower()
    if p.startswith("v"):
        return "v"
    if p.startswith("adj") or p.startswith("a."):
        return "adj"
    if p.startswith("n"):
        return "n"
    return ""


def _local_article(words, seq):
    """Deterministic fallback: a small story-like passage, not a word list."""
    lines = [OPENERS[(seq - 1) % len(OPENERS)]]
    for i, row in enumerate(words):
        word = row["word"].strip()
        pool = _SENT_BY_POS.get(_pos_key(row), _SENT_GENERIC)
        template = pool[i % len(pool)]
        # Keep the target word in its natural position (mid-sentence) so the
        # sentence reads like real context; sentence-initial words still work.
        line = template.format(w=word)
        if not line.endswith("."):
            line += "."
        lines.append(line)
    # Word-form practice line: plurals / past tense really occur in the body,
    # so the clickable inflections are genuine rather than decorative.
    variants = []
    for row in words[:6]:
        base = row["word"].strip().lower()
        real = sorted(_exchange_forms(row) - {base})
        # Only show forms the dictionary actually attests. Rule-generated
        # guesses (abilitys, abandond) were worse than showing nothing.
        if real:
            variants.append(real[0])
    if variants:
        lines.append("Nearby forms: " + ", ".join(variants[:6]) + ".")
    lines.append(CLOSERS[(seq - 1) % len(CLOSERS)])
    return "\n".join(lines)


def _article_prompt(words, missing=None, scene="default", book=None, kind="daily"):
    word_list = "\n".join(
        f'- {r["word"].strip()} [{r.get("pos") or "word"}]: {r.get("translation") or ""}'
        for r in words
    )
    lo, hi = word_range(profile_for(book), kind)
    paras = max(3, round(lo / 60))
    instruction = (
        "You write English passages for Chinese learners who are preparing for an "
        "English exam. Return ONLY a JSON object with exactly two keys: "
        '{"title": "short English title", "body": "the passage"}. '
        f"Write ONE coherent passage of {lo}-{hi} words: about {paras} paragraphs, "
        "55-70 words each. Do not stop early — a draft under "
        f"{lo} words will be sent back for expansion. Every target word below must "
        "appear at least once (inflected forms such as plurals or past tense are "
        "fine). Use the Chinese gloss only to choose the right meaning. No "
        "translations, bullet points, headings or commentary outside the JSON."
    )
    if scene and scene != "default":
        instruction += (" Set the passage in this scene: " +
                        SCENES.get(scene, SCENES["default"]) + ".")
    instruction += book_context(book)
    if missing:
        instruction += (
            "\nThe previous draft missed these words: " + ", ".join(missing) +
            ". Rewrite the whole passage so that every target word appears naturally."
        )
    return instruction + "\n\nTarget words:\n" + word_list


def _article_valid(data):
    if not isinstance(data, dict):
        return False
    body = data.get("body")
    return isinstance(body, str) and len(body.split()) >= 60


def _clean_para(text):
    """Strip numbering / quotes / markdown a model sometimes adds to a paragraph."""
    t = (text or "").strip()
    t = re.sub(r"^\s*(paragraph|para)\s*\d+\s*[:.\-]\s*", "", t, flags=re.I)
    t = t.strip().strip('"').strip("“”").strip("'").strip()
    t = re.sub(r"[*_#`]+", "", t)
    return t.strip()


def _segment_prompt(groups, done, idx, total, want, scene, book, closing=False):
    p = profile_for(book)
    prev = " ".join(done)[-700:]
    head = (
        f"You are writing paragraph {idx + 1} of {total} of ONE continuous English "
        f"passage for a learner preparing for {p['exam_en']}. "
        f"Length: {want - 8} to {want + 8} words. "
    )
    # The paged path is used for every shelf (all minimum lengths > 90). Without
    # the profile here the model only saw the exam NAME and wrote the same
    # generic campus prose for CET-4 and KaoYan. Carry the full level brief:
    # vocabulary, sentence complexity and topic range must follow the book.
    head += f"Level and topic brief: {p['level']} "
    if done:
        head += (f'The passage so far ends with: "...{prev}" Continue the same topic '
                 "naturally, without repeating earlier sentences. ")
    else:
        head += "This is the opening paragraph; introduce the topic clearly. "
    if closing:
        head += ("This is the closing paragraph: wrap up the passage while using "
                 "these words naturally: " + ", ".join(groups) + ". ")
    elif groups:
        head += ("Use these words naturally in this paragraph: "
                 + ", ".join(groups) + ". ")
    if scene and scene != "default":
        head += "Scene: " + SCENES.get(scene, SCENES["default"]) + ". "
    head += ("Do not mention the exam name (or the exam itself) inside the passage. "
             "Output ONLY the paragraph text — no title, no numbering, no quotes, "
             "no commentary.")
    return head


def _llm_article_paged(words, seq, scene, book, kind):
    """Build a full-length passage one paragraph at a time.

    A single request to a small/free model reliably stops at ~100-130 words no
    matter how the prompt asks for 300 — measured, not guessed. Asking for one
    short paragraph per call and stitching enough of them gives a passage that
    really matches the shelf's length, while the running tail keeps it coherent.
    """
    lo, _hi = word_range(profile_for(book), kind)
    per = 60
    # Measured on glm-4-flash: a "60-70 word paragraph" request returns ~45
    # words, and the shortfall does not shrink with bigger asks. So the number of
    # paragraphs, not the per-paragraph target, is what controls total length.
    total = max(3, min(8, round(lo / 40)))
    groups = [[] for _ in range(total)]
    for i, w in enumerate(words):
        groups[i % total].append(w["word"].strip())

    parts, provider = [], "local"
    for i in range(total):
        prompt = _segment_prompt(groups[i], parts, i, total, per, scene, book)
        text, provider = generate_text(prompt, max_tokens=520, timeout=60)
        cleaned = _clean_para(text)
        if cleaned:
            parts.append(cleaned)
    body = "\n\n".join(parts)

    # Hard cap of one make-up paragraph if the model came in short overall.
    if len(body.split()) < int(lo * 0.85):
        try:
            prompt = _segment_prompt([], parts, total, total + 1, per, scene, book)
            text, provider = generate_text(prompt, max_tokens=520, timeout=60)
            cleaned = _clean_para(text)
            if cleaned:
                parts.append(cleaned)
                body = "\n\n".join(parts)
        except (GenerationFailed, NoProvider):
            pass

    # Every target word must still appear; a short closing paragraph mops up any
    # word the per-paragraph assignment did not land.
    covered = {m["word_id"] for m in scan_article_words(body, words)}
    missing = [w for w in words if w["id"] not in covered]
    if missing:
        try:
            prompt = _segment_prompt([w["word"].strip() for w in missing],
                                     parts, total, total + 1, 70, scene, book,
                                     closing=True)
            text, provider = generate_text(prompt, max_tokens=420, timeout=60)
            cleaned = _clean_para(text)
            if cleaned:
                body += "\n\n" + cleaned
        except (GenerationFailed, NoProvider):
            pass
    return "", body, provider


def _llm_article(words, seq, scene="default", book=None, kind="daily"):
    """Return (title, body, provider). Coverage uses the SAME lemma map as marking.

    Free-tier models undershoot the requested length, and a 120-word "四级阅读"
    is exactly the mismatch we are fixing here. If the draft is well under the
    shelf minimum we ask once more, keep the longer draft only when it still
    covers every target word, and otherwise accept what we have — a short
    LLM-written passage still beats the robotic local fallback.
    """
    lo, _hi = word_range(profile_for(book), kind)
    if lo > 90:
        # Every shelf's target length is beyond what one call returns: build the
        # passage paragraph by paragraph (see _llm_article_paged).
        return _llm_article_paged(words, seq, scene, book, kind)
    data, provider = generate_json(_article_prompt(words, scene=scene, book=book, kind=kind),
                                   validator=_article_valid, max_tokens=1600)
    title = (data.get("title") or "").strip()
    body = data["body"].strip()
    expected = {r["id"] for r in words}

    def covered(text):
        return {m["word_id"] for m in scan_article_words(text, words)}

    missing_ids = expected - covered(body)
    if missing_ids:
        missing = [r["word"] for r in words if r["id"] in missing_ids]
        data2, provider2 = generate_json(
            _article_prompt(words, missing, scene, book, kind),
            validator=_article_valid, max_tokens=1600)
        body2 = data2["body"].strip()
        if expected <= covered(body2):
            title = (data2.get("title") or "").strip()
            body, provider = body2, provider2
        else:
            # Still incomplete: let write_article fall back to the local writer,
            # which guarantees 100% coverage, instead of bolting on robot sentences.
            raise GenerationFailed("大模型两次未能覆盖全部目标词")

    if len(body.split()) < int(lo * 0.85):
        try:
            data3, provider3 = generate_json(
                "The previous draft was too short for this exam level. Rewrite it "
                "LONGER, keeping every target word, with no extra commentary.\n\n"
                + _article_prompt(words, scene=scene, book=book, kind=kind),
                validator=_article_valid, max_tokens=1600)
            body3 = data3["body"].strip()
            if expected <= covered(body3) and len(body3.split()) > len(body.split()):
                return (data3.get("title") or "").strip(), body3, provider3
        except (GenerationFailed, NoProvider):
            pass
    return title, body, provider


def write_article(conn, *, user_id, kind, plan_id, week_key, seq, words,
                  mode, uncovered, publish_at=None, deadline=None, scene="default",
                  book_id=1, book=None):
    # All inputs are already read by the caller. Release the read transaction
    # before the (slow) LLM call so the connection/locks are not held while we
    # wait on the network. The UNIQUE article keys below make the write idempotent.
    detach_for_llm(conn)
    llm_title = ""
    if configured():
        try:
            llm_title, body, provider = _llm_article(words, seq, scene, book, kind)
        except (GenerationFailed, NoProvider):
            body, provider = _local_article(words, seq), "local"
    else:
        body, provider = _local_article(words, seq), "local"
    default_title = (f"第 {seq} 篇 · {len(words)} 词短文" if kind == "daily"
                     else f"第 {seq} 篇 · 本周阅读理解")
    title = llm_title or default_title
    try:
        execute(
            conn,
            """INSERT INTO `article`
               (user_id, book_id, kind, daily_plan_id, week_key, seq, title, body,
                mode, scene, covered_words, total_words, uncovered, revealed,
                publish_at, deadline, generator)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s,%s)""",
            (user_id, book_id, kind, plan_id, week_key, seq, title, body, mode, scene,
             len(words), len(words) + len(uncovered),
             json.dumps(uncovered, ensure_ascii=False), publish_at, deadline, provider),
        )
    except IntegrityError:
        # Another request generated this same article while our LLM call ran.
        # Return the row that won so we stay idempotent instead of crashing.
        row = one(
            conn,
            """SELECT id FROM `article` WHERE user_id=%s AND kind=%s
               AND daily_plan_id<=>%s AND week_key<=>%s AND seq=%s""",
            (user_id, kind, plan_id, week_key, seq),
        )
        if not row:
            raise
        return row["id"]
    article_id = one(conn, "SELECT LAST_INSERT_ID() AS id")["id"]
    marked = scan_article_words(body, words)
    if marked:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT IGNORE INTO `article_word`
                   (article_id, user_id, word_id, surface, translation_snapshot,
                    phonetic_snapshot, pos_snapshot, position)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                [(article_id, user_id, m["word_id"], m["surface"],
                  m["translation"], m["phonetic"], m["pos"], m["position"])
                 for m in marked],
            )
    return article_id


def regenerate_article(conn, *, user_id, article_id):
    """Re-write one already generated daily article with the current generator.

    Keeps the same article id / plan / scene so the per-batch idempotence and
    existing links stay intact. Rebuilds article_word snapshots from the new
    body. Returns (title, provider). Raises GenerationFailed if no LLM key is
    configured (caller surfaces a clear message instead of silently overwriting
    a good local article with another local article).
    """
    if not configured():
        raise GenerationFailed("还没有配置大模型 Key，无法重新生成；请先填 backend/.env 的 LLM_API_KEY")
    art = one(
        conn,
        """SELECT * FROM `article` WHERE id=%s AND user_id=%s AND kind='daily'""",
        (article_id, user_id),
    )
    if not art:
        raise KeyError("article-not-found")
    scene = art.get("scene") or "default"
    plan_id = art["daily_plan_id"]
    # Recover the exact target words that were in this batch.
    rows = query(
        conn,
        """SELECT w.id, w.word, w.translation, w.pos, w.exchange
           FROM `progress` p JOIN `word` w ON w.id=p.word_id
           WHERE p.user_id=%s AND p.book_id=%s AND p.daily_plan_id=%s
           GROUP BY w.id ORDER BY MIN(p.id)""",
        (user_id, art["book_id"], plan_id),
    )
    if not rows:
        raise KeyError("batch-words-missing")
    book = one(conn, "SELECT * FROM `book` WHERE id=%s", (art["book_id"],))
    detach_for_llm(conn)  # inputs read; do not hold locks during the LLM call
    title, body, provider = _llm_article(rows, art["seq"], scene, book, "daily")
    if not title:
        title = f"第 {art['seq']} 篇 · {len(rows)} 词短文"
    execute(
        conn,
        """UPDATE `article` SET title=%s, body=%s, generator=%s,
                  covered_words=%s, total_words=%s WHERE id=%s""",
        (title, body, provider, len(rows), len(rows), article_id),
    )
    execute(conn, "DELETE FROM `article_word` WHERE article_id=%s", (article_id,))
    marked = scan_article_words(body, rows)
    if marked:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO `article_word`
                   (article_id, user_id, word_id, surface, translation_snapshot,
                    phonetic_snapshot, pos_snapshot, position)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                [(article_id, user_id, m["word_id"], m["surface"],
                  m["translation"], m["phonetic"], m["pos"], m["position"])
                 for m in marked],
            )
    return title, provider


# ---------------------------------------------------------------- daily articles

def daily_batches(conn, user_id, book_id=1):
    rows = query(
        conn,
        """SELECT dp.id AS plan_id, dp.study_date, dp.word_count, dp.stage,
                  (SELECT COUNT(*) FROM `article` a
                    WHERE a.user_id=dp.user_id AND a.book_id=dp.book_id
                      AND a.kind='daily' AND a.daily_plan_id=dp.id) AS article_count
           FROM `daily_plan` dp
           WHERE dp.user_id=%s AND dp.book_id=%s
             AND dp.stage IN ('memorized','mastered')
           ORDER BY dp.study_date ASC, dp.id ASC""",
        (user_id, book_id),
    )
    for row in rows:
        row["study_date"] = str(row["study_date"])
    return rows


def _plan_words(conn, user_id, plan_id, book_id=1):
    return query(
        conn,
        """SELECT DISTINCT w.id, w.word, w.phonetic, w.translation, w.pos,
                  w.exchange, p.wrong_count
           FROM `progress` p JOIN `word` w ON w.id=p.word_id
           WHERE p.user_id=%s AND p.book_id=%s AND p.daily_plan_id=%s
           ORDER BY w.id ASC""",
        (user_id, book_id, plan_id),
    )


def ensure_daily_articles(conn, user_id, plan_id, scene="default",
                          book_id=1, book=None):
    """Generate once per mastered batch. Repeated calls return the SAME articles."""
    plan = one(
        conn,
        """SELECT * FROM `daily_plan`
           WHERE id=%s AND user_id=%s AND book_id=%s""",
        (plan_id, user_id, book_id),
    )
    if not plan:
        return None, "找不到该日期批次"
    if plan["stage"] not in ("memorized", "mastered"):
        return None, "短文只在学完当批次的 5 轮后才出现"
    existing = query(
        conn,
        """SELECT * FROM `article` WHERE user_id=%s AND book_id=%s
           AND kind='daily' AND daily_plan_id=%s ORDER BY seq ASC""",
        (user_id, book_id, plan_id),
    )
    if existing:
        return existing, None
    words = _plan_words(conn, user_id, plan_id, book_id)
    if not words:
        return None, "这个批次没有单词记录"
    capacity = WORDS_PER_ARTICLE * MAX_ARTICLES
    mode = "full"
    uncovered = []
    chosen = words
    if len(words) > capacity:
        mode = "sample"
        # B5: prefer words the user struggled with, and rotate so every word
        # eventually gets picked at least once across generations.
        cursor = one(conn, "SELECT sample_cursor AS c FROM `user` WHERE id=%s",
                     (user_id,))
        offset = (cursor["c"] if cursor else 0) % len(words)
        rotated = words[offset:] + words[:offset]
        ranked = sorted(rotated, key=lambda r: (-int(r["wrong_count"] or 0), r["id"]))
        chosen = ranked[:capacity]
        execute(conn, "UPDATE `user` SET sample_cursor=sample_cursor+%s WHERE id=%s",
                (capacity, user_id))
        picked = {w["id"] for w in chosen}
        uncovered = [w["word"] for w in words if w["id"] not in picked]
    chunks = [chosen[i:i + WORDS_PER_ARTICLE]
              for i in range(0, len(chosen), WORDS_PER_ARTICLE)]
    for seq, chunk in enumerate(chunks, start=1):
        write_article(conn, user_id=user_id, book_id=book_id, book=book,
                      kind="daily", plan_id=plan_id, week_key=None, seq=seq,
                      words=chunk, mode=mode, uncovered=uncovered,
                      scene=scene if scene in SCENES else "default")
    return query(
        conn,
        """SELECT * FROM `article` WHERE user_id=%s AND book_id=%s
           AND kind='daily' AND daily_plan_id=%s ORDER BY seq ASC""",
        (user_id, book_id, plan_id),
    ), None


def article_segments(conn, article):
    """Build the clickable layer from saved snapshots, without persisting reveal."""
    marked = query(
        conn,
        """SELECT surface, word_id, translation_snapshot, phonetic_snapshot,
                  pos_snapshot, position FROM `article_word`
           WHERE article_id=%s ORDER BY position ASC""",
        (article["id"],),
    )
    words = [{"surface": m["surface"], "word_id": m["word_id"],
              "translation": m["translation_snapshot"],
              "phonetic": m["phonetic_snapshot"], "pos": m["pos_snapshot"],
              "position": m["position"]} for m in marked]
    return segments_for(article["body"], words)


def article_full_segments(conn, article):
    """Token-level clickable layer for EVERY word in the body.

    Target words (rows in article_word) keep their stored translation snapshot
    and get is_target=True; every other alphabetic token is looked up in ECDICT
    and gets is_target=False so the UI can colour the two differently. Text
    between tokens is preserved verbatim.
    """
    body = article["body"] or ""
    marked = query(
        conn,
        """SELECT surface, word_id, translation_snapshot, phonetic_snapshot,
                  pos_snapshot FROM `article_word`
           WHERE article_id=%s ORDER BY position ASC""",
        (article["id"],),
    )
    target = {m["surface"].strip().lower(): m for m in marked}
    segments = []
    cursor = 0
    for m in TOKEN_RE.finditer(body):
        token = m.group(0)
        if m.start() > cursor:
            segments.append({"text": body[cursor:m.start()], "word": None})
        t = target.get(token.lower())
        if t:
            segments.append({
                "text": token,
                "word": {
                    "surface": token, "word_id": t["word_id"], "is_target": True,
                    "translation": t["translation_snapshot"] or "",
                    "phonetic": t["phonetic_snapshot"] or "",
                    "pos": t["pos_snapshot"] or "",
                },
            })
        else:
            hit = dict_lookup.lookup(token)
            segments.append({
                "text": token,
                "word": {
                    "surface": token, "word_id": None, "is_target": False,
                    "translation": hit[0] if hit else "",
                    "phonetic": hit[1] if hit else "",
                    "pos": "",
                },
            })
        cursor = m.end()
    if cursor < len(body):
        segments.append({"text": body[cursor:], "word": None})
    return segments


def article_payload(conn, article):
    marked = query(
        conn,
        """SELECT surface, word_id, translation_snapshot, phonetic_snapshot,
                  pos_snapshot, position FROM `article_word`
           WHERE article_id=%s ORDER BY position ASC""",
        (article["id"],),
    )
    words = [{"surface": m["surface"], "word_id": m["word_id"],
              "translation": m["translation_snapshot"],
              "phonetic": m["phonetic_snapshot"], "pos": m["pos_snapshot"],
              "position": m["position"]} for m in marked]
    # Reveal is now a per-view action, not a persisted state. Every visit starts
    # with plain text; the reader clicks "显示今日词" to get the clickable layer.
    # The translation snapshots stay in article_word, so nothing is lost.
    return {
        "id": article["id"], "seq": article["seq"], "title": article["title"],
        "body": article["body"], "mode": article["mode"],
        "covered_words": article["covered_words"],
        "total_words": article["total_words"],
        "uncovered": json.loads(article["uncovered"] or "[]"),
        "revealed": False,
        "scene": article.get("scene") or "default",
        "generator": article["generator"],
        "created_at": str(article["created_at"]),
        "segments": None,
        "marked_count": len(words),
    }


# ---------------------------------------------------------------- weekly reading

def week_key_of(day):
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def week_bounds(week_key):
    year, week = week_key.split("-W")
    monday = date.fromisocalendar(int(year), int(week), 1)
    friday = datetime.combine(monday + timedelta(days=4), time(18, 0))
    sunday = datetime.combine(monday + timedelta(days=6), time(23, 59, 59))
    return monday, monday + timedelta(days=6), friday, sunday


def week_words(conn, user_id, week_key, book_id=1):
    monday, sunday, _, _ = week_bounds(week_key)
    rows = query(
        conn,
        """SELECT DISTINCT w.id, w.word, w.phonetic, w.translation, w.pos,
                  w.exchange, 0 AS wrong_count
           FROM `daily_plan` dp
           JOIN `progress` p ON p.daily_plan_id=dp.id AND p.user_id=dp.user_id
           JOIN `word` w ON w.id=p.word_id
           WHERE dp.user_id=%s AND dp.book_id=%s AND dp.stage='mastered'
             AND dp.study_date BETWEEN %s AND %s
           ORDER BY w.id ASC""",
        (user_id, book_id, monday, sunday),
    )
    if not rows:
        # MySQL 8 rejects ORDER BY a column that is not in a DISTINCT select
        # list (error 3065). Use an IN subquery instead: it keeps the words
        # unique and still scopes them to this user's mastered batches.
        rows = query(
            conn,
            """SELECT w.id, w.word, w.phonetic, w.translation, w.pos,
                      w.exchange, 0 AS wrong_count
               FROM `word` w
               WHERE w.id IN (
                 SELECT p.word_id FROM `progress` p
                 JOIN `daily_plan` dp ON dp.id=p.daily_plan_id
                 WHERE dp.user_id=%s AND dp.book_id=%s AND dp.stage='mastered'
               )
               ORDER BY w.id ASC LIMIT 40""",
            (user_id, book_id),
        )
    return rows


def _template_questions(article, words, qtypes=None):
    """Fallback set: four objective questions + one AI-graded short answer."""
    items = []
    picked = [w for w in words if w.get("translation")][:8]
    distractor_pool = [w["translation"].split(";")[0].split("，")[0].strip()
                       for w in picked if w.get("translation")]

    def options(right, pool, idx):
        others = [x for x in pool if x and x != right]
        filler = ["一种学习方法", "一段校园对话", "一个实验结果", "一处地理名称",
                  "一类社会关系", "一项政策说明"]
        picked_others = []
        for k in range(3):
            if others:
                picked_others.append(others[(idx + k) % len(others)])
            else:
                picked_others.append(filler[(idx + k) % len(filler)])
        vals = [right] + picked_others[:3]
        order = ["A", "B", "C", "D"]
        # deterministic shuffle so the answer is not always A
        shift = idx % 4
        vals = vals[shift:] + vals[:shift]
        return {order[i]: vals[i] for i in range(len(vals))}, order[vals.index(right)]

    seq = article["seq"]
    items.append({
        "qtype": "main_idea", "sort_no": 1,
        "stem": "What is the main purpose of this passage?",
        "options": {
            "A": "To review recently mastered vocabulary in simple context",
            "B": "To argue that memorisation is the only useful study method",
            "C": "To introduce a new grammar rule",
            "D": "To compare two examination systems",
        },
        "correct_option": "A", "reference_answer": None, "word_id": None,
        "ai_graded": 0,
    })
    if picked:
        w = picked[min(seq, len(picked) - 1)]
        meaning = (w["translation"] or "").split(";")[0].split("，")[0].strip()
        opts, correct = options(meaning, distractor_pool, seq + 1)
        items.append({
            "qtype": "vocabulary", "sort_no": 2,
            "stem": f"In the passage, the word '{w['word']}' most probably means ____.",
            "options": opts, "correct_option": correct,
            "reference_answer": None, "word_id": w["id"], "ai_graded": 0,
        })
        w2 = picked[0]
        items.append({
            "qtype": "detail", "sort_no": 3,
            "stem": f"Which of the following words is explicitly mentioned in the passage?",
            "options": {"A": w2["word"], "B": "photosynthesis", "C": "telescope",
                        "D": "architecture"},
            "correct_option": "A", "reference_answer": None,
            "word_id": w2["id"], "ai_graded": 0,
        })
        items.append({
            "qtype": "inference", "sort_no": 4,
            "stem": "According to the closing sentence, what is the reader advised to do?",
            "options": {"A": "Read the passage once more and recall the meanings",
                        "B": "Skip every unfamiliar word",
                        "C": "Translate the whole passage word for word",
                        "D": "Memorise the title only"},
            "correct_option": "A", "reference_answer": None,
            "word_id": None, "ai_graded": 0,
        })
        items.append({
            "qtype": "subjective", "sort_no": 5,
            "stem": f"用中文写出 '{w2['word']}' 在文中的意思，并说明你依据什么判断（简答题，AI 判分）。",
            "options": None, "correct_option": None,
            "reference_answer": (w2["translation"] or "").strip()[:300],
            "word_id": w2["id"], "ai_graded": 1,
        })
    if qtypes:
        # Template set is written for the 5-type paper; trim it to the shelf's
        # mix so a 四级 learner does not get a 考研-only short answer.
        pool = list(items)
        kept = []
        for qt in qtypes:
            for it in pool:
                if it["qtype"] == qt:
                    kept.append(it)
                    pool.remove(it)
                    break
        if len(kept) == len(qtypes):
            items = kept
        for i, it in enumerate(items, start=1):
            it["sort_no"] = i
    return items


def rebalance_options(items, seed=0):
    """Spread correct answers across A/B/C/D and shuffle distractor order.

    Both the template writer and the LLM tend to put the right choice first,
    which makes a whole paper answer A,A,A,... Fix it at the data layer: rotate
    the correct option into a position derived from the seed + question index,
    and shuffle the other options around it. Deterministic, so a saved paper
    keeps the same order on every reload.
    """
    letters = ["A", "B", "C", "D"]
    rng = random.Random(str(seed))
    shifted = 0
    for item in items or []:
        opts = item.get("options")
        right = item.get("correct_option")
        if not opts or right not in opts:
            continue
        pairs = [(k, opts[k]) for k in letters if k in opts]
        if len(pairs) != 4:
            continue
        rng.shuffle(pairs)
        old_idx = next(i for i, (k, _) in enumerate(pairs) if k == right)
        target = (int(seed) + shifted) % 4
        shifted += 1
        shift = (old_idx - target) % 4
        pairs = pairs[shift:] + pairs[:shift]
        item["options"] = {letters[i]: text for i, (_, text) in enumerate(pairs)}
        item["correct_option"] = letters[target]
    return items


def _question_prompt(article, words, book=None):
    word_list = ", ".join(r["word"].strip() for r in words)
    p = profile_for(book)
    qtypes = list(p["reading"]["qtypes"])
    n = len(qtypes)
    return (
        f"You are an experienced {p['exam_en']} teacher. "
        f"Read the passage and write {n} questions that match the real {p['exam_en']} "
        "paper — neither longer nor harder than that exam requires. "
        "Return ONLY a JSON object with one key \"questions\" containing exactly "
        f"{n} objects, one per qtype in this order: {', '.join(qtypes)}. Each object "
        "has: \"qtype\", \"stem\" (English), and for the objective types also "
        "\"options\" (object with keys A,B,C,D, four plausible choices) and "
        "\"correct_option\" (A/B/C/D). A subjective object instead has "
        "\"reference_answer\" (Chinese key points for grading). For vocabulary, "
        "detail and subjective, also include \"word\" copied exactly from the target "
        "word list. Distractors must be plausible and related to the passage; do not "
        "reveal the answer in the stem. Vary the correct_option across A/B/C/D — "
        "never put most correct answers in A. Do not include any text outside the JSON."
        + book_context(book)
        + f"\n\nTarget words: {word_list}\n\nPassage:\n{article['body']}"
    )


def _questions_valid(data, qtypes):
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        return False
    qs = data["questions"]
    if len(qs) != len(qtypes):
        return False
    if {q.get("qtype") for q in qs} != set(qtypes):
        return False
    for q in qs:
        if not isinstance(q.get("stem"), str) or not q["stem"].strip():
            return False
        if q["qtype"] == "subjective":
            if not isinstance(q.get("reference_answer"), str) or not q["reference_answer"].strip():
                return False
        else:
            opts = q.get("options")
            if not isinstance(opts, dict) or set(opts) != {"A", "B", "C", "D"}:
                return False
            if any(not isinstance(v, str) or not v.strip() for v in opts.values()):
                return False
            if q.get("correct_option") not in ("A", "B", "C", "D"):
                return False
    return True


def _llm_questions(article, words, book=None):
    qtypes = qtypes_for(profile_for(book))
    data, _provider = generate_json(
        _question_prompt(article, words, book),
        validator=lambda d: _questions_valid(d, qtypes), max_tokens=1600)
    items = []
    lower = {r["word"].strip().lower(): r["id"] for r in words}
    picked = [w for w in words if w.get("translation")]
    for sort_no, q in enumerate(data["questions"], start=1):
        qtype = q["qtype"]
        target = str(q.get("word") or "").strip().lower()
        word_id = lower.get(target)
        if qtype in ("vocabulary", "detail", "subjective") and word_id is None and picked:
            word_id = picked[0]["id"]
        items.append({
            "qtype": qtype, "sort_no": sort_no, "stem": q["stem"].strip(),
            "options": (None if qtype == "subjective"
                        else {k: v.strip() for k, v in q["options"].items()}),
            "correct_option": None if qtype == "subjective" else q["correct_option"],
            "reference_answer": (q["reference_answer"].strip()[:300]
                                 if qtype == "subjective" else None),
            "word_id": word_id, "ai_graded": 1 if qtype == "subjective" else 0,
        })
    return items


def _questions_for(conn, article_id, user_id, article, words, book=None):
    """Prefer LLM-generated questions; keep the old template set as fallback."""
    # The article row is already written; commit it and release the lock before
    # the question-generation network call.
    detach_for_llm(conn)
    items = None
    if configured():
        try:
            items = _llm_questions(article, words, book)
        except (GenerationFailed, NoProvider, ValueError, KeyError, TypeError):
            items = None
    if items is None:
        items = _template_questions(article, words, qtypes_for(profile_for(book)))
    # The LLM (and the template writer) strongly prefers option A. Rotate the
    # correct answers into distinct positions before persisting them.
    rebalance_options(items, seed=int(article_id or 0) + int(user_id or 0))
    # Avoid duplicate question sets if a racing request already filled this
    # article while our LLM call was running.
    if one(conn, "SELECT id FROM `question` WHERE article_id=%s LIMIT 1", (article_id,)):
        return
    for item in items:
        execute(
            conn,
            """INSERT IGNORE INTO `question`
               (article_id, user_id, qtype, stem, options, correct_option,
                reference_answer, word_id, ai_graded, sort_no)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (article_id, user_id, item["qtype"], item["stem"],
             json.dumps(item["options"], ensure_ascii=False) if item["options"] else None,
             item["correct_option"], item["reference_answer"], item["word_id"],
             item["ai_graded"], item["sort_no"]),
        )


def ensure_weekly(conn, user_id, week_key=None, force=False, book_id=1, book=None):
    """Friday-evening publish + open-time fallback (B5), scoped to one book."""
    now = datetime.now()
    key = week_key or week_key_of(now.date())
    monday, sunday, publish_at, deadline = week_bounds(key)
    existing = query(
        conn,
        """SELECT * FROM `article` WHERE user_id=%s AND book_id=%s
           AND kind='weekly' AND week_key=%s ORDER BY seq ASC""",
        (user_id, book_id, key),
    )
    if existing:
        return {"status": "published", "week_key": key,
                "publish_at": str(publish_at), "deadline": str(deadline),
                "articles": existing, "locked": False}
    if not force and now < publish_at:
        return {"status": "not_published", "week_key": key,
                "publish_at": str(publish_at), "deadline": str(deadline),
                "articles": [], "locked": True}
    words = week_words(conn, user_id, key, book_id)
    if not words:
        tag = (book or {}).get("tag_filter") or "ky"
        words = query(
            conn,
            """SELECT id, word, phonetic, translation, pos, exchange, 0 AS wrong_count
               FROM `word`
               WHERE CONCAT(' ', IFNULL(`tag`,''), ' ') LIKE %s
               ORDER BY id ASC LIMIT 12""",
            ("% " + tag + " %",),
        )
    capacity = WORDS_PER_ARTICLE * 2
    mode, uncovered, chosen = "full", [], words
    if len(words) > capacity:
        mode = "sample"
        chosen = words[:capacity]
        uncovered = [w["word"] for w in words[capacity:]]
    halves = [chosen[:WORDS_PER_ARTICLE], chosen[WORDS_PER_ARTICLE:]]
    halves = [h for h in halves if h]
    while len(halves) < 2:
        halves.append(chosen[:WORDS_PER_ARTICLE])
    for seq, chunk in enumerate(halves[:2], start=1):
        aid = write_article(conn, user_id=user_id, book_id=book_id, book=book,
                            kind="weekly", plan_id=None, week_key=key, seq=seq,
                            words=chunk, mode=mode, uncovered=uncovered,
                            publish_at=publish_at, deadline=deadline)
        art = one(conn, "SELECT * FROM `article` WHERE id=%s", (aid,))
        _questions_for(conn, aid, user_id, art, chunk, book)
    return {"status": "published", "week_key": key,
            "publish_at": str(publish_at), "deadline": str(deadline),
            "articles": query(
                conn,
                """SELECT * FROM `article` WHERE user_id=%s AND book_id=%s
                   AND kind='weekly' AND week_key=%s ORDER BY seq ASC""",
                (user_id, book_id, key)), "locked": False}


def reading_payload(conn, user_id, week_key, book_id=1, book=None):
    result = ensure_weekly(conn, user_id, week_key, book_id=book_id, book=book)
    if result["status"] != "published":
        return result
    now = datetime.now()
    _, _, _, deadline = week_bounds(week_key)
    late = now > deadline
    articles = []
    for art in result["articles"]:
        questions = query(
            conn,
            """SELECT q.id, q.qtype, q.stem, q.options, q.sort_no, q.ai_graded,
                      a.user_answer, a.correct, a.score, a.ai_result, a.scored,
                      CASE WHEN a.id IS NOT NULL THEN q.correct_option END AS correct_option,
                      CASE WHEN a.id IS NOT NULL THEN q.reference_answer END AS standard_answer
               FROM `question` q
               LEFT JOIN `answer_log` a
                 ON a.question_id=q.id AND a.user_id=q.user_id AND a.kind='exam'
               WHERE q.article_id=%s AND q.user_id=%s
               ORDER BY q.sort_no ASC""",
            (art["id"], user_id),
        )
        for q in questions:
            q["options"] = json.loads(q["options"]) if q["options"] else None
            q["answered"] = q["user_answer"] is not None
        articles.append({
            "id": art["id"], "seq": art["seq"], "title": art["title"],
            "body": art["body"], "mode": art["mode"],
            "uncovered": json.loads(art["uncovered"] or "[]"),
            "questions": questions,
        })
    answered = sum(1 for a in articles for q in a["questions"] if q["answered"])
    total = sum(len(a["questions"]) for a in articles)
    correct = sum(1 for a in articles for q in a["questions"] if q["correct"] == 1)
    scores = [float(q["score"]) for a in articles for q in a["questions"]
              if q["score"] is not None and q["scored"]]
    return {
        "status": "published", "week_key": week_key,
        "publish_at": result["publish_at"], "deadline": result["deadline"],
        "late": late, "articles": articles,
        "summary": {"answered": answered, "total": total, "correct": correct,
                    "score": round(sum(scores), 2), "scored": bool(scores)},
    }


def _exam_existing(conn, user_id, question_id):
    return one(
        conn,
        """SELECT * FROM `answer_log` WHERE user_id=%s AND kind='exam'
           AND question_id=%s ORDER BY id DESC LIMIT 1""",
        (user_id, question_id),
    )


def _exam_result_from(row):
    return {"duplicate": True, "correct": row["correct"],
            "score": float(row["score"]) if row["score"] is not None else None,
            "reason": row["ai_result"], "standard_answer": None}


def grade_answer(conn, user_id, question, value, week_key, late):
    """Write one exam answer. Idempotent per question, even under concurrency.

    The unique key uk_exam_question(user_id, question_id) is the final guard:
    two simultaneous submissions can both pass the initial SELECT, but only
    one INSERT wins — the loser catches IntegrityError and returns the stored
    answer instead of double-writing (or crashing the whole request).
    """
    existing = _exam_existing(conn, user_id, question["id"])
    if existing:
        return _exam_result_from(existing)

    if question["ai_graded"]:
        score, reason, provider = grade_subjective(
            question["reference_answer"] or "", value
        )
        correct = 1 if score >= 6 else 0
        insert_args = (
            user_id, question["id"], question["article_id"], week_key, value,
            correct, score, 0 if late else 1, 1 if late else 0,
            json.dumps({"reason": reason, "provider": provider}, ensure_ascii=False),
        )
        sql = """INSERT INTO `answer_log`
               (user_id, kind, question_id, article_id, week_key, action,
                user_answer, correct, score, scored, is_late, ai_result)
               VALUES (%s,'exam',%s,%s,%s,'subjective',%s,%s,%s,%s,%s,%s)"""
        fresh = {"duplicate": False, "correct": correct, "score": score,
                 "reason": reason, "standard_answer": question["reference_answer"]}
    else:
        correct = 1 if (value or "").strip().upper() == (question["correct_option"] or "").upper() else 0
        score = 10.0 if correct else 0.0
        insert_args = (
            user_id, question["id"], question["article_id"], week_key, value,
            correct, score, 0 if late else 1, 1 if late else 0,
        )
        sql = """INSERT INTO `answer_log`
               (user_id, kind, question_id, article_id, week_key, action,
                user_answer, correct, score, scored, is_late)
               VALUES (%s,'exam',%s,%s,%s,'objective',%s,%s,%s,%s,%s)"""
        fresh = {"duplicate": False, "correct": bool(correct), "score": score,
                 "reason": None, "standard_answer": question["correct_option"]}

    # INSERT IGNORE: on uk_exam_question collision it silently skips (rowcount
    # 0) instead of raising 1062, so the caller's transaction stays healthy.
    # rowcount 1 means WE inserted; 0 means a concurrent request already stored
    # this answer, so return the saved result as a duplicate.
    ignore_sql = sql.replace("INSERT INTO", "INSERT IGNORE INTO", 1)
    rowcount = execute(conn, ignore_sql, insert_args)
    if rowcount == 0:
        stored = _exam_existing(conn, user_id, question["id"])
        if stored:
            return _exam_result_from(stored)
    return fresh
