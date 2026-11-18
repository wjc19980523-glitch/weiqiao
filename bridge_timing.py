"""Read-only, approximate stage durations; never return chat bodies or credentials."""
from datetime import datetime
import time


def seconds(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError):
        return None


def timing_history(db, limit=10):
    jobs = db.rows('SELECT id,kind,state,created_at,created_epoch FROM real_bot_jobs ORDER BY created_epoch DESC LIMIT ?', (limit,))
    if not jobs:return []
    identities=[job['id'] for job in jobs]
    placeholders=','.join('?' for _ in identities)
    events=db.rows(f"SELECT detail,time,event FROM logs WHERE detail IN ({placeholders}) AND event IN ('bridge.submitting','bridge.accepted','bridge.result_received') ORDER BY id",
                   tuple('job='+identity for identity in identities))
    by_job={identity:{} for identity in identities}
    for event in events:
        by_job[event['detail'][4:]].setdefault(event['event'],seconds(event['time']))
    # Batch all text parts in one connection instead of opening two connections
    # per history row. Keep the latest successful part as the completion time.
    drafts=db.rows(f'''WITH links AS (
        SELECT id AS job_id,id AS draft_id FROM real_bot_jobs WHERE id IN ({placeholders})
        UNION ALL SELECT job_id,draft_id FROM chat_reply_parts WHERE job_id IN ({placeholders}))
        SELECT links.job_id,max(d.updated_at) AS finished FROM links JOIN wechat_drafts d ON d.id=links.draft_id
        WHERE d.state IN ('sent','draft') GROUP BY links.job_id''',tuple(identities+identities))
    completed={row['job_id']:seconds(row['finished']) for row in drafts}
    result = []
    for job in jobs:
        stages = by_job[job['id']]
        submitted = stages.get('bridge.submitting')
        received = stages.get('bridge.result_received')
        accepted = stages.get('bridge.accepted')
        finished = completed.get(job['id']) if job['state'] in ('sent','draft') else None
        def elapsed(start, end):
            return None if start is None or end is None else round(max(0, end-start), 1)
        result.append({**job, 'queue_seconds':elapsed(job['created_epoch'],submitted),
            'submit_seconds':elapsed(submitted,accepted),
            # This includes the provider queue, tools, generation and return network.
            # A webhook receipt does not expose the provider's internal timings.
            'bot_roundtrip_seconds':elapsed(submitted,received),
            'delivery_seconds':elapsed(received,finished),
            'waiting_seconds':elapsed(submitted,time.time()) if submitted and not received and job['state'] in ('submitting','waiting','uncertain') else None})
    return result
