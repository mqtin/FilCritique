-- one row per active critique, with why it is or isn't linked
with links as (
    select critique_url, count(*) as link_count
    from {{ ref('stg_links') }}
    where method in ('auto', 'manual')
    group by 1
),
claims as (
    select critique_url, count(*) as claim_count
    from {{ ref('stg_claims') }}
    group by 1
)
select
    c.critique_url,
    c.source_name,
    c.kind,
    c.title,
    c.published_on,
    coalesce(cl.claim_count, 0) as claim_count,
    coalesce(l.link_count, 0)   as link_count,
    case
        when l.link_count > 0  then 'linked'
        when cl.claim_count > 0 then 'not placed by Wikidata'
        else 'no rule matched'
    end as status
from {{ ref('stg_critiques') }} c
left join links l  using (critique_url)
left join claims cl using (critique_url)
where not c.is_ignored
