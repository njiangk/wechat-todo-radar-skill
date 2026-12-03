#!/usr/bin/env python3
"""回放：用历史日志按真实节奏重跑判断，看新旧逻辑各会产生几条候选。
完全隔离：日志、审核库都写到临时目录；不发 Todoist、不弹窗、不起审核网页。

用法：python3.14 replay.py 2026-11-02 张三 某某项目群        # 按会话名前缀筛选
      python3.14 replay.py 2026-11-02 --all                     # 当天全部会话（会调用很多次 AI）
      python3.14 replay.py --feedback-report                  # 只读路由评估，不调用 AI
"""
import json, os, shutil, sys, tempfile
from datetime import datetime

import watcher as w
from review import ReviewQueue
from feedback_replay import report as feedback_report

FIELDS = ("id", "ts", "time", "chat", "title", "subtitle", "body", "source", "sender_id", "from_self",
          "sender_status", "identity_status", "message_type", "media_status")


def load(day, names, all_chats):
    out = []
    for r in w.read_day(day):
        if all_chats or any((r.get("title") or "").startswith(n) for n in names):
            m = {k: r.get(k) for k in FIELDS}
            m["ts"] = m["ts"] or datetime.strptime(m["time"], "%Y-%m-%d %H:%M:%S").timestamp()
            out.append(m)
    return sorted(out, key=lambda m: m["ts"])


def main():
    if sys.argv[1:] == ['--feedback-report']:
        print(json.dumps(feedback_report(w.BASE), ensure_ascii=False, indent=2))
        return
    day, args = sys.argv[1], sys.argv[2:]
    all_chats = "--all" in args
    names = [a for a in args if not a.startswith("--")]
    msgs = load(day, names, all_chats)
    if not msgs:
        sys.exit("没有匹配的消息")
    real_logdir = w.LOGDIR
    tmp = tempfile.mkdtemp(prefix="radar-replay-")
    try:
        # 之前几天的日志拷过去当上下文（只拷不改），当天的从空开始按节奏写入
        os.makedirs(os.path.join(tmp, "logs"))
        for fn in os.listdir(real_logdir):
            if fn.endswith(".jsonl") and fn[:10] < day:
                shutil.copy(os.path.join(real_logdir, fn), os.path.join(tmp, "logs", fn))
        w.LOGDIR = os.path.join(tmp, "logs")
        w.TODOIST_PENDING = os.path.join(tmp, "pending.jsonl")
        w.notify = lambda *a, **k: None
        w.REVIEW = ReviewQueue(tmp)
        kw = w.load_keywords()
        sent, st = {}, {"pending": [], "seen": {}}
        clock = msgs[0]["ts"]
        i = 0
        calls = 0
        while i < len(msgs) or st["pending"]:
            while i < len(msgs) and msgs[i]["ts"] <= clock:
                m = dict(msgs[i])
                m["rule_level"], m["rule_hit"] = w.classify(m, kw, w.parse_due(m["body"], m["ts"]))
                st["pending"].append(m)
                i += 1
            w.NOW = lambda c=clock: datetime.fromtimestamp(c)
            force = i >= len(msgs)
            for batch in w.chunks(w.ready(st["pending"], clock, force)):
                judged = w.judged_of(batch, kw)
                res = None
                if judged:
                    calls += 1
                    try:
                        res = w.ai_analyze_safe(judged, kw)
                    except Exception as e:
                        print("  AI 失败，改用规则：", repr(e)[:120])
                w.settle(batch, st, kw, sent, res)
            clock += w.INTERVAL
        print(f"\n回放 {day}：{len(msgs)} 条消息，调用 AI {calls} 次\n")
        for it in reversed(w.REVIEW.items()):
            rec = json.loads(it["record"])
            print(f"● {rec.get('time', '')[5:16]} {rec.get('title', '')}｜{it['title']}")
            if it.get("hint"):
                print(f"    ⚠️ {it['hint']}")
            desc = rec.get("task_desc") or ""
            if "后续消息：" in desc:
                print("    并入：" + " / ".join(l.strip() for l in desc.split("后续消息：", 1)[1].splitlines() if l.strip())[:200])
        by = {}
        for it in w.REVIEW.items():
            t = json.loads(it["record"]).get("title", "")
            by[t] = by.get(t, 0) + 1
        print("\n各会话候选数：", by)
    finally:
        w.LOGDIR = real_logdir
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
