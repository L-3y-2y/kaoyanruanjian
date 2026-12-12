# 实现决策记录（v2 · 阶段 1～5 完整版）

> 需求文档 0.3 节列了一批「写到那一步再处理，都有默认」的实现细节。这里把本次实现**实际采用的默认**逐条写清楚，方便以后回看或改。
> 这些是**实现选择，不是需求变更**；凡涉及需求定义的，一律以 `docs/需求与设计骨架.md` 为准。

## 1. 本次做到哪一步

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| 0 / 5.0 | 环境准备：MySQL 8.0、`utf8mb4`、单库 `kaoyanruanjian`、`kaoyan_app` 单库授权、干净连接、`.env`、`.gitignore` | ✅ 已完成（在旧会话中） |
| 1 | R1→R2→R3 状态机、`speechSynthesis` 发音、进度不靠下标 | ✅ |
| 2 | FastAPI + MySQL、进度持久化、事务、接口契约、中文不乱码 | ✅ |
| 3 | 词库、每天自选 N（滑轴 1～100）、5 词小周期、学习 R1～R5 一次学完 | ✅ |
| 4 | 注册登录、密码哈希、多用户隔离、管理员词库维护 | ✅ |
| 5 | 每日短文、每周阅读、AI 判分、周五晚定时 | ✅ |

需求文档 9 张表全部落地，另加一张会话表。阶段 4 起每次启动执行**幂等增量迁移**（`db.ensure_columns` 查 `information_schema` 后只 `ADD COLUMN` / `MODIFY ... NULL`），从阶段 1～3 的旧库平滑升级，**没有 drop、truncate 或删行**。

## 2. 表（10 张 + 旧演示 3 张）

| 表 | 用途 |
| --- | --- |
| `user` | 账号；`password_hash` 存 pbkdf2；`sample_cursor` 轮转抽词 |
| `admin` | 管理员（`scripts/create_admin.py` 初始化） |
| `user_session` | 会话 token、过期时间、`is_admin` |
| `word` | 词库（`word` 唯一索引、`source` / `verified`、`exchange` 供词形还原） |
| `daily_plan` | 每日计划 = **日期批次本身**，不另加表 |
| `progress` | 每词每轮一条，含 `cycle_no` / `round` / `status` / `wrong_count` / `stage` / `review_round` / `review_stage` / `next_due_at` |
| `answer_log` | 学习答题 + 阅读答卷共用；`kind='word'|'exam'`，含 `score` / `scored` / `is_late` / `ai_result` / `question_id` / `week_key` |
| `article` | 每日短文 / 周阅读共用；`revealed` / `mode` / `uncovered` / `publish_at` / `deadline` / `generator` |
| `article_word` | 文章-词关联 + **当时的释义快照** |
| `question` | 阅读题目、选项 JSON、正确答案 / 参考答案、`ai_graded` |

`article` 的两个唯一键互补：`(user_id,kind,daily_plan_id,seq)` 约束每日短文（此时 `week_key` 为 NULL），`(user_id,kind,week_key,seq)` 约束周阅读（此时 `daily_plan_id` 为 NULL）。MySQL 唯一索引允许多个 NULL，正好各管一半，从数据库层保证「重复进入不重新生成」。

增量迁移把 `answer_log` 的 `word_id / daily_plan_id / progress_id / round` 放宽为 NULL —— 阅读答卷没有这些字段；**已有行的值全部保留**。旧演示项目的 `subjects / study_tasks / checkins` 三张表与本软件无关，仍不删除。

## 3. 进度模型

- 一个词在一个用户下的 **round 1～5 各一条记录**，唯一键 `(user_id, word_id, round)`；建计划时一次性插好，全部 `pending`。
- 学习态查 `status='pending'`（R1～R5 未走完），复习态查 `round=5 AND stage='memorized'` 且 `next_due_at` 到期，两个阶段天然不会串轮次。
- 「未掌握池」= `word` 中**从未出现在 `progress` 里的词**。进过任一批次的词不再被选，保证「同一个词不会落在两个日期组」。
- `daily_plan` 存两个独立时间戳：`memorized_at`（学完 5 轮）与 `mastered_at`（复习背熟）。**两级状态分开存、分别可查**，不是用一个布尔值糊过去；`stage` 只是它俩派生出的展示值。
- 一个日期批次 R1～R5 全完成后即写 `memorized_at` 并进复习池，不再有额外关卡。该词 6 个艾宾浩斯间隔全走完时写 `mastered_at`（背熟）。语境填空放在短文页，只做巩固，不改进度。

## 4. 取词顺序：按小周期循环

需求 0.1 表格写「R3 完成后回到 R1 开始下一个 5 词小周期」，1.2 的伪代码却写「round 最小、cycle_no 最小」。两者排序优先级不同，本次采用**小周期优先**：

```
ORDER BY cycle_no ASC, round ASC, id ASC
```

即：第 1 组的 5 个词先走完 R1 → 同组 R2 → 同组 R3，再进入第 2 组。这样一次只记 5 个词，符合「小周期」的初衷，也让「R3 后回到 R1 开始下一组」这句话成立。
若以后想改成「当天 N 个词先全部 R1、再全部 R2」，只需把 `backend/study_state.py` 里 `NEXT_ITEM_SQL` 这一处 `ORDER BY` 换成 `round ASC, cycle_no ASC`，**不用改表、不用改前端**。

## 5. 判分归一化

R2 / R3 / R5 比对英文拼写，前后统一处理：

1. 去首尾空白
2. 内部连续空白合并为一个空格
3. 忽略大小写
4. **保留连字符**（`well-known` 这类词本身带连字符，去掉反而判错）
5. 短语按整串比对，不拆词

R4 的汉语释义**不机器判分**：需求定的是「写完显示标准答案 → 用户自评」，所以只记录用户写了什么并返回词库主释义，判分权交给用户。

## 6. 答案出现 / 消失

- 答错时服务端返回 `answer`，前端在输入框下方显示正确单词。
- 用户在输入框里**开始重新输入的那个 `input` 事件**就清空答案，不用定时器。
- 刷新后答案状态不恢复（它是瞬时呈现状态，不是学习进度），符合「前端不缓存进度」。
- R1 点「陌生」会展开音标 + 释义，并把 `wrong_count + 1` 记进服务端；再点「认识」才算过。狂点「认识」不会留下陌生计数，但也不会被拦 —— 统计字段在，后续可加限制。

## 7. R4「没记住」

只写进 `answer_log.self_assessment` 并计入统计，**不改变本批次流程、不重排词、不触发重填**。需求 4.4 已经把 R4 定成自评，不是答错重填循环。

## 8. N 不被 5 整除

`cycle_no = (index // 5) + 1`，最后一组允许 1～4 个词，`cycle_count = ceil(N/5)`。N=18 → 4 组（5/5/5/3）。前端进度条按组显示，不假设每组都是 5。

## 9. 发音

浏览器 `speechSynthesis`，`lang='en-US'`，零依赖、不用 Key。前端封装成一个 `playWord(text)` 函数，以后换预下载音频 / 在线 TTS 只改这一处。**这只是代码组织方式，不是新增需求**。

## 10. 连接与事务

- 凭据只在 `backend/.env`，Python 侧用 `python-dotenv` 读取，永不进浏览器、不进 Git。
- 每次请求取一个连接，`autocommit=False`；`POST /api/answer` 与 `POST /api/plan` 显式 `begin / commit / rollback`。
- 自用小软件每次新建连接足够；并发上来后再换连接池，**不改业务代码**。
- 后端启动时自动执行 `backend/schema.sql`（全部 `CREATE TABLE IF NOT EXISTS`），重复启动安全。

## 11. 日期与字符集

- `study_date` 用 MySQL `DATE`，取值 `CURDATE()`（**服务端日期**），不用浏览器时间、不用带时区类型。
- 库 / 表一律 `utf8mb4`；后端连接显式 `charset='utf8mb4'`；中文释义、中文题干、中文提示都走这一条链路。
- 前端 `index.html` 声明 `<meta charset="utf-8">`，CSV 词库用 UTF-8 读取。

## 12. 词库

- 内置 `data/kaoyan_core_words.csv`（102 个高频样本）由 `scripts/seed_words.py` 导入。
- **已导入 ECDICT 官方 `ecdict.csv`（77 万词条）中 `tag` 含 `ky` 的 4,701 个考研词**，词库共 **4,803 词**。导入用 `INSERT IGNORE` + `word` 唯一索引，原有 102 词的 id 不变，已有 `progress.word_id` 引用不受影响。
- ECDICT 释义里的字面 `\n` 统一转成 `; `，方便前端显示与判分要点切分；`exchange` 原样保留供词形还原。
- ECDICT 导入的词 `verified=0`，需求 B1 要求的「按当年大纲抽查校验」仍需人工做；ECDICT 是社区整理，不是官方大纲原文。
- `data/ecdict.csv` 62 MB 已被 `.gitignore` 排除，不进仓库。

## 13. 前端形态

- Vue 3 + Vite，阶段 1 时是单组件；阶段 4/5 功能变多后拆成 **1 个外壳 + 6 个子组件**（`App.vue` + AuthPanel / LearnView / ReviewView / ArticlesView / ReadingView / AdminView）。仍**不上路由 / Pinia / UI 组件库**，页签就是外壳里的一个 ref，共享的刷新函数用 `provide/inject` 传下去 —— 没有引入全家桶。
- 开发期两端口：Vite `:5173` 把 `/api` 转发到 FastAPI `:8000`；交付期 `npm run build` 出 `dist/`，由 FastAPI 同源托管，一个端口 `:8000`（A4）。
- 前端所有状态来自服务端接口，只有「输入框内容、答案是否正显示、当前在哪个页签」这类纯 UI 状态留在组件里；`fetch` 统一带 `credentials:'include'`。

---

# 阶段 4 / 5 新增决策

## 14. 旧数据不丢：本机模式 + 首个注册继承

阶段 1～3 的进度挂在占位账号 `user_id=1` 下。直接加登录会把用户正在做的 10 词计划「锁」在一个没人能登录的账号里，所以：

- `LOCAL_MODE=1`（默认）时，**来自回环地址且没有会话 cookie 的请求落到 id=1**，打开网址照旧能用；非回环地址必须登录。设 `LOCAL_MODE=0` 可强制全局登录。
- 第一个真人账号注册时，在同一事务里把 id=1 的 `daily_plan / progress / answer_log / article / article_word / question` 整体改挂到新账号，并标记 `inherited_local_progress=true`。之后不再触发（用「除本次新账号外是否还有带密码的用户」判断）。
- `user_session` **不参与**迁移：占位账号没有会话，而 `admin` 表也可能有 id=1，误改会把管理员会话串到普通账号。
- 端到端自检脚本先插一个 guard 用户，确保测试注册不会触发继承；脚本前后各做一次老数据快照比对。

## 15. 密码与会话

- 标准库 `hashlib.pbkdf2_hmac('sha256', pwd, 16-byte salt, 200_000)`，格式 `pbkdf2_sha256$rounds$salt$hash`，比对用 `hmac.compare_digest`。不引第三方依赖，安全强度与文档说的 bcrypt/passlib 属同一档。列名固定 `password_hash`。
- 会话 token `secrets.token_hex(32)` 存 `user_session`，cookie `ky_session` 设 `HttpOnly / SameSite=Lax / 30 天 / path=/`。`resolve_user` 只从 cookie 取身份，**前端传任何 user_id 都不采信**。
- 越权与不存在统一返回 404，不泄露「这个 id 存在但不属于你」。本机模式仅放行 `127.0.0.1 / ::1 / localhost`。

## 16. 生成层：一个函数、两家兜底、离线可用

`llm.generate_text(prompt)` 是唯一调用入口，`generate_json(prompt, validator)` 在其上做 JSON 提取与一次修复重试；短文、阅读题目、主观题判分共用。主源与兜底源的 `base_url / model / api_key` 全从 `.env` 读，**不写死模型名**（需求 3.3 / B3）。实际配置建议主用智谱 `glm-4-flash`（永久免费、国内直连），Agnes 作兜底。

当前没配 Key：`configured()` 为 false，走**本地确定性生成器**——用句式模板把每个目标词写进一段可读英文，覆盖率天然 100%，短文与题目照常生成、照常可点、照常可判分。顶部状态条如实显示「本地生成」。配好 Key 后同一链路自动切到模型，并对返回结果做覆盖率校验，漏词自动补句。两家都失败会抛 `GenerationFailed` 并给明确重试提示，不会卡死界面。

> 这是本次唯一「功能在、但内容质感依赖外部 Key」的地方，README 已如实说明，不冒充接了大模型。

## 17. 每日短文：全放 / 抽词 / 揭示

- 只在 `daily_plan.stage IN ('memorized','mastered')`（学完 5 轮）后出现；`GET /api/articles/daily` 先查已有行，有就直接返回，**按钮和接口都不重新生成**。
- 每篇 12 词、最多 3 篇，容量 36 词。N≤36 → `mode='full'`；N>36 → `mode='sample'`，按 `wrong_count` 降序优先错得多的词，并用 `user.sample_cursor` 轮转起点，保证长期每个词都轮得到；`uncovered[]` 明确列出未收录词，`summary` 用文档 4.1 的措辞告知。
- **首次渲染纯文本**：`revealed=false` 时接口连 `segments` 都不返回（`null`），前端只输出 `{{ body }}`，无任何可点元素，目标词外观与其它词完全一致（A4）。
- 底部按钮「显示今日词」→ 按 `article_word` 把目标词包成 `segments`，点词显示**生成时存下的释义快照**（A3 / A6 / A7）。**揭示改为每次视图手动触发，不再 `UPDATE revealed` 落盘**：`article_payload` 恒返回 `revealed=false / segments=null`，刷新后回到纯文本，可再点按钮重新显示。释义快照常驻 `article_word`，三个月前点开仍是当时的意思（2026-11-20 按用户反馈调整：原来一点就永久高亮，用户要的是每次手动点亮）。
- 新增 `POST /api/articles/regenerate`：用当前大模型按原场景重写已生成的 daily 短文，保留 article id 与幂等语义，重建 `article_word` 快照；未配 Key 时返回 400 提示，不会用本地模板覆盖已有文章。用于把早期 local 模板生成的"硬凑句"文章升级为模型正文。
- 词形还原：用 ECDICT `exchange`（`s:/d:/p:/3:/i:` 等）+ 常见后缀规则建 `surface → word` 映射，再扫描正文 token。句首大写、复数、过去式、ing 都能点；含空格的短语动词按整体正则匹配（4.3）。本地正文里还专门有一行 `Word forms you may also meet: ...`，让变形**真实出现在正文**而不是只在映射表里。

## 18. 周次、发布与逾期

- 周次用 ISO 周 `YYYY-Www`，`date.fromisocalendar` 算周一～周日；`publish_at = 周五 18:00`，`deadline = 周日 23:59:59`。用 Python/MySQL 本地时间，不用带时区类型，避免跨天串批次。
- 后端 lifespan 起一个 daemon 线程，每 10 分钟检查一次是否该发布（`_publish_due_week`）；`GET /api/reading` 再做一次打开时兜底；`scripts/weekly_publish.py` 可另挂 Windows 计划任务。三条路都幂等。
- 本周词 = 本周内 `stage='mastered'` 的批次取并集；本周没有就用最近已掌握的批次兜底；2 篇放不下就抽词并列出未收录词。
- 逾期（`now > deadline`）仍可补做，`scored=0`、`is_late=1`，成绩汇总不计入（B5）。
- 「提前生成本周（试用）」是主动按钮，只生成本人那一周，方便周五 18:00 前体验；默认行为仍是定时发布。

## 19. 判分

- 客观四选一：`value.upper() == correct_option`，直接比对（B4）。**未作答前接口不下发 `correct_option` / `standard_answer`**，防止看答案。
- 简答题：走 `llm.grade_subjective`，配了 Key 就让模型返回 `{score, reason}`；没配或调用失败则按参考答案要点覆盖率 + 长度给分，理由写明命中几个要点。`answer_log.ai_result` 存 `{reason, provider}`。
- 每道题只记一次答卷，重复提交返回 `duplicate:true`，不重复计分。成绩按「用户 + 周次」聚合。
- 短文与阅读**全程不写 `progress`**，不改 `memorized_at` / `mastered_at`（4.5 最后一条）。

## 20. 管理员范围

`admin` 账号由 `scripts/create_admin.py` 交互创建，密码自己输、不回显、不明文存。管理员只有 `GET /api/admin/stats`、`GET/POST /api/admin/words|word` 三个词库接口，读不到别人的进度/答卷。
本机模式（`LOCAL_MODE=1` + 回环）视为完全可信，也放行这三个接口并出现「词库管理」页签，方便单机自用；一旦有真实账号登录，非管理员一律 403。

## 21. 本次交付的验证口径

`scripts/verify_full.py` 覆盖 13 项：老数据快照前后一致、注册/登录/Session、N=18 → 4 组 5/5/5/3、R1～R5 各 18 题、两级状态、短文幂等与首次纯文本、揭示持久与词形标注、周阅读 2 篇 10 题、客观判分 + 主观判分理由、防重复提交、成绩汇总、多用户隔离。测试数据全部落在临时账号下并在 `finally` 中删除；脚本用短连接查询避免 REPEATABLE READ 快照看不到 HTTP 事务新写入的行。

## 22. 后续增强（2026-11-20）

- 生成链：主源改推荐智谱 `glm-4-flash`（永久免费、国内直连），Agnes 作兜底；JSON 输出 + 词形还原覆盖率校验 + 漏词重写一次；周阅读题目由模型按正文一次生成，模板只作兜底；主观题判分带缓存。
- 场景化：`article.scene` 字段记录生成时的场景，已生成文章不重写，保持幂等。
- 语境完形：直接用 `article_word` 的释义快照在前端拼题，不新增表、不写 `progress`。
- 间隔复习：已由「可选增强」重构为内置的艾宾浩斯复习（见第 23 节）。
- 模型切换：界面只下发服务端 `LLM_MODEL_PRESETS` 白名单里的模型名，**Key 与 base_url 永不下发到浏览器**（守住 `llm.py` 的安全边界）。切换同时做三件事——改 `os.environ`（`_slot()` 每次调用都读，故下次生成立即生效、无需重启）、清判分缓存（换模型后旧缓存失效）、把 `LLM_MODEL=` 行写回 `.env`（重启后保持）。写回用逐行替换且加线程锁，Key 行与其他配置原样保留。另加 `POST /api/llm/test` 真发一句极简请求，把 HTTP 429 等真实错误直接显示出来，修掉「状态条显示已接、实际限流却静默回退」的误导。自检 `[12a]` 验证切换→探测→恢复闭环，跑完必恢复原模型。

## 23. 学习 / 复习重构（2026-11-22）

按用户拍板，把「学习」和「复习」彻底分开：

- **学习**：R1 认词 → R2 听音默写 → R3 看义默写 → R4 看词写义 → R5 看义默写，五轮在「学习」视图一次学完，走完即 `stage=memorized` 进复习池，并解锁每日短文（不再卡 mastered）。
- **复习**：真正的艾宾浩斯遗忘曲线，词级调度，间隔 1/2/4/7/15/30 天；每次复习走三轮（认不认识 → 听音默写 → 汉译英默写），三轮过 → `review_stage+1`，6 个间隔全过 → `mastered`；不认识/拼错 → 间隔归零、明天再来。
- **熟知按钮**：`POST /api/word/known` 一键把该词标背熟，跳过学习和复习。
- **数据**：`progress` 新增 `review_round`（当前间隔内子步 0/1/2）；删除旧的批次级复习接口（`/api/review-batches`、`/api/review/restart`、`/api/review/due`、`SMART_REVIEW`），新增 `/api/review/stats`。
- **迁移**：`scripts/migrate_ebbinghaus.py` 把历史批次未学完的词补齐进复习池，mastered 词保持。

## 24. 多书籍 + 情景式背词 A/B/C（2026-11-27）

**为什么按书隔离而不是全书共用**：approach 这类词同时带 `cet4/cet6/ky` 标签，若 progress 只有 `(user, word, round)` 唯一键，换书后进度会串，用户会遇到「选了四级书，词池里却混着考研学过的词」。用户拍板「每本书独立进度」，因此把唯一键扩成 `(user, book, word, round)`，`daily_plan` 的日唯一键扩成 `(user, book, date)`，周阅读文章唯一键扩成 `(user, kind, week_key, seq, book)`。老数据全部标 `book_id=1`，迁移脚本幂等无损。

**书籍是标签过滤，不是词条复制**：ECDICT 的 `tag` 本来就带多个考试标签，一个词天然属于多本书。`book.tag_filter` 存 `ky/cet4/cet6/gk`，取词用 `CONCAT(' ', tag, ' ') LIKE '% ky %'` 保证边界匹配；`INSERT IGNORE` 让新导入的词不覆盖已有词。词库从 4803 涨到 7395 属预期。

**四条生成链路的一致性**：短文、周阅读题目、AI 助教、练习卡都从 `user.current_book_id` 读考试类型并注入 prompt，做到「难度 + 词汇范围跟书走」。明确**不做**各考试专属题型（高考语法填空等）——那是二期。已生成的内容不因换书重写；已开的 AI 会话沿用建会话时的书，避免中途串味。

**语境填空的定位**：不单独做成学习后的关卡，而是并入已有的每日短文环节，形成「五轮学习 → 短文理解 → 语境填空 → 次日复习」一条记忆链。理由：短文中原有的语境题是四选一选中文义，属于被动识别；改成看句填英文单词才是主动提取，正好补上「看懂但想不起」的短板，也避免和五轮默写雷同。题目按 `(article, word, source)` 幂等生成，但**两类都不取原文句**：每句按当前书考试级别现写，并与该词历史句子做相似度去重，避免"刚读过原文又原句挖空"的复制感；接口只下发挖空句，不给翻译/词性等提示。答案只存 `article_cloze.answer`，接受原形或句中词形。判分写 `answer_log`，答错时置 `progress.cloze_wrong=1` 让次日复习优先安排，复习通过后清零——这是唯一写回 progress 的地方，不动五轮状态。图片联想方案已取消。周五定时任务只为「该书有 mastered 批次」的用户生成周阅读，避免每次启动为四本书盲生成浪费 LLM 额度。

## 25. 界面骨架改为「移动优先」（2026-11-28）

**为什么换骨架而不是换配色**：用户反馈页面单调。真正的问题是层级——原来所有模块都是同一张白卡、同一套靛蓝渐变，导航是顶部一排 chip，手机上要么挤成两行、要么横向溢出。对比四版框架（侧边栏应用 / 顶栏单栏 / 图标栏双栏 / 移动优先卡片流）后，用户选第 4 版，并要求整站统一。

**骨架规则**：
- **外壳** `560px` 居中（`--shell`），左右留白用 `--pad` 变量，`≤400px` 时降到 12px；正文基准 15px。这样手机上就是原生 app，桌面上是居中一列，不再为两套布局各写一遍样式。
- **导航改为底部 tab**：学习 / 复习 / 短文 / 阅读 / 我的，五个等宽、图标 + 文字、`复习` 带到期角标。原来顶部的「英语 AI」「词库管理」「管理后台」「书籍下拉」「深浅色」「账号」全部收进「我的」底部面板（`MoreSheet.vue`）——功能一个没少，但主屏只剩内容。
- **卡片体系**：圆角 20/14/10 三档（`--r-lg/md/sm`），卡片内边距 20px、间距 14px，阴影只做一层很淡的浮起；语境填空用 `--primary-soft` 底色直接和正文区分，不再靠虚线分隔。
- **进度可视化**：学习/复习的进度从细条改为环形（`conic-gradient` + `--pct`），与左侧轮次标签、右侧「熟知·跳过」同一行；单词 40px、汉语 26px、操作按钮最小高度 48px，`actions` 里的按钮等宽平分，拇指可及。
- **主题**：主色由靛蓝 `#4f5ef0` 换成珊瑚 `#ff6b4a`（深色模式 `#ff7a5c`），去掉 body 的径向渐变背景改为纯色 `--bg`，整体更平、更接近原生。

**代价与取舍**：删掉 `NavTabs.vue`，新增 `TabBar.vue` / `MoreSheet.vue`；`store` 增加 `moreOpen` 与 `openMore/closeMore`。桌面端不再有横向导航条，功能入口多了一次点击——换来的是手机上不再需要抽屉或横滑。

**验证**：用无头 Chrome（puppeteer-core）在 390×844 下逐页截图，确认 `scrollWidth === clientWidth`（无横向溢出）、五个 tab 全部可见、深浅两套主题可读；题库卡与语境填空区块单独截图核对。

## 26. 英语 AI 提到顶栏；管理端三版设计稿（2026-11-28）

**为什么把 AI 提到顶栏**：上一版把「英语 AI」收进「我的」面板，入口多了一次点击，用户反馈「一眼看不到、用不起来」。现在顶栏顺序为 `英语 AI`（珊瑚实心）→ `深色`（描边）→ 头像，AI 用主色实心、其余为描边，形成唯一的视觉焦点；`≤380px` 时只保留 ✦ 图标，避免挤压品牌区。

**顺带修掉的一处排版 bug**：`.notice` 原来是 `display:flex`，把「当前是 / **本机模式** / ，进度存在…」拆成三个 flex item，手机上读起来像断句错误。改为块级流式排版，`.score-chip` 单独成行。

**管理端**：现状是嵌在学员外壳里的一个 tab，与移动优先的骨架互相将就——桌面宽屏用不上、表格挤。`docs/admin-proposals.html` 给出三版独立形态（侧边栏控制台 / 顶栏+数据表 / 仪表盘优先），等用户选型后再落地；落地时按 `/admin` 独立路由 + 独立外壳实现，不复用底部 tab。

## 27. 管理端独立成页（`/admin` 侧边栏控制台）（2026-11-28）

**为什么独立**：管理端原本是学员外壳里的一个 tab，用的是 560px 移动优先的宽度——桌面上大量留白、表格挤成两行；而学员端为了容纳管理功能又背负了不该出现的入口。管理是低频、宽屏、多表格的事，两者混在一起只能互相将就。

**形态**（对比三版：侧边栏 / 顶栏+表格 / 仪表盘优先，用户选侧边栏）：
- 同一份 `dist` 产物，`GET /admin` 直接回 `index.html`，前端按 `location.pathname` 前缀决定挂哪套外壳。不额外维护第二个构建。
- 左侧 214px 固定深色栏（运营 / 内容 / 系统三组），主区宽屏铺开，KPI 四列、图表双列；`≤760px` 时侧栏压成顶部横向条，KPI 两列。
- 学员端底栏不再有管理项；本机模式下「我的」里的「管理控制台」直接跳 `/admin`。管理端的出口见第 29 节（右上角账号弹层：前往学员端 / 退出登录）。

**只做能带来动作的指标**（新增 `GET /api/admin/overview`、`GET /api/admin/learners`）：
- 今日活跃 / 今日答题 / 复习积压 / 语境正确率——四个数字各自对应一个动作（找掉队、看量、催复习、补错词）。语境样本 < 10 题时显示「—」和「样本不足」，不显示误导性的 0%。
- 逐日序列在服务端补齐空白天，否则「没人学的那天」会被柱状图挤掉，趋势失真。
- 错词 Top8 取 `answer_log kind='cloze' AND correct=0`，这是「认得但写不出」的直接证据，比笼统的错误率更能指导下一批短文。
- 学员表按最近活跃分 `stable`（≤1 天）/ `wobble`（2–3 天）/ `lost`（>3 天）/ `never`，并支持复制掉队名单——考研学生断 3 天基本就流失了。

**刻意没做**：审核队列、批量导入、审计日志目前没有对应接口，就不在界面上画空按钮；留作下一步（`docs/admin-proposals.html` 里画了形态，落地时再补后端）。

**删除**：`AdminConsole.vue`（内嵌版）与其在 `App.vue` 的分支。

## 28. 管理员登录后直接进 `/admin`；学员端不再渲染管理员（2026-11-28）

**用户反馈**：「不要从登入管理员后就直接显示图片这样，要直接进入管理端面板，并且管理员端不要学生端，就是不要学习和复习这一类的，只要管理端面板。」同时要求先退回上一版管理端的形态。

**上一次改动的问题**：我把「管理端只做管理」理解成了重做界面（压成三页、6px 圆角、12px 字号），方向对但走偏了——用户真正要的是**入口与边界**，不是换皮。已用 `git revert 96db97c` 退回上一版（`bdd87a4` 的侧边栏控制台：概览 / 学员 / 词库 / 模型），那一套保留，不再重做视觉。

**这次改的是三件事**：

1. **管理员登录 = 直接进管理端。** `onAuthDone` 里发现 `me.is_admin` 就 `location.replace('/admin')`；在 `/` 上检测到管理员身份也立刻送走（先渲染一句「正在进入管理端…」占位，避免闪一下空白）。原来会掉进学员端首页，而且因为本机账号 `local` 与管理员 `local` 的 id 都是 1，页面上还显示别人的「今天的 1 个词已学完」，极具误导性。
2. **管理端不再挂学员端任何一个组件。** `App.vue` 按 `adminMode` 分流成两棵互斥的树：管理端那棵只有 `AdminAuth`（未登录）或 `AdminShell`（已登录），没有 `TopBar`、`TabBar`、`AuthPanel`、`ChatPanel`、`MoreSheet`，也不会启动 `loadBooks` / `loadTodayStats` / 学习计时。原来虽然视觉上是管理端，但学员端的模态框与状态全在后台挂着。
3. **管理端有自己的登录页。** 未登录时看到的是 `admin/AdminAuth`（深色页 + 居中卡片，只调 `/api/auth/admin-login`），不再是学员端那个带「注册 / 本机模式提示」的登录框。非管理员误入时只有一句提示和「退出并重新登录」，没有任何通往学员端的链接。

**顺手修的**：管理端词库页复用学员端 `WordBank` 时，搜索框被 `.plan-row input { width:130px }` 挤成 130px、占位文字截断；四张统计卡还带学员端的 emoji 图标。改为在 `.adm-narrow` 作用域内收敛（去图标、字号 22px、搜索框自适应、卡片内边距 18px），不改学员端那一份。

**教训**：用户说「X 模块不要像 Y 模块」时，先问清楚是**内容边界**（不该出现哪些入口/功能）还是**视觉语言**（排版密度与配色）。这次两个都改了，但用户只想要前者的一半。

## 29. 管理员有独立学员身份；管理端出口是账号弹层（2026-11-28）

**用户反馈**：「退出登录到这个页面（学员端带登录/注册/管理员三页签的登录框），上面那个返回学生端不用本地，用管理员这个账号。」

**根因不是按钮，是 id 撞号。** `admin` 和 `user` 是两张表、各自 `AUTO_INCREMENT`，所以 `admin.id=1` 和 `user.id=1` 毫无关系。第 28 节把管理员挡在学员端之外，只是绕开了这个问题；一旦允许管理员进学员端，`current_user["id"]` 就指向同号的陌生学员，读写都会串。

**方案：给每个管理员一条影子学员行。**
- `admin.user_id` 指向 `user` 表里的一行；这行 `password_hash=''`（登录接口本来就拒绝空密码）、`shadow=1`（看板跳过）。
- 用户名固定 `#admin:<管理员名>`，`USERNAME_RE` 不含 `#`，所以真人既注册不到也登录不了它。
- `admin-login` 成功时 `_ensure_admin_student()` 按需建行并回填 `admin.user_id`；`db.ensure_columns()` 在启动迁移里给已有管理员补建，老库不用手工处理。
- `resolve_user()` 的管理员分支返回**影子行 id**（不是 admin id），所以学员端所有 `user_id` 读写自动落在管理员的私有空间里；`is_admin` 仍为 1，管理接口照旧。
- `GET /api/admin/overview` 的活跃/答题/积压/错词/各书人数都加了 `shadow=1` 排除，管理员自己背书不会污染运营看板；`/api/admin/learners`、`/api/admin/users` 本来就用 `password_hash<>''` 过滤，天然排除。

**出口：右上角账号弹层（`admin/AdminAccountMenu.vue`）**
- 胶囊按钮 = 头像 + 用户名 + 角色 + ▾，替换原来孤零零的「退出」。点外部或 Esc 关闭。
- **前往学员端**：保留登录态，`sessionStorage.ky-view-as='user'` 放行一次，直接进 `/`。管理员在学员端看到的学习数据是自己的影子行。
- **退出登录**：`logout()` 后跳 `/?auth=1`，学员端直接弹登录框（登录 / 注册 / 管理员三个页签）——这是用户指定的落点，比管理端那套独立登录页更好用。
- 本机模式（免登录）隐藏「退出登录」，只留前往学员端 + 一句「换账号去学员端『我的』」。
- `AdminAuth`（直接访问 `/admin` 且未登录时）保留，底部补「← 我是学员，去学员端登录」，同样落在 `/?auth=1`。

**没做的**：没有让影子行变成「能登录的学员号」——一个人两套密码只会更乱。管理员想正经背单词，去学员端注册一个普通账号即可，两边数据互不影响。

## 30. 难度、篇幅、题型都跟书架走（`exam_profile.py`）（2026-11-28）

**用户反馈**：「我现在用的是四级书籍，可是出的还是考研题。学生学什么书籍，AI 就出什么类型的题型和难度。」

**先核查，再动手**。查库结果证实：书 2/3/4 的周阅读文章全都 157-159 词，题目一律 5 道、类型一律 main_idea/detail/vocabulary/inference/subjective —— 四级和高考拿到的和考研是同一份卷子。原因是 `SYSTEM_PROMPT` 开头写死「面向中国考研学生 / 正在备考考研英语」，出题段落写死「贴合真实考研英语题型」和考研专属篇幅（350-450 词、小作文 100 词/大作文 160-200 词），后面那句英文 `CURRENT BOOK: ...` 压不过这么强的前置设定。`content.py` 的出题 prompt 同样是「5 道固定题型」+ 一句 exam 名，篇幅固定 120-160 词。

**改法：一个配置管所有提示词。** 新建 `backend/exam_profile.py`，按书（ky / cet4 / cet6 / gk）定义：考试中英文名、难度基准（句长、话题、词汇范围）、题型清单文案、短文与阅读的目标词数、阅读题的 qtype 组合。
- `chat.py`：`SYSTEM_PROMPT` 里的考研硬编码换成 `{{EXAM}}` / `{{LEVEL}}` / `{{PRACTICE_TYPES}}` 三个槽，`system_prompt(book)` 填入；练习卡 schema 的篇幅与题量也读 profile。
- `content.py`：文章 prompt 的词数、出题 prompt 的题型与数量都读 profile；`_questions_valid` 按 profile 校验题量与类型集合；本地兜底题目按 profile 裁剪（四级/高考不出「简答题 · AI 判分」）。
- 前端 `ChatPanel`：说明文字与快捷按钮改成「出{当前书籍}题」，去掉「大作文/小作文」这种考研术语，换成「写作练习」。

**排版：题型只取现有 5 个 enum 的子集**，没有动表结构。四级/高考 4 题（主旨/细节/推断/词义），六级/考研 5 题（多一道主观简答）。真正的专属题型（四级长篇阅读匹配、高考七选五）仍留二期。

**关键发现：模型不会照着字数要求写。** 实测 glm-4-flash：要求「300 词、5 段」，单次调用稳定输出 69-126 词，换成纯文本、换更大 max_tokens、加「不足会退回重写」都没用。所以字数不能靠提示词，只能靠**分页生成**：每段一次请求（70-85 词），把上一段结尾回送给模型接着写，**写一段数一段，够了就停**（至少 3 段，cap 6/8）——固定段数会一头撞短、或一头写超，自适应才稳。同一套办法用在了 `content._llm_article_paged` 和 `chat._paged_passage`。

**实测（glm-4-flash）**：

| 内容 | 目标 | 改前 | 改后 |
| --- | --- | --- | --- |
| 四级周阅读 | 280-330 词 / 4 题 | 158 词 / 5 题 | 296 词 / 4 题 |
| 高考周阅读 | 240-290 词 / 4 题 | 157 词 / 5 题 | 244 词 / 4 题 |
| 考研周阅读 | 350-420 词 / 5 题 | 158 词 / 5 题 | 438 词 / 5 题 |
| 四级每日短文 | 120-150 词 | 62-113 词 | 124 词 |
| 高考每日短文 | 100-130 词 | 62-113 词 | 113 词 |
| 四级阅读卡（AI 面板） | 280-330 词 | 123 词 | 296 词 |

**已知局限（如实记下）**：
- 历史文章不会自动改：短文可在短文页点「用大模型重新生成」；周阅读没有重生成入口，下一期起才按新规则。
- 分页生成把单篇耗时从约 5 秒拉到 15-30 秒（段数越多越久），前端有忙碌态。

**补：选词填空卡片也已改成分两步。** 原来卡片是一次性 JSON：让模型写一篇 200 词文章 *并且* 标出 10 个空，它永远选短的（四级实测 121 词，目标 180-230）。现在拆成两步：

1. 用 `_paged_passage(kind="cloze")` 先写出符合书架篇幅的文章（篇幅由 Python 控制，与模型无关）；
2. **Python 枚举可挖空的位置**（内容词、去掉停用词与缩写、词间距 ≥4），把带编号的词表交给模型，模型只返回「选第几号 + 中文解析」，最后由 `_mark_blanks` 在这些真实词位插入 `__1__`–`__10__`。

第 2 步为什么要 Python 定位置：最初让模型直接给单词（"copy the word verbatim"），它照样给词根（文中是 `comparing`，它选 `compare`），一次都匹配不上，卡片全落到单次兜底。现在模型只挑编号，选中即合法——不可能指到文外，也不可能两个空连在一起（词间距已保证），文本永不被改写。

**补二：位置虽然不固定，但原来会"全堆在开头"。** 有人问"挖空位置改由 Python 决定后是不是固定了"——不是，Python 只定候选池（一篇 213 词文章约 40-80 个候选），挑哪 10 个仍由模型决定，温度 0.4，两次生成的位置完全不同。但实测暴露了另一个问题：**提示词里写"均匀分布、不要挤在前半段"没用**，模型照样把 10 个空全塞进开头 60 词（一次实测：`结尾 155 个词里没有空`），连测三次有两次如此。

改法是给模型一个**结构性约束**，而不是再写一句更严厉的话：

- `_cloze_bands()` 把候选按位置切成 10 段（按列表下标切，因为候选本就是从左到右枚举的），提示词按 `[band 1] 1) … 2) …` 分组下发，要求"每段恰好取一个编号"；
- 判定只看**实际几何**：`_spread_problem()` 用随篇幅缩放的阈值——开篇/结尾各留 `ceil(1.5 × N/10)` 词的容忍、任意相邻两空之间不超过 `ceil(2.5 × N/10)` 词；通过就收，不管区段是否严格一对一。原因是反过来的：区段严格校验会误杀"跳了一段但整体仍均匀"的结果，白烧一次生成（实测第二次 10 个空里有 9 个落在正确区段、整体几何完全合格，却因为一段空缺被拒）；
- 不均匀才重试，且重试提示**点名**哪个区段空缺、哪个区段多了："Bands with no pick: 6. Bands with more than one pick: 10 (keep only one each)." ——"你上次格式不对"只会让它重掷，点名才叫修；
- 两次都不均匀就**用差一点的那份**，不丢卡：不均匀的空远好过整张卡退回单次生成。

实测（同一篇 213 词、46 个候选的文章，连续两次）：单次调用即为 `[12,31,45,66,71,97,115,140,159,196]` 与 `[12,31,45,66,84,123,140,150,176,202]`，33-36 秒，几何全部合格；自由提示词对照组的两次结果分别是"结尾 155 词无空"和"结尾 69 词无空"。

代价与残留：分段提示词更长，单次挑选 10-36 秒（内存池与网络都在抖）；`_spread_problem` 只管首尾与最大空档，**不管语义难度**（一句里两个空、专有名词被挖空仍可能发生）。

| 选词填空 | 目标 | 改前 | 改后 |
| --- | --- | --- | --- |
| 四级 | 180-230 词 / 10 空 | 121 词 | 202 词 / 10 空 |
| 高考 | 150-200 词 / 10 空 | 约 120 词 | 189 词 / 10 空 |
| 考研 | 180-240 词 / 10 空 | 约 130 词 | 222 词 / 10 空 |

仍未解决：高考卡片里的文章本身偶尔会出现 `sustainability`、`inadequacy` 这类超纲词——文章由模型写，`level` 只是提示，压不住词汇溢出。真要卡死得给每个书架配词表白名单做校验，属于二期。

## 31. 一次外部评审后的文档与工程债清理

一份外部评审（DeepSeek 通读 `docs/项目架构说明.md` + 代码）提出 20 条，逐条核查后的结论与处理如下。**结论：3 条是真正的文档硬伤，5 条是"文档没写清但其实做了"，其余是已知工程债。**

### 31.1 表数量：不是"选一个数字"，而是两个数字都对

文档出现 12 / 16 / 19 三个数。核查：
- `grep -c "CREATE TABLE" backend/schema.sql` → **16**，§5 表格也正好 16 行；
- `SHOW TABLES` → **21**，`GET /api/health` 的 `tables` 也是 21。

多出来的 5 张是早期设计的死表（`checkins`、`learn_cloze`、`study_tasks`、`subjects`、`word_scene`），全仓库 grep 不到引用。所以正确表述是 **16（schema 定义）/ 21（库里现存）**，文档统一按这个写，并加 `scripts/drop_legacy_tables.py`（默认 dry-run）供需要时清理。原文档那两个"12 张表"和标题"19 张表"都是笔误/陈旧值。

### 31.2 接口清单漏了正文详述过的接口

§8 用三段讲 `POST /api/chat/practice`，§11 的 AI 答疑分组却没有它。补的时候顺手把同样漏掉的 `GET /api/books`、`GET|POST /api/book/current`、`/api/study/*`、`/api/articles/cloze*`、`/api/admin/words`、`GET /admin` 一起补齐——这类"表格漏项"比数字错误更伤，因为读者会认为功能不存在。

### 31.3 组件目录漏了 PracticeCard.vue（还不止一个）

补 `PracticeCard.vue` 时发现 `TopBar.vue`、`ConfirmDialog.vue`、`admin/AdminAccountMenu.vue` 也没在树上，README 里甚至还留着早已删除的 `ScenarioView / AdminView`。两处目录已按实际 `ls` 重写。

### 31.4 `/api/auth/users` 与 `/api/admin/users` 并存 → 删掉前者

两个接口确实同时存在：`/api/auth/users` 只回 `id + username`，是极早期的实现；唯一调用方是 `scripts/verify_full.py` 里"普通账号枚举用户应返回 403"那条断言——**等于为了一个测试保留一个 API**。处理：删除 `auth.py` 的该路由，自检改打 `/api/admin/users`（它本来就 `password_hash<>''` 过滤影子行、字段更全）。现在管理员相关接口只有 `/api/admin/*` 一处。

### 31.5 评审说"没提 SameSite"，其实代码里是 `lax`

`auth.py:_set_cookie()` 一直是 `httponly=True, samesite="lax", secure=COOKIE_SECURE`。缺的是**文档**，不是防御。当时在 §9 补了三小段：CSRF 现状（SameSite=lax + JSON POST + 不放开 CORS，故无 CSRF token）、Session 生命周期（登录签发新的 256-bit 随机 token，不采信客户端标识 → 无会话固定；但不踢旧会话，多设备可并存）、限速实现（进程内字典，多 worker 失效）。当时确实承认"没有 Origin 校验"，这条后来按 §33 补成了代码，不再只是文档说明。

### 31.6 评审说"缺单元测试"，补了最小可跑的一套

`backend/tests/test_units.py`，22 个用例，`python backend/tests/test_units.py` 直接跑，**不引入 pytest**（项目 venv 里没有测试运行器，且要求"新克隆即可跑"）。覆盖：四本书画像的篇幅/题量排序、词形还原与覆盖率扫描、`_clean_para`、挖空候选的停用词与缩写过滤、`_mark_blanks` 的十个编号/切片完整性/拒绝九空·重复·相邻、`_cloze_picks_valid`、`_cloze_bands` 的非空覆盖、`_spread_problem` 的扎堆/首尾判负、`_spread_hint` 点名区段、`_cloze_picks` 在扎堆时改用重试结果、`_questions_valid` 的按书题量、`_card_valid` 拒绝过短正文。

它替代不了端到端自检（状态机与事务仍靠 `verify_full.py`），但能让"改一个纯函数就把覆盖率校验弄坏"这类事故在 1 秒内暴露。

### 31.7 明确不装的工程债

写进 `docs/项目架构说明.md` §15，不再含糊：`content.py` 1139 行仍是单文件（`main.py` 已按域拆到 `routers/`，见 §32）、启动时 `ensure_indexes` 会 ALTER、进程内限速、无 CI / Docker / LLM 全局额度、复习无每日上限（词级 `LIMIT 1` + `cloze_wrong` 优先）、同词跨书独立进度、覆盖率只保证"出现"不保证"用得自然"、题卡判分在浏览器（不防作弊）。

### 31.8 过期数字按 `wc -l` 重写

代码规模原写"后端 2700 / 前端 800 / 自检 530 ≈ 4800"，实测 **后端 5636 / 前端 4018 / scripts 768 ≈ 1 万**（现为 6199 / 4018 / 872，`verify_full.py` 加了 [12b] 后从 371 涨到 423）；`main.py 1668 → 93`（拆到 `routers/` 与 `study_state.py`，加 `security.py` 后现为 103）、`content.py 865 → 1139`、`chat.py 206 → 997`。同时把 `file:line` 一律改成符号名（`file:line` 三天就过期，评审第一眼就会判定"文档是假的"）。

## 32. 连接池 + 按域拆路由：先治卡，再治乱（2026-11-28）

### 32.1 用户的直觉是对的一半

用户问："main.py 不用拆开吗，回来不会越做越卡了吗？"——**拆文件不会让它变快**，但项目确实有会越用越卡的地方，只是不在行数上。先量化再动手：

| 度量 | 实测 |
| --- | --- |
| `import main` | 659–979 ms（几乎全部来自 fastapi/pymysql 依赖链，与 1668 行无关） |
| 单次 `connect()` | 18–49 ms（TCP + MySQL 认证） |
| `/api/health` | 平均 60.6 ms |
| `/api/state` | 平均 67.2 ms |

结论：卡在**每个请求新建一次数据库连接**，而且鉴权依赖 `resolve_user` 自己又建一次，最简单的只读接口也要付两次握手。

### 32.2 治法：固定大小连接池

`db.py` 增加 `ConnectionPool`（默认 16，`DB_POOL_SIZE` 可调），`transaction()` 与新增的 `reader()` 都从池里借：

- **不能重复借出**：先拿 `BoundedSemaphore` 名额、再取空闲连接，最多 `size` 个并发借出；
- **空闲连接可能已死**：`ping(reconnect=True)` 让 MySQL `wait_timeout` 掐掉的连接自动重建（`reconnected` 计数可见）；
- **不能带脏状态回池**：归还前 `rollback()`；rollback 抛错说明连接状态不可信，直接 `close()` 丢弃；
- **池满要报错不要雪崩**：等 15 秒（`DB_POOL_WAIT`）后抛"数据库连接池已满"，而不是继续开连接把 MySQL `max_connections` 打穿；
- **LLM 长调用仍占连接**：`chat/practice` 这类接口在事务里调模型 18–30 秒，池 16 意味着同时最多 16 个这类请求。这是已知约束（§15.6），彻底解决要把生成移出事务（读→commit→LLM→写），本轮没做。

`/api/health` 顺手瘦身：`COUNT(*) word` 与 `information_schema.tables` 统计加 30 秒缓存（前端顶栏在轮询），并暴露 `pool` 计数。

改后实测：`/api/health` 4.8 ms、`/api/books` 21.0 ms、`/api/pool` 14.5 ms、`/api/state` 13.6 ms、`/api/review/stats` 8.0 ms、`/api/study/today` 6.1 ms；20 并发 200 请求全部 200，p95 97 ms，`pool.opened=1 / reused=135`（一个连接被反复复用，没有连接数增长）。

### 32.3 拆分：只搬代码，路径一条不改

`main.py` 1668 → 93 行（加 `security.OriginGuard` 后现为 103 行），按域拆成：

- `study_state.py`：五轮状态机（取词 SQL、判定、跃迁、复习间隔），router 只调它；
- `scheduler.py`：周阅读发布线程，`start()/stop()` 交给 lifespan；
- `routers/core.py`、`study.py`、`articles.py`、`reading.py`、`admin.py`、`tutor.py`：各自 `APIRouter()`，路径前缀不变；
- `main.py` 只剩 lifespan、CORS、参数校验异常、`/admin` 与静态托管。

**验收方式**：拆分前后逐条比对 OpenAPI 路径集合（旧 38 条 + auth 5 条 = 43 条），结果完全一致；再对 19 个只读接口做 200 冒烟 + `POST /api/study/heartbeat` 写路径 + 15 个单测。

**踩到的坑**：`main.py` 里已有一个 `/api/pool` 路由函数叫 `pool`，`from db import pool` 被它覆盖，`/api/health` 报 `'function' object has no attribute 'stats'`——改成 `from db import pool as db_pool`。拆到 `routers/core.py` 后同名函数与导入不再冲突，但别名保留，避免下次再加路由时重犯。

---

## 33. 安全边界：五条建议里只有一条是该改代码的（2026-11-28）

有人建议补一段"安全边界补充说明"：SameSite、CSRF/Origin 校验、Session 轮换、限速多进程限制、DB 账号最小权限。逐条对着代码核实后，结论和这条建议的预设不一样——**五条里三条其实一直做到了，一条是刻意的设计取舍，只有 Origin 校验是真缺口**。

### 33.1 先核实，别照单认罪

| 建议条目 | 代码实际状态 | 结论 |
| --- | --- | --- |
| SameSite | `_set_cookie()` 一直是 `httponly=True, samesite="lax"`, `secure` 跟随 `COOKIE_SECURE` | 本就有，只是文档没写 |
| CSRF / Origin 校验 | CORS 只放行 `localhost:5173`，但完全没有 Origin/Referer 校验 | **真缺口，改代码** |
| Session 轮换 | 登录必签新 token（每次 `INSERT user_session`），但旧 token 不失效 | 措辞要精确，否则被反咬"有 fixation 漏洞" |
| 限速多进程 | 进程内 `dict` + 线程锁，5 次/60 秒/(IP+用户名) | 真实，但属部署约束 |
| DB 最小权限 | `SHOW GRANTS` 实证：只有 `kaoyanruanjian.*` 的 DML+DDL，无全局、无 `FILE/PROCESS/SUPER` | 本就有，只是文档没写 |

如果按建议原文把五条都写成"已知局限"，会把三个已经做到的优点写丢，还会因为"未做 Session 轮换"这种不实表述被反咬。文档按三栏写：**已经做到 / 刻意不做 / 本次补上**（`docs/项目架构说明.md` §9.1）。

### 33.2 顺带发现的真 bug：空值开关

`backend/.env` 里是 `ALLOW_LOCAL_ADMIN=`（空值），代码是：

```python
ALLOW_LOCAL_ADMIN = os.getenv("ALLOW_LOCAL_ADMIN", "1" if LOCAL_MODE else "0") != "0"
```

`os.getenv` 的默认值只在**变量不存在**时生效，空字符串是"存在且为空"，于是 `"" != "0"` → **True**。也就是说 `LOCAL_MODE=0`（强制登录）时，只要 `.env` 里留着这一行空的，本机回环请求仍然握有管理员权限。改成"空 = 未设"：

```python
_local_admin = os.getenv("ALLOW_LOCAL_ADMIN", "").strip()
ALLOW_LOCAL_ADMIN = (_local_admin != "0") if _local_admin else LOCAL_MODE
```

`.env` 与 `.env.example` 同时改成显式 `1`。这类 bug 光看文档发现不了，是核对代码时才撞出来的。

### 33.3 Origin 校验怎么做的

`backend/security.py`，纯 ASGI 中间件（不读 body、不建任务组，实测延迟在噪声内）。判定表：

| 客户端发来的头 | 处理 | 理由 |
| --- | --- | --- |
| 无 `Origin` 也无 `Referer` | 放行 | curl/自检/服务端调用不发这两个头，也没有可被利用的 Cookie |
| 有 `Origin` | host:port 必须白名单，否则 403 | 跨站表单与 `fetch` 一定带 `Origin` |
| 只有 `Referer` | 用 `Referer` 的 host:port 判 | Safari 同源 POST 有时只发 Referer |
| `Origin: null` | 403 | sandboxed iframe / `file://` 无可信 host |

白名单 = 请求自身 `Host` + `ALLOWED_ORIGINS`（默认 Vite 5173）+ 「请求来自回环则任意回环来源」。`X-Forwarded-Host` 默认**不信**（要 `TRUST_FORWARDED_HOST=1`）——客户端自己能发这个头，默认信任等于允许别人往白名单里塞域名。比较只看 host:port 不看 scheme。

三个刻意取舍：

- **只拦写操作**：`GET/HEAD/OPTIONS` 放行，配置写错也不会让学员读不了书；
- **不引 CSRF token**：白名单已覆盖同站子域这类 SameSite 盲区，token 要改前端每一个写请求、还要处理多标签页与刷新丢失；
- **`Host` 入白名单**：直接 IP、局域网、自定义域名都不用改配置，但反向代理必须透传 `Host`。

### 33.4 验收

- `test_units.py` 新增 3 个用例（`norm_netloc` 各种畸形输入、同站子域拒绝、`X-Forwarded-Host` 只取最后一跳），18/18 通过；
- `verify_full.py` 新增 [12b]：伪造 `Origin`（`evil.example` / `blog.example.com` / `null`）→ 403，同源 / 仅 `Referer` / 无头 → 200，`GET` 带伪造 `Origin` → 200；
- 手工 curl 复核同上，403 响应体 `{"detail": "跨站请求被拒绝"}` 且带 `x-blocked-by: origin-guard`，便于日志里区分是被拦还是业务报错。

**仍然不做的**：多 worker 共享限速（§9.1 ②）、登录踢旧会话、迁移账号与运行账号分离。这三条都有明确代价，写在文档里比塞进代码更诚实。

### 33.5 同一处后来撞出的隐性 bug：拒绝时没读 body

`OriginGuard` 拦住一个 POST 时直接回 403 就返回，**没有读请求体**。这在 curl 里看不出问题（拿得到 403），但客户端如果复用连接、或 body 稍大，服务端关闭时的 RST 会把 403 连同响应一起丢弃，客户端只看到 `ConnectionAbortedError: [WinError 10053] 你的主机中的软件中止了一个已建立的连接`——自检脚本就这样在 [12b] 的第三个 403 上崩过一次，而前两次是好的，属于最容易被当成"环境问题"忽略的那种偶发。

改法：`_reject()` 先把 body 读干净（上限 1 MB，防被超大 body 拖住）再回 403，并显式带 `connection: close`。验收：连续 20 次伪造 `Origin` 的 POST 全部拿到 403、0 次中断；200 KB body 的伪造请求也稳定返回 `403 {"detail": "跨站请求被拒绝"}`。

---

## 34. 复习优先级、剩余量估算、跨书去重（2026-11-28）

三个问题一起处理：一个事实核查（有没有优先级）、两个产品缺口（剩余量、跨书重复）、一条待办（难度）。

### 34.1 "昨天短文填空错了，今天会不会优先复习"——会，链路是三段

1. **标记**：`POST /api/articles/cloze/check` 答错时执行 `UPDATE progress SET cloze_wrong=cloze_wrong+1 WHERE ... AND round=5`（`routers/articles.py`）。
2. **排序**：`study_state.REVIEW_ITEM_SQL` 的第一排序键就是 `p.cloze_wrong DESC`，排在 `review_round ASC` 之前。
3. **清零**：`review_pass()` 在该词通过一个复习 stage 时把 `cloze_wrong` 置 0，所以优先级只持续到下次复习通过。

实测（本机库）：`absorb` 昨天短文填空答错 → `cloze_wrong=1`、`next_due_at=2026-11-29`，今天不在队列里，明天排第一；同一用户另外 11 个到期词 `cloze_wrong=0`，队首是 `abstract`（`review_round=1`）。这与设计一致。

三个边界必须说清楚，否则容易被误解成"错了就一定插队"：

- **只在到期词里排前**：`next_due_at <= CURDATE()` 是硬条件，答错不会把明天的词拉到今天；
- **只对 `round=5` 且 `stage='memorized'` 的词生效**：还在 R1–R5 的批次不参与复习（短文检测是巩固，不是关卡，不写回五轮状态）；
- **原来是 0/1 标记，现在改成计数**：错三次排在错一次前面（`cloze_wrong=LEAST(cloze_wrong+1, 9)`）。上限 9 是因为字段是 `TINYINT`，而待判分的题可以无限重试——真到第 127 次会把"答错"变成 500。

顺带把它做成可见的：复习卡右上角会显示「短文填空错过 · 优先」。优先级如果是黑盒，学习者只会觉得队列顺序奇怪。

### 34.2 剩余量与耗时：只读统计，不动流式

评审说"词级流式 `LIMIT 1` 合理，但缺今天还剩多少 / 预计多久刷完"。这个判断成立，所以只加只读聚合，不改取词方式——改成"一次取 50 个"会引入分页游标、跨设备同步、中途退出丢失位置等一堆问题，而收益只是数字好看。

`GET /api/review/stats` 新增：`steps_left` / `by_step` / `steps_done_today` / `weak_due` / `eta_minutes`。

**关键口径：按"卡"算，不按"词"算。** 一个词要过 3 张卡；已经过了"认识"的只需 2 张，过了"听写"的只需 1 张。如果按词数报"还剩 18 个词"，学习者过了 12 张卡后数字仍是 18，会觉得进度是假的。公式：

```
steps_left = s1*3 + s2*2 + s3*1
eta_seconds = s1*(5+18+22) + s2*(18+22) + s3*22
```

`eta` 用固定 5/18/22 秒每张卡，不叫"实测"——没有埋点，写"约"就够了。第一次实现时把 `steps_left` 写成 `s1+s2+s3`，自检里 `[5b]` 直接抓到（期望 54，实际 18），这就是把估算写进断言的价值。

### 34.3 跨书去重：先预览，再由用户决定

`progress` 唯一键是 `(user_id, book_id, word_id, round)`，同一个词在四本书里各走一遍。合并进度不行（会毁掉每本书的难度节奏），自动跳过也不行（"我就想再背一遍"没法表达）。所以做成"告知 + 可选"：

- `GET /api/plan/preview?count=N`：只读。取**按当前规则真正会选中的那 N 个词**（不是全池抽样，否则会把比例说大），查它们在别的书里是否 `mastered`，返回 `mastered_elsewhere`、最多 5 个例子（词 + 书名）、`available_after_skip`；
- `POST /api/plan` 新增 `skip_mastered`（默认 `false`，行为与旧版一致）：为真时用 `NOT EXISTS (... book_id<>当前书 AND stage='mastered')` 过滤；跳过之后不足 N 会明确报错，而不是默默少建；
- 前端在滑轴下方给一行"这 N 个词里有 K 个已在《四级词汇》背熟——跳过它们"的勾选，勾上后滑轴上限同步收缩。

### 34.4 难度：先测量，再决定要不要设门槛

"覆盖率只保证出现，不保证自然"是承认过的。补之前先用 ECDICT 的 `bnc`/`frq` 对 42 篇存量文章做了一次摸底（含改造前生成的，只作基线）：

| 书架 | 词数 | 非本册词占比 | 低频词（>10k 或无语料词频）占比 |
| --- | --- | --- | --- |
| 考研 | 2734 | 74.4% | 7.7% |
| 四级 | 1357 | 78.9% | 8.4% |
| 六级 | 318 | 84.9% | 7.8% |
| 高考 | 632 | 26.6% | 15.5% |

结论有两条：

1. **"非本册占比"是错指标**。短文要用大量功能词与常识词串句子，74% 很正常；拿它设门槛只会把生成逼成"读不懂的堆词"。
2. **"低频词占比"才是信号**。高考 15.5% 正好对应"高考卡片偶出超纲词"，而考研 7.7% 在可接受范围。

所以下一步应该是抽检脚本（读 CSV 的 `bnc`/`frq`，按书设阈值如考研 8% / 高考 5%），跑在离线抽检或生成后校验，而不是让模型在 prompt 里"注意别超纲"——后者已经证明不可靠。本轮**没有动生成链路**，先把基线量化出来，避免拿感觉改阈值。

---

## 35. 发音可见性、R1 核对卡、同日多批次（2026-12-04）

三个反馈一起处理，共同点是"别让用户面对一个没有反馈的黑盒"。

### 35.1 发音：先修链路，不先接在线 TTS

原实现只有 `api.js` 的 `playWord()`：`cancel()` 紧跟 `speak()`、不挑 voice、没有 `onerror`。Chromium 在 voices 异步加载完成前会把 `en-US` 落到默认语音上，系统没装英文包时则彻底无声，而按钮毫无变化——用户报"听不到"时无法区分是浏览器 bug 还是缺语音包。

先选纯前端加固（方案 A）而不是接在线 TTS：

- 模块导入时先调一次 `getVoices()` 预热；每次播放重新读取列表，显式挑 `en-US`/`en-GB` 且优先 `localService` 的语音；
- **只在真的有东西在播时才 `cancel()`**，并延后一帧再 `speak()`——同一 tick 里 cancel+speak 会被 Chromium 丢掉；
- 播前 `speech.paused` 时 `resume()`（Chrome 后台 15 秒后会挂起引擎）；
- `onstart/onend/onerror` 加 2.5 秒启动看门狗与 15 秒结束看门狗；五个页面的发音按钮都接到同一套状态回调，失败显示"本机没有英文语音包"等具体原因。

这不能让没装语音包的机器出声，但能把"静默失败"变成"可自助排查"。是否叠加在线 TTS（方案 B/C）留到有明确反馈后再定——现在没有证据表明是全员缺语音包。

### 35.2 R1「认识」：进度先提交，界面先停住

用户点"认识"却没看到汉语，原因是 `_answer_learn` 的 r1+known 分支直接 `require_mark_done()` + `advance_state()`，前端立刻 `applyState()` 换词。两种改法：

1. 后端加 `r1_continue` action，不推进直到用户点继续；
2. **进度照常推进，返回结果加 `stay_on_card: true`，前端暂存 `pendingNext` 并展开答案**，点「下一个词」再切换。

选 2：状态机不用多一个中间态，刷新后停在下一词符合"进度已推进"的语义；确认卡只是展示层，不承担事务。复习页的"认识"不在本次范围——用户明确说的是第一轮。

### 35.3 同日第二批：唯一键是真正的拦路石

第一版只把 `/api/plan` 的 409 条件从"当天有任意 plan"改成"有未完成的 plan"，`verify_full.py` 的 `[5c]` 立刻抓到 MySQL `1062 Duplicate entry ... for key uk_user_book_date`。**业务校验改了，数据库约束没改，等于没改。**

处理方式：`db.py` 启动时把 `uk_user_book_date` 降级为普通索引 `idx_user_book_date`（`_demote_unique()` 幂等），`schema.sql` 新库直接声明普通索引；`_learn_plan()` 仍优先取最新的 `stage='learning'` 批次，老批次留在库里继续供复习队列使用。`pool_size()` 用 `NOT EXISTS progress` 判定未学池，所以第二批不会选到第一批的词——`[5c]` 断言了两批词集不相交，未完成批次仍返回 409。

不设当日总量上限：用户没要求，且每次追加都要重新滑轴点确认，不存在误触刷量的路径。

---

## 36. 例句填空回到学习完成卡片（2026-12-04）

例句填空这条线走过四轮：c15f3ee 首次加在学习完成卡片 → fa4f54f 改成今日必经关卡 → a786af2 并入短文 → 现在用户要求"五轮学习后再加上"，落点回到完成卡片。

### 36.1 复用遗留表，不另起炉灶

`fa4f54f` 建的 `learn_cloze` 表在 a786af2 后被当作死表（文档 §29 因此写"16 定义 / 21 现存"），但表还在库里且数据为空，列名是 `daily_plan_id`。两个选择：新建一张 `example_cloze` 表，或复用老表。选后者：`schema.sql` 恢复老表定义（原列名、原索引名），代码全部按 `daily_plan_id` 写，现有安装零迁移。

代价是 `scripts/drop_legacy_tables.py` 的 `LEGACY` 名单必须同步删掉 `learn_cloze`——否则用户跑清理会把正在用的表删了。这是复用遗留表最容易漏掉的一步，已在脚本头部写明。

### 36.2 与文章页语境填空保持同一套护栏

新接口 `GET/POST /api/learn/cloze` 不另写生成与判分：`scenario.build_items()` 现写新句并挖空，`word_forms()` 接受词形变化，`cloze_wrong=LEAST(+1,9)` 标记薄弱词驱动次日复习，答案留在服务端不下发、翻译也不下发（延续 6fa8c60"不给中文提示"的决定）。LLM 生成放在事务外，和文章页一样避免长调用占池连接。

用 `daily_plan_id` 而不是"最近一批"来取词，是为了和同日多批次共存：第二批建好后 state 会切到 r1，第一批的例句填空仍按自己的 plan_id 可取、可答。

### 36.3 自检抓到的两次 500

`verify_full.py` 的 `[5d]` 抓到两处：表列名不匹配（`plan_id` vs `daily_plan_id`），以及 `SELECT DISTINCT` 的 `ORDER BY p.word_id` 列不在 SELECT 列表里——MySQL 8 严格模式直接拒绝（`3065`）。改成 `ORDER BY word_id`（别名在 SELECT 列表内）即可。这类错误单测和 py_compile 都发现不了，必须跑真库端到端。

---

## 37. 五轮重设计：从「重复默写」到「五种认知动作」（2026-12-11）

用户反馈「五轮有点单调或者说有点问题」。查代码印证：R3 与 R5 后端共用 `r in (2,3,5)` 的 `spell` 分支，前端只是换了句提示文案 —— 连着做两遍「看汉语拼英文」；R4 的自评代码里只有 `log_answer`，界面明写「没记住只做标记，不改变流程」，点了等于没点；五轮全是孤立词卡，直到学完才单独做语境填空。

### 37.1 R1 从自评改成四选一

「认识/陌生」是用户自报，虚高无法校验。改成看英文、从四个同书词的释义里选一个：干扰项取同书其他词（`study_state._choice_options`，`GROUP BY translation` 避开 MySQL 3065 的 DISTINCT+ORDER BY 陷阱），确定顺序按词 id 保证刷新不乱序，正确答案不在选项里做任何服务端标记。

选对才推进并停在卡片上核对音标/汉语/发音（延续 R1 核对卡）；选错显示正确答案、原地重试。旧的 `known`/`unknown` action 保留兼容，前端和自检已切到 `choice`。

### 37.2 R4「没记住」终于有后果

原来只是打日志。现在 `forgotten` 会把该词 R2–R5 中已 done 的重置为 pending，`cycle_no` 推到本批队尾，稍后重新听写、默写、写义。R5 本来就没做的保持原位，不重复推。`wrong_count+1` 用于统计。

### 37.3 R5 换成语境填空，与学后卡片合并

第五轮不再是第二次「看汉写英」，而是现写新句挖空填词 —— 复用 `scenario.build_items` 和 `learn_cloze` 表，答案留在服务端，判分走 `word_forms()`，答错写 `cloze_wrong` 驱动次日复习。学完后那张例句填空卡取消，避免同一个词填两次。

句子生成放在建计划后的后台线程：一批十几词不可能让用户现场等 LLM。R5 到达时若句子还没就绪，退回原来的看义默写兜底 —— 功能永远可用，自检实测 18/18 走的是 cloze 路径（等待句子就绪）。

### 37.4 自检抓到的四个坑

1. `study_state.py` 只导入了 `execute, one`，新函数用 `query` 忘了导入 → 500；
2. `DISTINCT` + `ORDER BY w.id`（不在 SELECT 列表）再次触发 MySQL 8 的 3065，改 `GROUP BY translation ORDER BY MIN(w.id)`；
3. R1 `choice` 选对分支没有 `return`，落进后面的 `if/elif` 链最后 `else` 抛 400，改为自己设置 state 并 return；
4. `[5d]` 原来断言「学后提交答错 → weak」，但句子现在在 R5 已被判过分，重复提交返回幂等成功 —— 改成只在 `status != passed` 的条目上测判分。

`[5e]` 覆盖 R4 重排，放在自检末尾（前面 `[5c]` 故意留了未完成批次，移到末尾需先把 learning 批次收尾）。

---

## 38. 补上形近/义近干扰项 + 统一句子生成/使用（2026-12-11）

上一轮五轮重设计的收尾里明确记了一笔欠账：R1 四选一的干扰项只是同书任意词的释义，"太容易区分"，当时列为第 5 条建议（易混词辨析）没做。本轮补上，并顺手修掉一个真实的"生成/使用冲突"。

### 38.1 R1 干扰项改成形近/义近

`study_state._choice_options` 不再按 id 取前几个词，而是先按三组小查询组候选池：中文释义共享汉字的词（义近）、词长接近的词（形近代理）、最后兜底同书词。`_confusability` 用 `difflib.SequenceMatcher` 比对英文拼写、用汉字集合的 Jaccard 比对释义，取较大值排序。实测 `adapt` 的选项里出现 `adopt`（采用；收养）和 `adept`（倾向的；易于的），`abandon` 出现形近的 `abdomen`（腹部）——正是"好像认识"最容易翻车的地方。顺序确定（分数降序、释义兜底），刷新不乱序；正确答案仍不做服务端标记，旧的 `known`/`unknown` 接口不变。

### 38.2 短文生成与使用共用一套句子日志

冲突是真的：R5 的后台预热只把新句写进 `learn_cloze`，而每日短文的语境填空靠 `word_example` 里的历史句来避免重复——两张表互不通知，同一个词的两道题完全可能给出同一句。另外两个生成路径都自己算 `MAX(seq)+1` 再 `INSERT IGNORE`，并发时一句被静默丢弃。

修法：`study_state.log_generated_sentences()` 作为唯一写入口，R5 预热、`/api/learn/cloze`、文章填空三条路径都走它；seq 分配带重试（撞唯一键就重读 MAX 再试）。R5 预热生成前先读 `word_example` 的历史句当 `avoid`，所以文章填空不会再生成刚用过的句子。自检 `[5f]` 断言 R5 句子确实进了共享日志、`seq` 零重复；`[5g]` 断言形近词进了 R1 选项。

---

## 39. 手机端试用反馈的五项修正（2026-12-11）

### 39.1 学习页留白

`.app` 改为 flex 纵向布局并设 `min-height: 100dvh`，`.app > main` 吃掉剩余高度、页脚 `margin-top:auto` 推到导航上方；学习页卡片 `flex:1`，学完卡片内容垂直居中。小屏内容超高时仍可滚动，`dvh` 同时修掉 iOS Safari 地址栏导致的底部导航被遮。

### 39.2 R5 语境填空的释义：默认藏、可点开、用了就算辅助

本质矛盾是对的：直接显示中文释义就退化成"看义默写"，不显示又怕读不懂句。选择中间路线——默认只给挖空句，按钮「看词义提示」主动点开才显示词性和释义；提交时前端带 `hint_used`，服务端即使判对也把该词 `cloze_wrong+1`（次日复习优先），`answer_log.self_assessment='hint'`，并在卡片上明确告知。端到端实测：提示提交后 `cloze_wrong=1`、日志标记为 hint。这样"读不懂得不到帮助"和"白拿答案还算全对"都不成立。

### 39.3 阅读理解答案全挤在 A

确认是生成缺陷，不是题目本身：模板题把主旨/细节/推断写死 `correct_option='A'`，LLM 也强烈倾向把正确项放第一（数据库里多篇都是 A,A,A,B）。修法两层：`content.rebalance_options()` 在写库前按「文章 id + 用户 id + 题序」把正确项轮转到 A/B/C/D 并打乱干扰项，提示词也明确要求分布；`scripts/rebalance_questions.py` 一次性修复历史未作答的 143 道题（38 篇），**已作答的 24 道保持原样**，避免篡改成绩。修复后未作答题分布 A36/B37/C37/D37。

### 39.4 每日短文要跟着书分级

`_article_prompt` 早就带 `book_context()`，但所有书的目标字数都 >90，实际走的是 `_llm_article_paged()`，而它的 `_segment_prompt()` 只写了考试名称、没带 `level` 简介——所以四级和考研出来的都是同一种通用校园短文。现在每段提示都拼上 `profile_for(book)['level']`（词汇范围、句长、题材），四级偏校园/生活/文化短句，考研偏学术/社会评论长句。自检 `[14]` 断言两种书的提示词不同且含对应中文等级描述；顺手用新提示词重生成了当前四级账号的每日短文。

### 39.5 手机端：先 PWA，APK 与"不开电脑"是两件事

前端加了 `manifest.webmanifest`、`sw.js`、192/512 图标，后端用 `application/manifest+json` 显式提供 manifest。手机 Chrome/Edge 打开局域网地址 → 菜单「添加到主屏幕」，即有独立图标和全屏启动，像 App 一样用；Service Worker 只缓存页面壳，`/api/` 一律不走缓存，进度不会读到旧数据。

关键边界：**PWA 和 APK 都只是外壳，数据仍在电脑上跑的 MySQL + FastAPI**。手机不开电脑就能用的前提是后端也在公网运行——这要另行发布部署。做真 APK 可行（Capacitor/WebView 包一层），本机已有 Android SDK（platform 26/36、build-tools 34~37、adb），但只有 JDK 8，需要装 JDK 17 才能构建；对用户自用而言，PWA 省掉签名、安装包分发和更新，更划算。若之后要 APK 或云端发布，再按这两条路走。

---

## 40. 真 Android APK 已构建（2026-12-11）

用户选了「打一个真 APK」。链路：Capacitor 6（Capacitor 7 的库要 Java 21，本机 JDK 17 不够）+ Android Gradle 项目，WebView 直接加载 `http://10.77.127.242:8000`——和 PWA 一样是外壳，数据仍在电脑上的 MySQL/FastAPI，电脑关机 App 就用不了。

构建环境都放在项目内、不写系统目录：`tools/jdk-17.0.21.1+2`（微软 OpenJDK zip 解压）、`tools/gradle-8.11.1-bin.zip`（腾讯云镜像，官方源经代理超时）。本机 Android SDK 有 platform 26/36、build-tools 34~37 但没有 35，所以 `variables.gradle` 里 compile/target 改成 36，`app/build.gradle` 钉住 build-tools 36.0.0；Manifest 加 `usesCleartextTraffic` 允许局域网 HTTP。`build_apk.bat` 一键重建：npm build → cap sync → gradlew assembleDebug → 复制到 `releases/kaoyanwords-debug.apk`。

产物是 debug 签名（Android Debug 证书），自用侧载足够；包名 `com.li3y2y.kaoyanwords`，版本 1.0，3.7 MB，SHA256 `e2e5e038092554bf2e7deb4d20e6ae8b9be83a3e7c2f925f453765bc7977d3ca`。服务器地址写在 `frontend/capacitor.config.json` 的 `server.url`，换 WiFi 导致 IP 变化时要改这里再跑一次 `build_apk.bat`。

---

## 41. 界面美化清单落地（2026-12-12）

按用户给的「通用布局 / 浅色 / 深色」清单逐项核对后实施。有两点和清单原话不同：一是 CSS 变量体系（`--bg`/`--card`/`--ink`/`--primary` 等，`[data-theme="dark"]` 覆盖）在本项目**早已存在**，这次只是新增了 `--hairline`、`--footer-ink`、`--soft-btn-bg/-ink/-line`、`--disabled-bg/-ink` 六个 token，没有推倒重写；二是选项容器沿用已有类名 `.choice-list`，规则与清单里的 `.options-container` 等价（两列 `1fr 1fr`、`gap: 12px`），避免无谓改名。

### 41.1 通用结构

- TopBar 三个按钮（英语 AI / 主题切换 / 头像）统一 `height: 30px`、透明底、1px 细灰边框（暗色下用半透明白），右侧容器 `gap: 6px`；英语 AI 不再用珊瑚实心渐变，只留一点橘色微光。
- R1 提示语从选项下方移到单词正下方，视线顺序变成「单词 → 提示 → 选项」。
- 选项卡片高度从 52px 提到 80px，改为 flex 垂直居中，两列严格等高。
- 释义开头的 `n.` / `v.` / `adj.` 等词性用正则拆出，包进 `<span class="pos-mark">` 灰色加粗；提交仍用服务端原始 `op.text`，判分不受影响。
- 顺手修掉 `.choice-item:hover` 引用未定义 `--accent` 的旧笔误，改为 `--primary`。

### 41.2 主题差异

- 底部说明从「进度、短文快照与答卷只存在服务端 MySQL…」改成「学习进度已同步云端，换设备无缝继续」，浅色 `#b5bac4`、深色 `#4c505c`，字号降到 11.5px。
- 「熟知·跳过」浅色为白底灰字浅灰边框，深色为透明底深灰边框浅灰字，统一走新 token。
- 主按钮禁用态不再用渐变暗红叠 opacity，改为实色灰底灰字 + `cursor: not-allowed`。
- 浅色背景 `#f4f5f7`，卡片阴影收敛为 `0 4px 12px rgba(0,0,0,.03)`；深色 `--glow` 从蓝紫改为珊瑚橘，单选框 `accent-color: var(--primary)`，选中圆点由亮蓝变橘。

### 41.3 验证方式

前端构建通过，新 bundle `index-D1TUAXYj.js` 已由后端提供。用 Android 模拟器 Chrome（端口反向转发 `adb reverse tcp:8000 tcp:8000`）分别截图核对浅色/深色 R1 卡片与深色短文页，确认提示位置、等高选项、词性层级、跳过按钮、底部淡文案、橘色单选点都生效且无错位。注意模拟器 NAT 网段 10.0.2.x 被本机防火墙规则（只允许 LocalSubnet）挡住，所以预览走端口转发而非局域网 IP；真机 APK 仍用 `10.77.127.242:8000`，不受影响。

## 42. R1 选项"未选中却带橘色高亮"的根因与修法（2026-12-12）

**现象**：手机端点完「开始学习」进入 R1，进度还是 0%、没有任何作答反馈，却已有一个选项显示橘色边框 + 橘色文字，看起来像被选中。

**根因**：触摸点击后浏览器会把 `:hover` 状态粘在手指离开的位置。上一屏按钮消失、新选项恰好在同一坐标渲染，于是它继承了 hover 样式。第一次只改了组件内的 `.choice-item:hover`，仍然复发——因为**全局 `style.css` 里还有一条 `button:hover:not(:disabled)`**（描 `--primary` 边框 + `--primary-deep` 文字），它对所有按钮无条件生效，穿透到选项上。

**修法（三层，缺一不可）**：
1. **全局**：`button:hover:not(:disabled)` 收进 `@media (hover: hover) and (pointer: fine)`，只有真鼠标设备才上 hover 色；
2. **组件保底**：`@media (hover: none), (pointer: coarse)` 下强制 `.choice-item:hover` 回到中性样式（`--line-strong` 边框 + `--ink` 文字、无位移），即使浏览器仍保留 hover 状态也不上色；
3. **焦点/高亮抑制**：`.choice-item` 加 `-webkit-tap-highlight-color: transparent`，`:focus/:focus-visible/:active` 一律 `outline: none`；`loadLearn()` 每次取新词后 `document.activeElement.blur()`，所以**第 1 个词和之后的每个词**都不会残留视觉状态。
4. 选项列表 `<div class="choice-list" :key="state.progress_id || state.word">`，切词重建 DOM，彻底清掉上一题的节点状态。

**为什么"有时第一个不出现、后面才出现"**：残留取决于手指落点是否正好压在新选项上，坐标巧合才复现；三层修法把"是否复现"变成与坐标无关的确定行为。

## 43. Cloudflare 429 时的 cpolar 备用隧道（2026-12-12）

Cloudflare 匿名 quick tunnel 在本机出口 IP 上持续返回 429（`quick tunnel provisioning failed`）。这是服务商侧限流，不是安全自检失败，也没有隧道建立。新增 cpolar 备用方案，与 Cloudflare 共用同一份 10 项只读安全自检。

- `tools/CPOLAR_START.bat`：健康检查 → `tunnel_guard.py pre` → 定位 `cpolar.exe`（PATH / 常见安装目录 / `tools/cpolar`）→ 若存在 `tools/cpolar_token.txt` 则执行一次 `cpolar authtoken` → 前台 `cpolar http 8000`；进程退出后自动跑 `post`。
- `tools/CPOLAR_STOP.bat`：只杀 `cpolar.exe`，再跑 `post`；`TUNNEL_STOP.bat` 同时兼容 cloudflared/cpolar。
- `tunnel_guard.py` 的进程检查从只认 cloudflared 扩为同时认 cpolar，pre 禁止残留隧道，post 要求两者都已退出。
- cpolar 官方 Windows 包是 MSI；当前 Agent 环境的安全策略禁止调用 Windows Installer，因此安装由用户双击完成。临时演示不安装 Windows 服务、不开机自启；Web UI 默认的 Remote Desktop/3389 样例隧道不得启动，只运行 `cpolar http 8000`。
- `tools/` 已被 gitignore，`cpolar_token.txt` 不会进 Git。cpolar 客户端按功能需要与 cpolar 服务商建立出站连接；自检脚本本身仍只访问 `127.0.0.1:8000`，不写文件、不改数据库、不改防火墙。
