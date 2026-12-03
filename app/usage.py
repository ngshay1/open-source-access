"""Usage statistics for the admin dashboard.

One row per answer is recorded (see Database.add_usage): who, when, which model,
token counts (exact when the model server reports them, otherwise estimated),
how long the request queued, time to first output, total time, and whether it
finished, failed or was stopped. No message content is stored.
"""

from __future__ import annotations

import csv
import io
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

SLOW_WAIT_S = 10       # waiting longer than this for an answer to start feels slow
SLOW_SPEED_TPS = 8     # below this, answers stream noticeably slowly


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def _speed(e: dict) -> float | None:
    """Tokens per second while generating (after the first output)."""
    if e["status"] != "ok" or e["first_token_ms"] is None or e["completion_tokens"] < 5:
        return None
    gen_s = (e["duration_ms"] - e["first_token_ms"]) / 1000
    return e["completion_tokens"] / gen_s if gen_s > 0.05 else None


def _start_s(e: dict) -> float:
    """How long the person waited before the answer started appearing."""
    return (e["first_token_ms"] if e["first_token_ms"] is not None else e["duration_ms"]) / 1000


def summarize(events: list[dict], days: int, now: float | None = None) -> dict:
    now = now or time.time()
    today = datetime.fromtimestamp(now).date()
    first_day = today - timedelta(days=days - 1)
    events = [e for e in events if datetime.fromtimestamp(e["created_at"]).date() >= first_day]

    ok = [e for e in events if e["status"] == "ok"]
    waits = [_start_s(e) for e in ok]
    speeds = [s for s in (_speed(e) for e in events) if s is not None]
    tokens = sum(e["prompt_tokens"] + e["completion_tokens"] for e in events)

    by_day: dict[date, list[dict]] = defaultdict(list)
    for e in events:
        by_day[datetime.fromtimestamp(e["created_at"]).date()].append(e)
    daily = []
    for i in range(days):
        d = first_day + timedelta(days=i)
        day = by_day.get(d, [])
        day_waits = [_start_s(e) for e in day if e["status"] == "ok"]
        daily.append({
            "date": d.isoformat(),
            "requests": len(day),
            "people": len({e["user_id"] for e in day}),
            "tokens": sum(e["prompt_tokens"] + e["completion_tokens"] for e in day),
            "wait_p95_s": round(_percentile(day_waits, 0.95), 1) if day_waits else None,
        })

    hours = Counter(datetime.fromtimestamp(e["created_at"]).hour for e in events)
    users: dict[str, dict] = {}
    for e in events:
        u = users.setdefault(e["user_id"], {"username": e["username"], "requests": 0, "tokens": 0,
                                            "documents": 0, "last": 0})
        u["requests"] += 1
        u["tokens"] += e["prompt_tokens"] + e["completion_tokens"]
        u["documents"] += e["used_documents"]
        u["last"] = max(u["last"], e["created_at"])
        u["username"] = e["username"]  # most recent name

    models = Counter(e["model"] for e in events)
    summary = {
        "days": days,
        "totals": {
            "requests": len(events),
            "people": len(users),
            "tokens": tokens,
            "tokens_estimated": any(not e["tokens_exact"] for e in events),
            "wait_median_s": round(_percentile(waits, 0.5), 1) if waits else None,
            "wait_p95_s": round(_percentile(waits, 0.95), 1) if waits else None,
            "speed_median_tps": round(_percentile(speeds, 0.5), 1) if speeds else None,
            "errors": sum(e["status"] == "error" for e in events),
            "stopped": sum(e["status"] == "stopped" for e in events),
            "with_documents": sum(e["used_documents"] for e in events),
        },
        "daily": daily,
        "hours": [hours.get(h, 0) for h in range(24)],
        "users": sorted(users.values(), key=lambda u: u["requests"], reverse=True),
        "models": [{"model": m, "requests": n} for m, n in models.most_common()],
    }
    summary["advice"] = advise(summary)
    return summary


def advise(s: dict) -> list[dict]:
    """Plain-language findings, each with a status: good / warning / serious."""
    t = s["totals"]
    out = []
    if not t["requests"]:
        return [{"status": "good", "text": "No questions asked in this period yet."}]
    active = [d for d in s["daily"] if d["requests"]]
    slow_days = [d for d in active if (d["wait_p95_s"] or 0) > SLOW_WAIT_S]
    many_slow_days = active and len(slow_days) >= max(1, len(active) // 5)
    slow_overall = (t["wait_p95_s"] or 0) > SLOW_WAIT_S
    if many_slow_days or slow_overall:
        when = (f"On {len(slow_days)} of {len(active)} active days, some people"
                if many_slow_days else "About 1 in 20 questions")
        out.append({"status": "warning", "text":
                    f"{when} waited over {SLOW_WAIT_S} s for an answer to start (busiest hours are "
                    "shown below). If the GPU has spare memory, raise MAX_CONCURRENT_GENERATIONS (and "
                    "OLLAMA_NUM_PARALLEL); otherwise consider a faster model or a second machine."})
    if t["speed_median_tps"] is not None and t["speed_median_tps"] < SLOW_SPEED_TPS:
        out.append({"status": "warning", "text":
                    f"Answers stream at about {t['speed_median_tps']} tokens/s, which feels slow. "
                    "A smaller or Mixture-of-Experts model would be faster; check that the model "
                    "runs on the GPU (System → Run speed test)."})
    if t["errors"] / t["requests"] > 0.05:
        out.append({"status": "serious", "text":
                    f"{t['errors']} of {t['requests']} questions failed. Check System → Run checks, "
                    "and the model server's log."})
    if not out:
        out.append({"status": "good", "text":
                    "Capacity looks fine: answers start quickly and stream at a comfortable speed."})
    return out


def to_csv(events: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time", "username", "model", "status", "used_documents", "prompt_tokens",
                "completion_tokens", "tokens_estimated", "queue_wait_s", "first_output_s", "total_s"])
    for e in events:
        w.writerow([
            datetime.fromtimestamp(e["created_at"]).isoformat(timespec="seconds"), e["username"],
            e["model"], e["status"], e["used_documents"], e["prompt_tokens"], e["completion_tokens"],
            0 if e["tokens_exact"] else 1, round(e["queue_wait_ms"] / 1000, 2),
            "" if e["first_token_ms"] is None else round(e["first_token_ms"] / 1000, 2),
            round(e["duration_ms"] / 1000, 2),
        ])
    return buf.getvalue()
