"""Constrained topical and gallery coverage under a listener's duration budget."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json

from domain import archive, exhibition, listeners
from runtime.errors import BusinessError

URGENCY_HORIZON = 86400 * 14


@dataclass(frozen=True)
class Segment:
    key: str
    revision: int
    gallery: str
    subject: str
    seconds: int
    expires: int
    score: int

    def wire(self):
        return {"recording": self.key, "revision": self.revision, "gallery": self.gallery,
                "subject": self.subject, "seconds": self.seconds, "expires": self.expires, "score": self.score}


def candidates(conn, galleries, preferences, now):
    result = defaultdict(list)
    exclusions = defaultdict(int)
    for row in archive.available(conn, now):
        gallery = galleries.get(row["gallery"])
        if not gallery:
            exclusions["gallery_unavailable"] += 1
            continue
        expires = min(row["expires"], gallery["stops"])
        if row["language"] != preferences.language:
            exclusions["language"] += 1
        elif preferences.transcripts and not row["transcript"]:
            exclusions["missing_transcript"] += 1
        elif row["intensity"] > preferences.intensity:
            exclusions["intensity"] += 1
        elif row["seconds"] > preferences.budget or expires - now < row["seconds"]:
            exclusions["duration_window"] += 1
        else:
            remaining = expires - now
            urgent = max(0, (URGENCY_HORIZON - remaining) * 14 // URGENCY_HORIZON)
            score = 3 * gallery["emphasis"] + 5 * preferences.interests.get(row["subject"], 0) + urgent
            result[row["gallery"]].append(Segment(
                row["recording"], row["revision"], row["gallery"], row["subject"],
                row["seconds"], expires, score
            ))
    return result, dict(exclusions)


def identity(picks):
    return tuple(entry.key for entry in picks)


def choose(groups, required, budget, now):
    """Choose at most one segment per gallery then place urgent segments first."""
    states = {(0, ()): (0, ())}
    for _, options in sorted(groups.items()):
        after = dict(states)
        for state, (score, picks) in states.items():
            duration, subjects = state[:2]
            for candidate in options:
                total = duration + candidate.seconds
                if total > budget:
                    continue
                selected = tuple(sorted((*picks, candidate), key=lambda seg: (seg.expires, seg.key)))
                used = 0
                for segment in selected:
                    used += segment.seconds
                    if now + used > segment.expires:
                        break
                else:
                    new_subjects = tuple(sorted(set(subjects) | {candidate.subject}))
                    required_done = sum(seg.gallery in required for seg in selected)
                    key = (total, new_subjects, required_done, tuple((seg.expires, seg.seconds) for seg in selected))
                    revised = score + candidate.score
                    prior = after.get(key)
                    if prior is None or (-revised, identity(selected)) < (-prior[0], identity(prior[1])):
                        after[key] = revised, selected
        # Bound state growth for unusually broad catalogues without hiding omissions.
        def merit(item):
            duration, topics, *_ = item[0]
            score, picks = item[1]
            return (-sum(seg.gallery in required for seg in picks), -len(topics), -len(picks), -score,
                    duration, identity(picks))
        states = dict(sorted(after.items(), key=merit)[:1024])
    return min(states.items(), key=lambda item: (
        -sum(seg.gallery in required for seg in item[1][1]), -len(item[0][1]), -len(item[1][1]),
        -item[1][0], item[0][0], identity(item[1][1])
    ))[1][1]


def assembly(conn, tour_key, alias, now):
    tour, all_galleries, open_galleries = exhibition.active(conn, tour_key, now)
    profile = listeners.current(conn, alias, now)
    groups, discarded = candidates(conn, open_galleries, profile, now)
    required = {key for key, item in all_galleries.items() if item["required"]}
    picks = choose(groups, required, profile.budget, now)
    eligible = sorted((segment.wire() for entries in groups.values() for segment in entries),
                      key=lambda item: item["recording"])
    digest = sha256(json.dumps([eligible, profile.personalized, profile.budget], sort_keys=True).encode()).hexdigest()
    picked = {entry.gallery for entry in picks}
    gaps = {key: "gallery_closed" if key not in open_galleries else
            "no_eligible_recording" if not groups.get(key) else "duration_or_coverage_tradeoff"
            for key in sorted(required - picked)}
    return {
        "tour": tour_key, "as_of": now, "epoch": tour["epoch"], "alias": alias,
        "profile_revision": profile.revision, "personalized": profile.personalized,
        "duration": sum(seg.seconds for seg in picks), "budget": profile.budget, "gaps": gaps,
        "eligibility": digest, "timeline": [seg.wire() for seg in picks], "filtered": discarded,
    }


def preview(conn, data, role=None):
    return assembly(conn, archive.text(data, "tour"), archive.text(data, "alias"), archive.timepoint(data, "now"))


def build(conn, data, role=None):
    ticket = archive.text(data, "ticket")
    previous = conn.execute("SELECT 1 FROM listening_queues WHERE ticket=?", (ticket,)).fetchone()
    if previous:
        raise BusinessError("Queue ticket is already issued")
    result = preview(conn, data, role)
    if not result["timeline"]:
        raise BusinessError("No recordings meet this visitor's constraints", code="no_playable_content")
    conn.execute(
        "INSERT INTO listening_queues VALUES(?,?,?,?,?,?,?,?,?,?)",
        (ticket, result["tour"], result["alias"], result["as_of"], result["epoch"], result["profile_revision"],
         result["duration"], json.dumps(result["timeline"]), json.dumps(result["gaps"]), result["eligibility"])
    )
    return {"ticket": ticket, **result}
