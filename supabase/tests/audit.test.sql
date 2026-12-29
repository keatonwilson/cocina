-- The auditor's retires: a quote, or a claim whose last quote is gone, without a person.
-- Auto-review can't take a claim down. Run: supabase test db
begin;
select plan(20);

create function pg_temp.committed(sql text) returns void language plpgsql as $$
begin
  execute sql;
  set constraints all immediate;
  set constraints all deferred;
end $$;

create function pg_temp.accept(rationale text, reviewer text) returns text language sql as $$
  select format('select pg_temp.committed(%L)',
                format('select accept_proposal((select id from proposal where rationale = %L), %L)', rationale, reviewer))
$$;

create function pg_temp.quote(val text, url text) returns bigint language sql as $$
  select ev.id from evidence ev join claim c on c.id = ev.claim_id join source s on s.id = ev.source_id
  where c.value = val and s.url = quote.url
$$;

-- Memela uses masa (quoted on two pages) and beans (quoted on one)
insert into source (url, title, publisher) values
  ('https://example.com/a', 'A', 'Example Eats'), ('https://example.com/b', 'B', 'Other Eats');
insert into entity (slug, kind, name) values ('memela', 'dish', 'Memela');
insert into proposal (author, rationale) values ('test', 'seed');
insert into claim (entity_id, predicate, value, proposal_id)
select (select id from entity where slug = 'memela'), 'uses', v, (select id from proposal where rationale = 'seed')
from unnest(array['masa', 'beans']) v;
insert into evidence (claim_id, source_id, quote, proposal_id)
select c.id, s.id, 'memelas use ' || c.value, (select id from proposal where rationale = 'seed')
from claim c, source s where c.value = 'masa' or s.url = 'https://example.com/a';
select pg_temp.committed('select accept_proposal((select id from proposal where rationale = ''seed''), ''tester'')');

select is((select failures from source where url = 'https://example.com/a'), 0::smallint, 'a page starts with no failed checks');

-- A quote gone from page A, where masa keeps page B's
insert into proposal (op, author, rationale, retires_evidence)
values ('retire', 'audit', 'e-masa', array[pg_temp.quote('masa', 'https://example.com/a')]);
select lives_ok(pg_temp.accept('e-masa', 'audit'), 'the auditor retires a quote its claim doesn''t need');
select is((select status::text from evidence where id = pg_temp.quote('masa', 'https://example.com/a')), 'retired',
  'the quote is retired');
select is((select status::text from claim where value = 'masa'), 'published', 'and its claim stays, on its other quote');

-- Beans' only quote
insert into proposal (op, author, rationale, retires_evidence)
values ('retire', 'audit', 'e-beans', array[pg_temp.quote('beans', 'https://example.com/a')]);
select throws_like(pg_temp.accept('e-beans', 'audit'), '%without credited evidence%',
  'a quote whose claim has no other is refused');

insert into proposal (op, author, rationale, retires, retires_evidence)
values ('retire', 'audit', 'c-beans', array[(select id from claim where value = 'beans')],
        array[pg_temp.quote('beans', 'https://example.com/a')]);
select throws_like(pg_temp.accept('c-beans', 'auto-review'), '%only a person%', 'auto-review can''t retire a claim');
select lives_ok(pg_temp.accept('c-beans', 'audit'), 'the auditor can');
select is((select status::text from claim where value = 'beans'), 'retired', 'the claim is retired');
select is((select status::text from evidence where id = pg_temp.quote('beans', 'https://example.com/a')), 'retired',
  'with its quote');

-- A person keeps one
insert into proposal (op, author, rationale, retires)
values ('retire', 'audit', 'c-masa', array[(select id from claim where value = 'masa')]);
select reject_proposal((select id from proposal where rationale = 'c-masa'), 'tester', 'still true');
select is((select status::text from claim where value = 'masa'), 'published', 'a kept claim stays published');

-- A new wording for masa's remaining quote
insert into proposal (op, author, rationale, requote_evidence, requote)
values ('change', 'audit', 'r-masa', pg_temp.quote('masa', 'https://example.com/b'), 'memelas are masa');
select throws_like(pg_temp.accept('r-masa', 'auto-review'), '%rewords a quote%', 'auto-review can''t reword a quote');
select lives_ok(pg_temp.accept('r-masa', 'audit'), 'the auditor can');
select is((select quote from evidence where id = pg_temp.quote('masa', 'https://example.com/b')), 'memelas are masa',
  'the quote is reworded');

-- Another food links to memela
insert into entity (slug, kind, name) values ('sope', 'dish', 'Sope');
insert into proposal (author, rationale) values ('test', 'sope');
insert into claim (entity_id, predicate, value, object_id, proposal_id)
select (select id from entity where slug = 'sope'), 'variant_of', 'memela',
       (select id from entity where slug = 'memela'), (select id from proposal where rationale = 'sope');
insert into evidence (claim_id, source_id, quote, proposal_id)
select (select id from claim where predicate = 'variant_of'), (select id from source where url = 'https://example.com/b'),
       'a sope is a memela', (select id from proposal where rationale = 'sope');
select pg_temp.committed('select accept_proposal((select id from proposal where rationale = ''sope''), ''tester'')');

-- Two more link to memela, each quoting its own creator, who can opt out
create function pg_temp.linker(food text) returns void language plpgsql as $$
begin
  insert into source (url, title) values ('https://example.com/' || food, food);
  insert into source_creator (source_id, creator_id)
  select id, creator_id(food || ' writer') from source where url = 'https://example.com/' || food;
  insert into entity (slug, kind, name) values (food, 'dish', food);
  insert into proposal (author, rationale) values ('test', food);
  insert into claim (entity_id, predicate, value, object_id, proposal_id)
  select (select id from entity where slug = food), 'variant_of', 'memela',
         (select id from entity where slug = 'memela'), (select id from proposal where rationale = food);
  insert into evidence (claim_id, source_id, quote, proposal_id)
  select (select id from claim where entity_id = (select id from entity where slug = food)),
         (select id from source where url = 'https://example.com/' || food), 'a memela',
         (select id from proposal where rationale = food);
  perform accept_proposal((select id from proposal where rationale = food), 'tester');
  set constraints all immediate;
  set constraints all deferred;
end $$;
select pg_temp.linker('huarache');
select pg_temp.linker('gordita');
update creator set do_not_use = true where name = 'huarache writer';

-- The auditor takes the last claim: the entity waits for new sources rather than being retired
insert into proposal (op, author, rationale, retires, retires_evidence)
values ('retire', 'audit', 'c-last', array[(select id from claim where value = 'masa')],
        array[pg_temp.quote('masa', 'https://example.com/b')]);
select lives_ok(pg_temp.accept('c-last', 'audit'), 'the auditor retires the last claim');
select is((select status::text from entity where slug = 'memela'), 'proposed', 'its entity is proposed again');
select is((select object_id from claim where predicate = 'variant_of' and entity_id = (select id from entity where slug = 'sope')), null, 'a claim linking to it loses the link');
select lives_ok($$select pg_temp.committed('update evidence set fetched_at = now() where quote = ''a sope is a memela''')$$,
  'and its quote can still be verified');

select is((select object_id from claim where entity_id = (select id from entity where slug = 'huarache')),
  (select id from entity where slug = 'memela'), 'an uncredited claim is left as it is, and doesn''t block the retire');
update creator set do_not_use = true where name = 'gordita writer';

-- New sources bring memela back
insert into proposal (author, rationale) values ('test', 'again');
insert into claim (entity_id, predicate, value, proposal_id)
select (select id from entity where slug = 'memela'), 'uses', 'lard', (select id from proposal where rationale = 'again');
insert into evidence (claim_id, source_id, quote, proposal_id)
select (select id from claim where value = 'lard'), (select id from source where url = 'https://example.com/b'),
       'memelas use lard', (select id from proposal where rationale = 'again');
select pg_temp.committed('select accept_proposal((select id from proposal where rationale = ''again''), ''tester'')');
select is((select object_id from claim where predicate = 'variant_of' and entity_id = (select id from entity where slug = 'sope')), (select id from entity where slug = 'memela'),
  'and the link comes back with it');

select is((select object_id from claim where entity_id = (select id from entity where slug = 'gordita')), null,
  'a link lost before its creator opted out stays off, and doesn''t block the republish');

select * from finish();
rollback;
