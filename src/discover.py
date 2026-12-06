"""From a pile of raw signals to the few proposals worth asking a human about.

This is the pure logic half of discovery (#113): no DB, no approvals table, no
HTTP. `scan_once()` takes already-gathered signals -- a failing CI run, an issue
someone opened, a dependency that moved, a TODO that grew teeth -- and returns at
most MAX_PROPOSALS `Proposal`s, ordered by what breaks soonest.

The rules, in the order they apply:

    dedupe    same `key` twice = the same thing seen twice; the first wins.
    filter    an issue from a trusted author is already exempt from approval --
              it goes straight into events on another ticket, so proposing it
              here would ask permission for something that never needs it.
    sort      ci-failure > issue > dep > todo, and equal ranks keep input order
              so the caller's own ordering (usually newest-first) survives.
    cap       3. Anything past the third is dropped, not queued for later: a
              fourth proposal is a backlog disguised as a decision.

Garbage in a signal dict does not raise. Unknown `signal` values, a missing key
and missing text fields are dropped or emptied, because this runs unattended
against data from outside the process. Silence is the failure mode a human can
still see; an exception here would kill the whole scan.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, FrozenInstanceError

# Highest priority first. The order of this tuple IS the ranking; `_PRIORITY`
# turns it into the comparable integer, and nothing else may hardcode numbers.
SIGNALS = ("ci-failure", "issue", "dep", "todo")
_PRIORITY = {name: rank for rank, name in enumerate(SIGNALS)}
MAX_PROPOSALS = 3


@dataclass(frozen=True)
class Proposal:
    """One concrete thing the agent suggests doing, with the reason it exists.

    `key` is the dedupe identity and must be stable across scans -- two runs
    seeing the same failing CI job must produce the same key, or the cap fills
    with one incident. Shape: "<signal>:<repo>:<local id>", e.g.
    "ci-failure:wick:run-12345".
    """

    signal: str
    key: str
    title: str
    why: str
    repo: str
    ref: str


def _text(raw: dict, name: str) -> str:
    value = raw.get(name)
    return "" if value is None else str(value)


def scan_once(signals: list[dict], trusted_authors: set[str]) -> list[Proposal]:
    """Rank, dedupe, filter and cap one batch of signals.

    See the module docstring for the order. The input list is not modified.
    """
    seen: set[str] = set()
    kept: list[Proposal] = []
    # Dedupe and filter BEFORE capping: three copies of one key must not eat the
    # whole budget, and a trusted author's issue must not occupy a slot either.
    for raw in signals:
        signal = raw.get("signal")
        if signal not in _PRIORITY:
            continue
        author = raw.get("author")
        if signal == "issue" and author is not None and author in trusted_authors:
            continue
        key = _text(raw, "key")
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(Proposal(
            signal=signal,
            key=key,
            title=_text(raw, "title"),
            why=_text(raw, "why"),
            repo=_text(raw, "repo"),
            ref=_text(raw, "ref"),
        ))
    # sorted() is stable, so equal signals keep the order they arrived in.
    kept.sort(key=lambda p: _PRIORITY[p.signal])
    return kept[:MAX_PROPOSALS]


def _selftest() -> int:
    """Invariants over random input, plus the examples the ticket names."""
    # 1. Empty in, empty out -- the scan must not invent work.
    assert scan_once([], set()) == []

    # 2. An issue from a trusted author is filtered, and it does not cost a slot.
    trusted = {"alice"}
    assert scan_once([{"signal": "issue", "key": "issue:wick:7", "author": "alice",
                       "title": "trusted", "why": "w", "repo": "wick",
                       "ref": "https://x/7"}], trusted) == []
    mixed = [
        {"signal": "issue", "key": "issue:wick:1", "author": "alice"},
        {"signal": "todo", "key": "todo:wick:2", "author": "alice"},
        {"signal": "issue", "key": "issue:wick:3", "author": "bob"},
    ]
    assert [p.key for p in scan_once(mixed, trusted)] == ["issue:wick:3", "todo:wick:2"], \
        "信任作者只该挡住 issue，别人的 issue 和他自己的 todo 不受影响"

    # 3. The properties, on random input: this is the part that would notice a
    # rewrite of the ranking or the cap going wrong, where a fixed expectation
    # would just be the implementation copied twice.
    rng = random.Random(20261122)
    authors = ["alice", "bob", "carol", "dave"]
    for _ in range(300):
        batch = []
        for i in range(rng.randrange(0, 10)):
            signal = rng.choice(SIGNALS)
            batch.append({
                "signal": signal,
                # Deliberately collides so dedupe is exercised.
                "key": f"{signal}:{rng.choice(['wick', 'a/b'])}:{rng.randrange(0, 4)}",
                "title": f"t{i}",
                "why": f"w{i}",
                "repo": rng.choice(["wick", "a/b"]),
                "ref": f"ref-{i}",
                "author": rng.choice(authors),
            })
        trusted_authors = {rng.choice(authors)}
        snapshot = [dict(raw) for raw in batch]   # input must not be mutated

        out = scan_once(batch, trusted_authors)

        # 3a. Never more than the cap.
        assert len(out) <= MAX_PROPOSALS, out
        # 3b. Keys are unique.
        keys = [p.key for p in out]
        assert len(keys) == len(set(keys)), keys
        # 3c. Signals are non-decreasing in priority (rank 0 first).
        ranks = [_PRIORITY[p.signal] for p in out]
        assert ranks == sorted(ranks), out
        # 3d. Nothing invented: every proposal traces to a key that came in.
        assert set(keys) <= {raw["key"] for raw in batch}, out
        # 3e. A trusted author's issue never survives on its own: its key may only
        # appear when some OTHER (eligible) signal also carries that key.
        trusted_one = next(iter(trusted_authors))
        eligible = {raw["key"] for raw in batch
                    if not (raw["signal"] == "issue" and raw.get("author") == trusted_one)}
        blocked = {raw["key"] for raw in batch} - eligible
        assert not blocked & set(keys), out
        assert batch == snapshot, "scan_once 改了调用者的输入列表"

    # 4. Ranking: every adjacent pair in SIGNALS must come out high-first, no
    # matter which one the caller passed first. Pairwise because a four-way
    # batch would hit the cap and test the cap instead of the ranking.
    for high, low in zip(SIGNALS, SIGNALS[1:]):
        pair = [{"signal": low, "key": f"{low}:wick:1"},
                {"signal": high, "key": f"{high}:wick:2"}]
        assert [p.signal for p in scan_once(pair, set())] == [high, low], pair

    # 5. Same signal: input order wins, and the cap drops the tail, not the head.
    five = [{"signal": "ci-failure", "key": f"ci-failure:wick:run-{i}"} for i in range(5)]
    assert [p.key for p in scan_once(five, set())] == \
        [f"ci-failure:wick:run-{i}" for i in range(3)]

    # 6. A duplicate key keeps the FIRST occurrence, even when the later copy
    # outranks it -- otherwise a re-seen signal could smuggle itself in twice.
    dupes = [
        {"signal": "todo", "key": "same:key:1", "title": "first"},
        {"signal": "ci-failure", "key": "same:key:1", "title": "second"},
    ]
    out = scan_once(dupes, set())
    assert [(p.key, p.title) for p in out] == [("same:key:1", "first")], out

    # 7. Junk: unknown signal types and empty keys are dropped, not crashed on.
    junk = [{"signal": "nonsense", "key": "nonsense:1"},
            {"signal": "dep", "key": ""},
            {"signal": "dep"},
            {"key": "ci-failure:missing"}]
    assert scan_once(junk, set()) == []

    # 8. A Proposal is frozen: later stages cannot quietly edit what was proposed.
    # setattr with a variable name so static checkers do not flag the on-purpose
    # illegal assignment as a bug in the module.
    field_name = "signal"
    try:
        setattr(scan_once([{"signal": "dep", "key": "dep:wick:9"}], set())[0],
                field_name, "todo")
    except FrozenInstanceError:
        pass
    else:
        raise AssertionError("Proposal 必须是 frozen 的")

    print("discover.py selftest OK: 优先级排序 / 同级保序 / 上限 3 / key 去重留首次 / "
          "信任作者过滤 issue / 随机不变量 / 坏输入不崩")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
