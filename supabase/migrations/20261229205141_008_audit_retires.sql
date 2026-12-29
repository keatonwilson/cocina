-- The auditor may now retire a claim: one whose last quote is gone from its page and has
-- no new wording there (python -m cocina.audit). Auto-review and the drafter still can't.
-- A new wording for a quote that left its page: the row (one per claim and source) is
-- reworded by accepting a proposal, which keeps the old words in its rationale
alter table public.proposal add column requote_evidence bigint, add column requote text;

-- The link a claim lost when the auditor emptied its target, restored when that is published again
alter table public.claim add column unlinked bigint references public.entity;

create or replace function public.accept_proposal(p_id bigint, p_reviewer text) returns void
language plpgsql as $$
declare
  p public.proposal;
  gone bigint[];
  stale bigint;
begin
  select * into p from public.proposal where id = p_id for update;
  if not found or p.status <> 'open' then
    raise exception 'proposal % is not open', p_id;
  end if;
  -- ponytail: merge arrives with the linker; retire --into covers duplicates until then
  if p.op not in ('add', 'change', 'retire') then
    raise exception 'op % is not implemented yet', p.op;
  end if;
  -- Articles are the one thing only a person publishes: never auto-review, the drafter or the auditor
  if p_reviewer in ('auto-review', 'draft', 'audit') and exists (select 1 from public.article where proposal_id = p_id) then
    raise exception 'proposal % is an article: only a person publishes it', p_id;
  end if;
  -- A person takes a claim down, or the auditor when its last quote is gone from its page
  if p_reviewer in ('auto-review', 'draft') and coalesce(cardinality(p.retires), 0) > 0 then
    raise exception 'proposal % retires claims: only a person does that', p_id;
  end if;
  if p.requote is not null and p_reviewer in ('auto-review', 'draft') then
    raise exception 'proposal % rewords a quote: auto-review and the drafter can''t', p_id;
  end if;
  -- Nothing publishes onto an entity a person retired
  if exists (select 1 from public.entity e where e.status = 'retired' and e.id in (
      select entity_id from public.claim where proposal_id = p_id
      union select c.entity_id from public.evidence ev join public.claim c on c.id = ev.claim_id where ev.proposal_id = p_id
      union select entity_id from public.alias where proposal_id = p_id
      union select entity_id from public.writeup where proposal_id = p_id)) then
    raise exception 'proposal % is about a retired entity', p_id;
  end if;

  update public.entity set status = 'published' where proposal_id = p_id and status = 'proposed';
  update public.claim set status = 'published' where proposal_id = p_id and status = 'proposed';
  update public.evidence set status = 'published' where proposal_id = p_id and status = 'proposed';
  update public.alias set status = 'published' where proposal_id = p_id and status = 'proposed';

  -- The first accepted claim on a seeded entity publishes the entity and its name hints
  update public.entity set status = 'published'
  where status = 'proposed' and id in (select entity_id from public.claim where proposal_id = p_id);
  update public.alias set status = 'published'
  where status = 'proposed' and claim_id is null
    and entity_id in (select entity_id from public.claim where proposal_id = p_id);

  -- An entity published again gets back the links it lost. Not on a claim that has lost its
  -- credit: claim_ok refuses any write to one, which would abort this accept
  update public.claim c set object_id = c.unlinked, unlinked = null
  from public.entity e where e.id = c.unlinked and e.status = 'published'
    and (c.status <> 'published' or public.has_credit(c.id));

  -- A change replaces the claim it supersedes
  with old as (
    update public.claim set status = 'retired'
    where id in (select supersedes from public.claim where proposal_id = p_id and supersedes is not null)
    returning id
  )
  update public.alias set status = 'retired' where claim_id in (select id from old);

  -- A new writeup replaces the entity's published one (retired first: one live per entity)
  update public.writeup set status = 'retired'
  where status = 'published'
    and entity_id in (select entity_id from public.writeup where proposal_id = p_id and status = 'proposed');
  update public.writeup set status = 'published' where proposal_id = p_id and status = 'proposed';

  -- A new version of an article replaces the published one (retired first: one live per slug)
  update public.article set status = 'retired'
  where status = 'published'
    and slug in (select slug from public.article where proposal_id = p_id and status = 'proposed');
  update public.article set status = 'published' where proposal_id = p_id and status = 'proposed';

  if p.requote is not null then
    update public.evidence set quote = p.requote, fetched_at = now()
    where id = p.requote_evidence and status = 'published';
    if not found then
      raise exception 'proposal % rewords a quote that is not published', p_id;
    end if;
  end if;

  -- A retire takes its claims down, with the names they back. A writeup citing one
  -- stops being served (sentences_ok) until `write --all` rewrites it.
  if p.op = 'retire' then
    -- Quotes first. evidence_ok refuses one that leaves a published claim without credit.
    update public.evidence set status = 'retired' where id = any (p.retires_evidence) and status = 'published';
    update public.claim set status = 'retired' where id = any (p.retires) and status = 'published';
    update public.alias set status = 'retired' where claim_id = any (p.retires) and status = 'published';
    -- An entity left with no published claim goes too, with its names and writeup.
    with g as (
      -- Emptied by the auditor, it goes back to proposed: new sourced claims bring it back
      update public.entity e
      set status = (case when p_reviewer = 'audit' then 'proposed' else 'retired' end)::public.kb_status
      where e.status = 'published'
        and e.id in (select entity_id from public.claim where id = any (p.retires))
        and not exists (select 1 from public.claim c where c.entity_id = e.id and c.status = 'published')
      returning e.id
    )
    select coalesce(array_agg(id), '{}') into gone from g;
    -- Claims linking to it keep their text and lose the link: a published claim may not
    -- point at an unpublished entity, and any later write to its quotes would be refused
    update public.claim set unlinked = case when p_reviewer = 'audit' then object_id end, object_id = null
    where object_id = any (gone) and status in ('proposed', 'published')
      and (status <> 'published' or public.has_credit(id));   -- uncredited: unserved, and unwritable
    update public.alias
    set status = (case when p_reviewer = 'audit' and claim_id is null then 'proposed' else 'retired' end)::public.kb_status
    where entity_id = any (gone) and status = 'published';
    update public.writeup set status = 'retired' where entity_id = any (gone) and status = 'published';
    -- Its open proposals are about something that no longer exists
    for stale in
      select proposal_id from public.claim where entity_id = any (gone) and status = 'proposed'
      union select ev.proposal_id from public.evidence ev join public.claim c on c.id = ev.claim_id
            where c.entity_id = any (gone) and ev.status = 'proposed'
      union select proposal_id from public.alias where entity_id = any (gone) and status = 'proposed'
      union select proposal_id from public.writeup where entity_id = any (gone) and status = 'proposed'
    loop
      continue when p_reviewer = 'audit';
      if exists (select 1 from public.proposal where id = stale and status = 'open') then
        perform public.reject_proposal(stale, p_reviewer, 'its entity was retired');
      end if;
    end loop;
  end if;

  update public.proposal set status = 'accepted', decided_by = p_reviewer, decided_at = now()
  where id = p_id;
end $$;

-- Links left pointing at entities retired before this: any write to those claims' quotes is refused
update public.claim c set object_id = null
from public.entity e
where e.id = c.object_id and e.status = 'retired' and c.status in ('proposed', 'published')
  and (c.status <> 'published' or public.has_credit(c.id));

-- Retires left waiting for a person, which nothing shows any more: closed as the auditor's,
-- so its next run judges those quotes afresh
update public.proposal set status = 'rejected', decided_by = 'audit', decided_at = now(),
  reason = 'superseded: the auditor now decides these itself'
where status = 'open' and author = 'audit' and op = 'retire';
