select
    source_name,
    count(*)                                              as critiques,
    count(*) filter (where status = 'linked')             as linked,
    round(100.0 * count(*) filter (where status = 'linked') / count(*), 1) as link_rate_pct,
    count(*) filter (where status = 'no rule matched')    as no_rule_matched,
    count(*) filter (where status = 'not placed by Wikidata') as not_placed,
    count(*) filter (where published_on is null)          as missing_date,
    max(published_on)                                     as latest_published
from {{ ref('critique_status') }}
group by 1
