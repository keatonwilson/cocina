"""Review open proposals: auto-review publishes the uncontested ones, a human the rest.

    python -m cocina.review --auto [--entity chavindeca]     # after research
    python -m cocina.review [--entity chavindeca] [--kind dish]

--auto: Claude checks each entity's open proposals against its published facts and
each other, and decides every one. A proposal whose quotes don't state it is rejected (a
better quote may bring the fact back). Sources disagreeing on an origin or history publish
side by side; on anything else the published fact stands, and between proposals the one
with more sites wins (a tie publishes neither). The rest go through accept_proposal, so the
citation rules still decide. A writeup (cocina.write) is checked sentence by sentence
against the claims it cites. Articles (phase 3) stay human-only.

In the terminal: a accept · r reject (asks why) · s skip · o open the sources · q quit.
The article quotes the last audit found gone from their pages are listed first.
"""

import argparse
import getpass
from collections import defaultdict
from urllib.parse import urlsplit
import os
import webbrowser
from typing import Literal

import anthropic
from pydantic import BaseModel

from functools import partial

from cocina.db import all_rows, client as db, fold, norm
from cocina.research import FALLBACK, MODEL, _cost

SELECT = (
    "id, author, rationale, flag, created_at, "
    "claim(id, predicate, value, status, entity:entity!claim_entity_id_fkey(id, slug, name, kind), "
    "object:entity!claim_object_id_fkey(name)), "
    "evidence(quote, locator, claim:claim(id, predicate, value, entity:entity!claim_entity_id_fkey(id, slug, name, kind)), "
    "source(title, url, publisher, published_on, source_creator(creator(name)))), "
    "writeup(id, sentences, entity:entity(id, slug, name, kind))"
)


def credit(src: dict) -> str:
    authors = ", ".join(sc["creator"]["name"] for sc in src.get("source_creator") or [])
    bits = [authors, src["title"], src.get("publisher"), (src.get("published_on") or "")[:4]]
    return " · ".join(b for b in bits if b) or "(no credit)"


def show(p: dict, n: int, total: int) -> list[str]:
    if p.get("writeup"):
        return _show_writeup(p, n, total)
    claim = (p["claim"] or [None])[0]
    target = claim or (p["evidence"][0]["claim"] if p["evidence"] else None)
    if not target:
        print(f"\n[{n}/{total}] proposal {p['id']} has no claim or evidence")
        return []
    e = target["entity"]
    link = f"  → {claim['object']['name']}" if claim and claim.get("object") else ""
    kind = "new claim" if claim else "more evidence for a published claim"
    print(f"\n[{n}/{total}] {e['name']} ({e['kind']}) · {target['predicate']} = \"{target['value']}\"{link}")
    print(f"  {kind} · {p['author']} · {p['rationale'] or ''}")
    if p.get("flag"):
        print(f"  ⚠ {p['flag']}")
    for i, ev in enumerate(p["evidence"], 1):
        print(f"  {i}. \"{ev['quote']}\"" + (f" ({ev['locator']})" if ev.get("locator") else ""))
        print(f"     — {credit(ev['source'])}")
        print(f"       {ev['source'].get('url') or ''}")
    return [ev["source"]["url"] for ev in p["evidence"] if ev["source"].get("url")]


def _cited(w: dict) -> dict[int, dict]:
    """The card's claims by id, for the claims a writeup cites (a missing id: no longer published)."""
    card = db().rpc("get_entity", {"p_slug": w["entity"]["slug"]}).execute().data or {"claims": []}
    return {c["id"]: c for c in card["claims"]}


def _show_writeup(p: dict, n: int, total: int) -> list[str]:
    w = p["writeup"][0]
    facts = _cited(w)
    print(f"\n[{n}/{total}] {w['entity']['name']} ({w['entity']['kind']}) · writeup")
    print(f"  {p['author']} · {p['rationale'] or ''}")
    if p.get("flag"):
        print(f"  ⚠ {p['flag']}")
    urls = []
    for i, sentence in enumerate(w["sentences"], 1):
        print(f"  {i}. {sentence['text']}")
        for cid in sentence["claims"]:
            c = facts.get(cid)
            print(f"       [{cid}] {c['predicate']}: {c['value']}" if c else f"       [{cid}] (no longer published)")
            urls += [src["url"] for src in (c or {}).get("sources", []) if src.get("url") and src["url"] not in urls]
    return urls


def article_notes() -> None:
    """The article quotes the last audit found gone from their pages: a person fixes them in `article edit`."""
    last = (db().table("run_log").select("started_at, errors").eq("agent", "audit").not_.is_("finished_at", "null")
            .order("started_at", desc=True).limit(1).execute().data)
    notes = defaultdict(list)
    for e in last[0]["errors"] if last else []:
        if "article" in e:
            notes[e["article"]].append(e)
    for slug, es in notes.items():
        print(f"article {slug}: {len(es)} quote(s) gone (audit of {last[0]['started_at'][:10]}); "
              f"fix with python -m cocina.article edit {slug}")
        for e in es:
            print(f"  \"{e['quote'][:100]}\" · source {e['source']}: {e['why']}")


def _target(p: dict) -> dict | None:
    """The claim a proposal is about: its new claim, or the published one it adds evidence to."""
    return (p["claim"] or [None])[0] or (p["evidence"][0]["claim"] if p["evidence"] else None)


def about(p: dict) -> dict:
    if p.get("writeup"):
        return p["writeup"][0]["entity"]
    t = _target(p)
    return t["entity"] if t else {}


def open_proposals(entity: str | None = None, kind: str | None = None) -> list[dict]:
    rows = all_rows(lambda: db().table("proposal").select(SELECT).eq("status", "open").order("id"))
    # Claims, evidence and writeups only: an article is published with `cocina.article publish`
    return [p for p in rows if about(p) and (not entity or about(p).get("slug") == entity)
            and (not kind or about(p).get("kind") == kind)]


AUTO_SYSTEM = """You check proposed facts about a Mexican food before they publish. No human reads \
them. Each proposal (#id) states one fact and quotes the pages that support it; published \
facts (P id) are already in the knowledgebase; a human rejected the facts marked R id, for the \
reason given.

Flag a proposal only when:
- unsupported: none of its quotes states the fact. The quote is real, but says something else, \
only hints at it, says the reverse, states only part of it, is one cook's choice (a \
substitution) rather than a fact about the dish, or is about a different food, including \
another food that goes by the same name. A quote that only implies the fact, or that a \
careful editor could read either way, is unsupported too.
- conflict: it can't be true alongside another fact listed, published or proposed: "uses corn \
tortilla" against "uses flour tortilla", or sources that disagree on where a food was born (one \
credits Puebla, another credits Mexico City as the place it began, or a quote calls the origin \
disputed). Facts that can all be true at once (several ingredients, regional variants, a second \
name, a place inside another place such as Mexico City and Mexico, or several places of origin that \
together make up the region a food comes from, such as Puebla, Hidalgo and Guerrero for a dish of \
central Mexico) are not conflicts. Flag every proposal on each side of a conflict.
- restates: it says what a rejected fact (R id) says, in other words. A proposal that only \
contradicts a rejected fact is fine: it may be the correction.

Never output a flag for a proposal you find acceptable. Everything you don't flag is published. \
`why` is one sentence. `against` lists the facts a conflict or restatement is with, each written as its id \
("#12", "P5" or "R3"); it is empty for an unsupported flag."""


class Flag(BaseModel):
    proposal: int
    kind: Literal["unsupported", "conflict", "restates"]
    why: str
    against: list[str] = []


class Verdict(BaseModel):
    flags: list[Flag]


AUTO_WRITEUP_SYSTEM = """You check a short description of a Mexican food before it publishes without \
a human reading it. Each sentence (S1, S2…) is followed by the facts it cites, by id.

List a problem for a sentence only when it states something its cited facts don't: a detail, \
place, date, ingredient, quality or comparison that isn't in them, or something that contradicts \
them. Rewording, joining facts and leaving facts out are fine, and so is "sources differ" when \
cited facts from different sources give different answers to the same question. List nothing \
else; a description with no problems is published."""


class Problem(BaseModel):
    sentence: int
    why: str


class WriteupCheck(BaseModel):
    problems: list[Problem]


HISTORY = {"originates_in", "history_note"}   # sources that disagree here publish side by side


def sites(p: dict) -> int:
    """How many sites or works back a proposal."""
    return len({urlsplit(s["url"]).netloc.removeprefix("www.") if s.get("url") else s.get("publisher") or s.get("title")
                for s in (ev["source"] for ev in p["evidence"])})


def split(proposals: list[dict], flags: list, rejected: dict[tuple[str, str], str],
          retired: set[int] = frozenset()) -> tuple[list[int], dict[int, str]]:
    """(accept, {proposal: reason to reject it}): every proposal gets one or the other.

    Rejected: unsupported; a new claim restating a fact a person took down (rejected:
    (predicate, norm(value)) → reason, or a `restates` flag); and, outside origin and
    history, one in conflict with a published fact, or with a proposal backed by as many
    sites or more. A flag naming an id we didn't send is ignored."""
    by_id = {p["id"]: p for p in proposals}
    flags = [f for f in flags if f.proposal in by_id]
    reject: dict[int, str] = {}
    rivals: dict[int, set[int]] = defaultdict(set)
    for f in flags:
        claim = (by_id[f.proposal].get("claim") or [None])[0]
        if f.kind != "unsupported" and not claim:
            continue   # another source for a published claim: it only has to state it
        if f.kind != "conflict":
            reject[f.proposal] = f"{f.kind}: {f.why}"
            continue
        against = [a.strip().upper() for a in f.against]   # free text from the model: "p5", "12"
        against = [f"#{a}" if a.isdigit() else a for a in against]
        live = [a for a in against if not a.startswith("R")]   # a rejected fact contradicts nothing
        if claim["predicate"] in HISTORY or (against and not live):
            continue
        ids = {int(a[1:]) for a in live if a.startswith("#") and a[1:].isdigit()} & by_id.keys()
        others = {o for o in ids - {f.proposal} if by_id[o].get("claim")}
        # An `#id` with no new claim is another source for a published fact, which stands
        if not others or len(others) < len(ids - {f.proposal}) or any(a.startswith("P") for a in live):
            reject[f.proposal] = f"conflict: {f.why}"
        for o in others:
            if by_id[o]["claim"][0]["predicate"] in HISTORY:   # never weighed, whichever side was flagged
                continue
            rivals[f.proposal].add(o)
            rivals[o].add(f.proposal)
    for p in proposals:
        c = (p.get("claim") or [None])[0]
        if c and (c["predicate"], norm(c["value"])) in rejected:
            reject[p["id"]] = rejected[(c["predicate"], norm(c["value"]))]
        # Support for a claim retired meanwhile would be accepted unserved; rejected, research can bring it back
        if not c and any((ev.get("claim") or {}).get("id") in retired for ev in p["evidence"]):
            reject[p["id"]] = "stale: its claim was retired"
    # Weighed after the outright rejections, so a proposal already out beats nothing
    out = set(reject)
    for pid, others in rivals.items():
        c = (by_id[pid].get("claim") or [None])[0]
        if pid in out or not c or c["predicate"] in HISTORY:
            continue
        best = max((sites(by_id[o]) for o in others - out), default=0)
        if best >= sites(by_id[pid]):
            reject[pid] = "conflict: another proposal has as many sources or more"
    return [pid for pid in by_id if pid not in reject], reject


def name_clash(value: str, own: str, others: dict[str, set[str]], family: bool = False) -> str | None:
    """Why an also_known_as value can't be another name for this entity, or None.
    `others`: folded names and aliases of every other entity → their slugs. `family`: the
    entity is a generic menu category (Taco, Burro), whose "kind of" names are the trap;
    "tacos al pastor" is a fine name for Al Pastor, not for Taco."""
    v = fold(value)
    if v in others:   # "tacos árabes" for Al Pastor, when Taco Arabe exists
        return f"also the name of {', '.join(sorted(others[v]))}"
    mine = fold(own)
    # "tacos al pastor" or "fish tacos" for Taco: a kind of taco, not another name for one ("Tacos" is fine)
    if family and v != mine and f" {mine} " in f" {v} ":
        inside = sorted({slug for n, slugs in others.items()
                         if len(n) >= 4 and n not in mine and f" {n} " in f" {v} " for slug in slugs})
        return f"names a kind of {own}" + (f" made with {', '.join(inside)}" if inside else "") + ", not another name for it"
    return None


def _all_names() -> dict[str, set[str]]:
    """Folded names and live aliases of every live entity → slugs."""
    ents = all_rows(lambda: db().table("entity").select("id, slug, name").in_("status", ["proposed", "published"]).order("id"))
    slug = {e["id"]: e["slug"] for e in ents}
    names: dict[str, set[str]] = {}
    for e in ents:
        names.setdefault(fold(e["name"]), set()).add(e["slug"])
    for a in all_rows(lambda: db().table("alias").select("entity_id, text").in_("status", ["proposed", "published"]).order("id")):
        if a["entity_id"] in slug:
            names.setdefault(fold(a["text"]), set()).add(slug[a["entity_id"]])
    return names


def _facts(ent: dict, decided: list[dict], proposals: list[dict]) -> str:
    lines = [f"Food: {ent['name']} ({ent['kind']})", "", "Published and rejected facts:"]
    lines += [f"P{c['id']} {c['predicate']} = \"{c['value']}\"" if c["status"] == "published" else
              f"R{c['id']} {c['predicate']} = \"{c['value']}\" ({_why_down(c)})"
              for c in decided] or ["(none)"]
    lines += ["", "Proposed facts:"]
    for p in proposals:
        t = _target(p)
        more = "" if p["claim"] else f" (another source for P{t['id']})"
        lines.append(f"#{p['id']}{more} {t['predicate']} = \"{t['value']}\"")
        lines += [f"   quote: \"{ev['quote']}\"" for ev in p["evidence"]]
    return "\n".join(lines)


def taken_down(decided: list[dict], audited: set[int] = frozenset()) -> list[dict]:
    """The claims a person took down: retired, or rejected by someone other than auto-review.
    Auto-review's own rejections were about one quote, not the fact, so a later proposal of
    the same fact (with a better quote) is judged afresh rather than blocked. The same goes for
    `audited`: claims the auditor retired because their quote left the page."""
    return [c for c in decided if (c["status"] == "retired" and c["id"] not in audited)
            or (c["status"] == "rejected" and (c["proposal"] or {}).get("decided_by") != "auto-review")]


def _why_down(c: dict) -> str:
    """A rejected or retired claim, as auto-review describes it."""
    return "retired by a reviewer" if c["status"] == "retired" else f"rejected: {(c['proposal'] or {}).get('reason')}"


def auto_review(entity: str | None = None) -> None:
    ai = anthropic.Anthropic(timeout=600, max_retries=1)
    by_entity: dict[int, list[dict]] = {}
    writeups = []
    for p in open_proposals(entity):
        if p.get("writeup"):
            writeups.append(p)
        elif _target(p):
            by_entity.setdefault(about(p)["id"], []).append(p)
    # Claims first: a writeup only cites what is already published
    names = _all_names() if by_entity else {}
    jobs = [(partial(_auto_claims, names=names), about(ps[0]), ps) for ps in by_entity.values()]
    jobs += [(_auto_writeup, about(p), [p]) for p in writeups]
    for job, ent, proposals in jobs:
        try:
            job(ai, ent, proposals)
        except Exception as e:  # one failure doesn't stop the rest
            # ponytail: a DB error after the model call loses that call's cost from run_log
            print(f"{ent['slug']}: auto-review failed: {e!r}; "
                  "anything accepted before the error stays published, the rest stays open")
            db().table("run_log").insert({"agent": "auto-review", "errors": [{"error": repr(e)}]}).execute()


def _check(ai: anthropic.Anthropic, system: str, content: str, schema) -> tuple[object, float]:
    """One structured model call: (parsed output or None, cost)."""
    with ai.beta.messages.stream(
        model=MODEL,
        max_tokens=8000,
        output_config={"effort": "medium"},
        system=system,
        messages=[{"role": "user", "content": content}],
        output_format=schema,
        **FALLBACK,
    ) as stream:
        resp = stream.get_final_message()
    ok = resp.stop_reason != "refusal" and resp.parsed_output is not None
    return (resp.parsed_output if ok else None), round(_cost(resp.usage), 4)


def _publish(label: str, accept: list[int], reject: dict[int, str], cost: float) -> None:
    """Reject what doesn't hold up, accept the rest through the gate, log the run."""
    for pid, why in reject.items():   # the reason goes back to the agent; auto-review's own rejections don't block the fact (a better quote may return)
        db().rpc("reject_proposal", {"p_id": pid, "p_reviewer": "auto-review", "p_reason": why}).execute()
    refused = []
    for pid in accept:
        try:
            db().rpc("accept_proposal", {"p_id": pid, "p_reviewer": "auto-review"}).execute()
        except Exception as e:  # a citation rule refused it: it stays open for the next run
            refused.append(f"#{pid}: {getattr(e, 'message', e)}")
    db().table("run_log").insert({"agent": "auto-review", "cost_usd": cost,
                                  "proposals": len(accept) - len(refused),
                                  "errors": [{"refused": r} for r in refused]}).execute()
    print(f"{label}: {len(accept) - len(refused)} accepted, {len(reject)} rejected, "
          f"{len(refused)} refused · ${cost:.3f}")
    for r in refused:
        print(f"  refused {r}")


def _failed(label: str, cost: float) -> None:
    print(f"{label}: auto-review failed (refused or unparsed); nothing accepted")
    db().table("run_log").insert({"agent": "auto-review", "cost_usd": cost,
                                  "errors": [{"error": f"{label}: refused or unparsed"}]}).execute()


def _auto_claims(ai: anthropic.Anthropic, ent: dict, proposals: list[dict], names: dict[str, set[str]]) -> None:
    decided = (db().table("claim").select("id, predicate, value, status, proposal(reason, decided_by)")
               .eq("entity_id", ent["id"]).in_("status", ["published", "rejected", "retired"]).execute().data)
    # A fact a person took down (rejected or retired) never comes back on its own
    audited = {i for p in all_rows(lambda: db().table("proposal").select("retires").eq("decided_by", "audit")
                                   .eq("status", "accepted").not_.is_("retires", "null").order("id"))
               for i in p["retires"]}
    retired = {c["id"] for c in decided if c["status"] == "retired"}
    down = taken_down(decided, audited)
    rejected = {(c["predicate"], norm(c["value"])): f"conflict: restates R{c['id']}, {_why_down(c)}" for c in down}
    decided = [c for c in decided if c["status"] == "published" or c in down]   # what the model sees as R
    others = {n: slugs - {ent["slug"]} for n, slugs in names.items() if slugs - {ent["slug"]}}
    # A name that belongs to another entity, or names a kind of this one, is not another name
    clashes = [Flag(proposal=p["id"], kind="conflict", why=why)
               for p in proposals
               if (c := (p.get("claim") or [None])[0]) and c["predicate"] == "also_known_as"
               and (why := name_clash(c["value"], ent["name"], others, family=ent["kind"] == "menu_category"))]
    out, cost = _check(ai, AUTO_SYSTEM, _facts(ent, decided, proposals), Verdict)
    if out is None:
        return _failed(ent["slug"], cost)
    accept, reject = split(proposals, [*out.flags, *clashes], rejected, retired)
    _publish(ent["slug"], accept, reject, cost)


def writeup_text(w: dict, facts: dict[int, dict]) -> str:
    lines = [f"Food: {w['entity']['name']} ({w['entity']['kind']})", ""]
    for i, sentence in enumerate(w["sentences"], 1):
        lines.append(f"S{i}: {sentence['text']}")
        lines += [f"   [{cid}] {facts[cid]['predicate']}: {facts[cid]['value']} (from {_hosts(facts[cid])})"
                  for cid in sentence["claims"]]
    return "\n".join(lines)


def _hosts(claim: dict) -> str:
    """Where a card claim's sources live, so a judge can see whether two facts share one."""
    hosts = {urlsplit(s["url"]).netloc.removeprefix("www.") if s.get("url") else s.get("publisher") or "?"
             for s in claim["sources"]}
    return ", ".join(sorted(hosts))


def _auto_writeup(ai: anthropic.Anthropic, ent: dict, proposals: list[dict]) -> None:
    p = proposals[0]
    w = p["writeup"][0]
    facts = _cited(w)
    label = f"{ent['slug']} (writeup)"
    gone = sorted({cid for s in w["sentences"] for cid in s["claims"]} - set(facts))
    if gone:  # the gate would refuse it
        return _publish(label, [], {p["id"]: f"stale: cites claims that are no longer published: {gone}"}, 0)
    out, cost = _check(ai, AUTO_WRITEUP_SYSTEM, writeup_text(w, facts), WriteupCheck)
    if out is None:
        return _failed(label, cost)
    if out.problems:   # `write --all` tries again
        why = "unsupported: " + "; ".join(f"S{x.sentence}: {x.why}" for x in out.problems)
        return _publish(label, [], {p["id"]: why}, cost)
    _publish(label, [p["id"]], {}, cost)


def review(entity: str | None, kind: str | None) -> None:
    who = os.getenv("COCINA_REVIEWER") or getpass.getuser()
    if not entity and not kind:
        article_notes()
    rows = open_proposals(entity, kind)
    done = {"accepted": 0, "rejected": 0, "skipped": 0}
    for n, p in enumerate(rows, 1):
        urls = show(p, n, len(rows))
        while True:
            key = input("  a accept · r reject · s skip · o open · q quit > ").strip().lower()
            if key == "o":
                for u in urls:
                    webbrowser.open(u)
                continue
            if key == "a":
                try:
                    db().rpc("accept_proposal", {"p_id": p["id"], "p_reviewer": who}).execute()
                    done["accepted"] += 1
                except Exception as e:  # a citation rule refused it: say which and move on
                    print(f"  refused: {getattr(e, 'message', e)}")
            elif key == "r":
                reason = input("  why? ").strip() or "no reason given"
                db().rpc("reject_proposal", {"p_id": p["id"], "p_reviewer": who, "p_reason": reason}).execute()
                done["rejected"] += 1
            elif key == "s":
                done["skipped"] += 1
            elif key == "q":
                print(done)
                return
            else:
                continue
            break
    print(done)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entity")
    ap.add_argument("--kind")
    ap.add_argument("--auto", action="store_true", help="publish the proposals that hold up, reject the rest")
    a = ap.parse_args()
    auto_review(a.entity) if a.auto else review(a.entity, a.kind)
