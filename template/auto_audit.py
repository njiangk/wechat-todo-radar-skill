#!/usr/bin/env python3
"""AI-first audit and 3-way triage (approve / ignore / human) for pending review items."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sys

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from hermes_backend import chat as ai_chat
from review import ReviewQueue
from review_policy import IGNORE_REASONS, digest_reason
import watcher as w


AUDIT_SYSTEM = """你是一位严谨的项目助理，正在帮助用户清理【微信待办审核队列】中的积压事项。
你会收到：
1. 今天日期；
2. 【Todoist 当前未完成任务列表】（D1、D2…）；
3. 【近期已发往 Todoist 的事项】（S1、S2…）；
4. 【审核队列中的待审核事项】（[0]、[1]…，附带原消息发送时间、来源会话、标题和截止时间）。

请只找出高度确定属于以下三类之一的事项：
1. todoist_duplicates：与 Todoist（D*）或近期已发任务（S*）实质上是同一件事。
2. queue_duplicates：队列里多条事项说的其实是同一件事，保留更完整或更近的一条（keep_idx），其余标为重复。
3. already_expired：结合原消息发送时间和相对时间，该事件在今天之前已实际发生或彻底过期。

只输出 JSON，不要任何其他文字：
{"todoist_duplicates":[{"idx":0,"todoist":"D1","reason":"不超过20字"}],
 "queue_duplicates":[{"idx":1,"keep_idx":2,"reason":"不超过20字"}],
 "already_expired":[{"idx":3,"reason":"不超过20字"}]}"""


TRIAGE_SYSTEM = """你是一位企业项目经理的 AI 主审助理。用户希望【极少人工干预】，由你替他完成绝大部分待办的审核：
你会收到：
1. 今天日期；
2. 【Todoist 当前未完成任务】（D1、D2…）；
3. 【近期已发往 Todoist 的事项】（S1、S2…，可能已完成，同类周期提醒勿重复）；
4. 【待审核事项列表】（[0]、[1]…，含原消息时间、来源会话、当前标题、截止时间）。

请把**每一条**事项分流到下面三类之一（宁可果断处理掉明确项，只把真正拿不准的留给人工）：
1. approve（直接通过并加入 Todoist）：
   - 明确需要用户本人去跟进/回复/提交/处理，且动作具体、尚未过期、且未在 D*/S* 中重复；
   - 如果同一批里有多条说同一件事，只 approve 最完整的一条，其余放进 ignore（duplicate）。
   - 返回精炼后的 title（15-40字，保留关键人/项目名）、due（"YYYY-MM-DD" 或 "YYYY-MM-DDTHH:MM" 或 null）、priority（4=紧急或今明截止，3=普通）、reason（<=20字）。
2. ignore（自动归入已忽略，可随时恢复）：
   - duplicate：与 D*/S* 或同批其他待办重复；
   - done：结合原消息时间看活动/截止已过（如 11-23 说“明早培训”）、对方已了结、或超过 5 天前且无未来截止的陈旧一次性消息；
   - not_mine：群发通知、别人之间的事、泛泛征集；
   - unclear：无上下文且无实际可执行内容。
3. human（仅留极少数确实拿不准、高风险或指代完全不明的事项给人工确认）：
   - 写清 reason（<=25字），告诉用户需要确认什么。

只输出 JSON，不要任何其他文字：
{"approve":[{"idx":0,"title":"...","due":null,"priority":3,"reason":"..."}],
 "ignore":[{"idx":1,"ignore_reason":"done","reason":"..."}],
 "human":[{"idx":2,"reason":"..."}]}"""


def _valid_due(due):
    if not isinstance(due, str) or not due.strip():
        return None
    s = due.strip().replace(' ', 'T')
    if 'T' in s:
        s = s[:16]
        fmt = '%Y-%m-%dT%H:%M'
    else:
        s = s[:10]
        fmt = '%Y-%m-%d'
    try:
        parsed = datetime.strptime(s, fmt)
        return parsed.strftime(fmt)
    except ValueError:
        return None


def _apply_ignores(queue, updates):
    if not updates:
        return 0
    stamp = datetime.now().isoformat(timespec='seconds')
    changed = 0
    with closing(queue.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for ident, reason, hint in updates:
            r = reason if reason in IGNORE_REASONS else 'done'
            row = db.execute('SELECT record FROM candidates WHERE id=? AND status="pending"', (ident,)).fetchone()
            if row is None:
                continue
            try:
                rec = json.loads(row['record']) if row['record'] else {}
            except (TypeError, ValueError):
                rec = {}
            if not isinstance(rec, dict):
                rec = {}
            rec['auto_reviewed'] = True
            cur = db.execute(
                'UPDATE candidates SET status="ignored",error=NULL,decision="ignore",decided_at=?,ignore_reason=?,'
                'hint=CASE WHEN hint IS NULL OR hint="" THEN ? WHEN instr(hint,?)>0 THEN hint ELSE hint || "；" || ? END,'
                'record=? WHERE id=? AND status="pending"',
                (stamp, r, hint, hint, hint, json.dumps(rec, ensure_ascii=False), ident))
            changed += cur.rowcount
    return changed


def _apply_human_hints(queue, hints):
    if not hints:
        return
    with closing(queue.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for ident, hint in hints:
            db.execute('UPDATE candidates SET hint=? WHERE id=? AND status="pending"', (hint, ident))


def _mark_auto_reviewed(queue, ident, reason):
    with closing(queue.connect()) as db, db:
        row = db.execute('SELECT record FROM candidates WHERE id=?', (ident,)).fetchone()
        if row:
            rec = json.loads(row['record']) if row['record'] else {}
            rec['auto_reviewed'] = True
            if reason:
                rec['ai_audit_reason'] = reason
            db.execute('UPDATE candidates SET record=? WHERE id=?', (json.dumps(rec, ensure_ascii=False), ident))


def _todoist_context():
    todoist_tasks = w.fetch_todoist_tasks(force=True)
    todoist_lines = [
        f"D{i} {t.get('content', '')}" + (f" [截止 {t['due']}]" if t.get('due') else '')
        for i, t in enumerate(todoist_tasks, 1)
    ]
    todoist_map = {f"D{i}": t.get('content', '') for i, t in enumerate(todoist_tasks, 1)}
    active_set = {(t.get('content') or '').strip() for t in todoist_tasks}
    sent_recent = [s for s in w.recent_sent_titles(days=30, limit=40) if s.strip() not in active_set][:25]
    sent_lines = [f"S{i} {s}" for i, s in enumerate(sent_recent, 1)]
    return todoist_tasks, todoist_lines, todoist_map, sent_lines


def run_triage(base=BASE, apply=False, allow_approve=True):
    queue = ReviewQueue(str(base))
    now = datetime.now()
    today = now.strftime('%Y-%m-%d')
    stale_cutoff = (now - timedelta(days=7)).strftime('%Y-%m-%d')
    rows = [r for r in queue.items() if r['status'] == 'pending']

    ignore_plan = []
    approve_plan = []
    human_hints = []
    counts = {'expired_due': 0, 'settled': 0, 'old_digest': 0,
              'ai_approved': 0, 'ai_ignored': 0, 'ai_human': 0}
    remaining = []

    for r in rows:
        rec = json.loads(r['record']) if r.get('record') else {}
        due = r.get('due') or ''
        hint = r.get('hint') or ''
        msg_day = (rec.get('time') or r.get('created') or '')[:10]
        if due and due[:10] < today:
            ignore_plan.append((r['id'], 'done', '自动清理：截止日期已过'))
            counts['expired_due'] += 1
        elif '已了结' in hint:
            ignore_plan.append((r['id'], 'done', '自动清理：对方回复已了结'))
            counts['settled'] += 1
        elif digest_reason(r, now=now) and not due and msg_day and msg_day <= stale_cutoff:
            ignore_plan.append((r['id'], 'done', '自动清理：超过7天未处理的旧事项'))
            counts['old_digest'] += 1
        else:
            remaining.append((r, rec))

    todoist_tasks, todoist_lines, _, sent_lines = _todoist_context()
    approved_norm_titles = {(t.get('content') or '').strip()[:24] for t in todoist_tasks}

    for start in range(0, len(remaining), 25):
        chunk = remaining[start:start + 25]
        q_lines = []
        for idx, (r, rec) in enumerate(chunk):
            chat_name = rec.get('title') or rec.get('chat') or '未知会话'
            msg_time = (rec.get('time') or r.get('created') or '')[:16]
            due_part = f" 截止:{r['due']}" if r.get('due') else ''
            q_lines.append(f"[{idx}] ({msg_time} · {chat_name}{due_part}) {r['title']}")
        user_prompt = (
            f"今天日期：{today}\n\n"
            "【Todoist 当前未完成任务】\n" + ("\n".join(todoist_lines) or "（无）") + "\n\n"
            "【近期已发往 Todoist 的事项】\n" + ("\n".join(sent_lines) or "（无）") + "\n\n"
            "【待审核事项列表】\n" + "\n".join(q_lines)
        )
        raw = ai_chat(TRIAGE_SYSTEM, user_prompt, as_json=True, timeout=75)
        raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip())
        data = json.loads(raw)

        seen_idx = set()
        if allow_approve:
            for item in data.get('approve') or []:
                idx = item.get('idx')
                if not isinstance(idx, int) or not 0 <= idx < len(chunk) or idx in seen_idx:
                    continue
                seen_idx.add(idx)
                r, _ = chunk[idx]
                title = str(item.get('title') or r['title']).strip()[:120]
                norm = title[:24]
                if norm in approved_norm_titles:
                    ignore_plan.append((r['id'], 'duplicate', 'AI自动审核：与已有待办重复'))
                    counts['ai_ignored'] += 1
                    continue
                approved_norm_titles.add(norm)
                due = _valid_due(item.get('due')) or _valid_due(r.get('due'))
                prio = item.get('priority') if item.get('priority') in (1, 2, 3, 4) else r.get('priority', 3)
                reason = str(item.get('reason') or 'AI自动审核通过')[:40]
                approve_plan.append((r['id'], title, due, prio, reason))
                counts['ai_approved'] += 1

        for item in data.get('ignore') or []:
            idx = item.get('idx')
            if not isinstance(idx, int) or not 0 <= idx < len(chunk) or idx in seen_idx:
                continue
            seen_idx.add(idx)
            r, _ = chunk[idx]
            ign = str(item.get('ignore_reason') or 'done').strip().lower()
            if ign not in IGNORE_REASONS:
                ign = 'done'
            reason = str(item.get('reason') or '无需处理')[:40]
            ignore_plan.append((r['id'], ign, f'AI自动审核：{reason}'))
            counts['ai_ignored'] += 1

        for item in data.get('human') or []:
            idx = item.get('idx')
            if not isinstance(idx, int) or not 0 <= idx < len(chunk) or idx in seen_idx:
                continue
            seen_idx.add(idx)
            r, _ = chunk[idx]
            reason = str(item.get('reason') or '请人工确认')[:40]
            human_hints.append((r['id'], f'需人工确认：{reason}'))
            counts['ai_human'] += 1

    applied_ignore = _apply_ignores(queue, ignore_plan) if apply else 0
    applied_approve = 0
    approved_titles = []
    if apply:
        _apply_human_hints(queue, human_hints)
        for ident, title, due, prio, reason in approve_plan:
            try:
                queue.decide(ident, 'approve', {
                    'title': title, 'due': due, 'priority': prio, 'project_id': None,
                })
                _mark_auto_reviewed(queue, ident, reason)
                applied_approve += 1
                approved_titles.append(title)
            except ValueError:
                pass

    after_rows = queue.items()
    active_after = [r for r in after_rows if r['status'] in ('pending', 'error') and not r.get('digest_reason')]
    digest_after = [r for r in after_rows if r['status'] == 'pending' and r.get('digest_reason')]
    return {
        'mode': 'apply' if apply else 'dry_run',
        'before_pending': len(rows),
        'applied_ignore': applied_ignore,
        'applied_approve': applied_approve,
        'approved_titles': approved_titles,
        'breakdown': counts,
        'todoist_active_count': len(todoist_tasks),
        'after_active_pending': len(active_after),
        'after_digest_pending': len(digest_after),
        'remaining_active_titles': [r['title'] for r in active_after],
    }


def audit(apply=False):
    return run_triage(base=BASE, apply=apply, allow_approve=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Apply cleanup/triage updates to review.sqlite3')
    parser.add_argument('--triage', action='store_true', help='Enable 3-way AI triage (auto-approve clear tasks)')
    args = parser.parse_args()
    print(json.dumps(run_triage(base=BASE, apply=args.apply, allow_approve=args.triage), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
